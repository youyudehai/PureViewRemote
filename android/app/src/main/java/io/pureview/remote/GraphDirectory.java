package io.pureview.remote;

import java.io.IOException;
import java.net.Proxy;
import java.net.URI;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import okhttp3.Call;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/** Read-only Microsoft Graph access. Never cache bearer tokens or preauthenticated URLs. */
public final class GraphDirectory {
    private static final String DRIVE = "https://graph.microsoft.com/v1.0/me/drive/";
    private static final String ITEMS = DRIVE + "items/";
    // Get the folder itself by path. A closing colon belongs only before a suffix like /children.
    private static final String ACCOUNT = "root:/PureView%20Remote%20-%20Account";
    private static final String INVALID = "OneDrive 返回的设备目录格式无效。";
    private static final String CONFLICT = "OneDrive 设备目录有冲突副本，请在电脑上检查后重试。";
    private static final String CHANGED = "OneDrive 设备目录正在变化，请稍后刷新。";
    private static final String UNSAFE = "无法验证 OneDrive 返回的链接，已停止读取。";
    private static final String LOGIN = "微软登录已失效，请重新登录。";
    private static final int MAX_PAGE = 512 * 1024;
    private static final int MAX_LIST = 65536;
    private static final int MAX_LINK = 320;

    private GraphDirectory() {}

    /** Call on a worker thread. The account folder and app folder are distinct namespaces. */
    public static Map<String, byte[]> read(String accessToken, boolean appFolder) throws IOException {
        OkHttpClient client = new OkHttpClient.Builder()
                .proxy(Proxy.NO_PROXY)
                .followRedirects(false).followSslRedirects(false).retryOnConnectionFailure(false)
                .connectTimeout(5, TimeUnit.SECONDS).readTimeout(12, TimeUnit.SECONDS)
                .callTimeout(18, TimeUnit.SECONDS).build();
        return read(accessToken, appFolder, client);
    }

    // Keep diagnostics independent of Graph response bodies, signed URLs and transport exceptions.
    private static final class SyncError extends IOException {
        SyncError(String message) { super(message); }
    }

    private static final class Entry {
        final String id;
        final int size;
        final String tag;

        Entry(JSONObject item, int limit) throws SyncError {
            id = itemId(item);
            Object bytes = item.opt("size");
            if (item.optJSONObject("file") == null || !item.isNull("remoteItem") || !item.isNull("folder")
                    || !(bytes instanceof Integer || bytes instanceof Long)) throw new SyncError(INVALID);
            long count = ((Number) bytes).longValue();
            if (count <= 0 || count > limit) throw new SyncError("OneDrive 设备文件为空或超出大小限制。");
            size = (int)count;
            Object version = item.isNull("eTag") ? item.opt("cTag") : item.opt("eTag");
            if (!(version instanceof String)
                    || !((String) version).matches("\"[!#-~]{1,512}\"|[a-zA-Z0-9_:!.{}-]{1,512}")) {
                throw new SyncError(INVALID);
            }
            tag = (String) version;
        }
    }

    private static String itemId(JSONObject item) throws SyncError {
        Object id = item.opt("id");
        if (!(id instanceof String) || !((String) id).matches("[a-zA-Z0-9!_-]{1,256}")) {
            throw new SyncError(INVALID);
        }
        return (String) id;
    }

    // Injection point for offline tests. No callers can provide a Graph host or folder path.
    static Map<String, byte[]> read(String token, boolean appFolder, Call.Factory client) throws IOException {
        if (token == null || token.length() > 65536 || !token.matches("[!-~]+")) throw new IOException(LOGIN);
        try {
            String path = DRIVE + (appFolder ? "special/approot" : ACCOUNT);
            JSONObject root = json(client, token, path + "?$select=id,folder,remoteItem,deleted");
            if (root.optJSONObject("folder") == null || !root.isNull("remoteItem") || !root.isNull("deleted")) {
                throw new SyncError(INVALID);
            }
            Map<String, Entry> files = inventory(client, token, itemId(root));
            Map<String, byte[]> result = new LinkedHashMap<>();
            for (Map.Entry<String, Entry> file : files.entrySet()) {
                Entry meta = file.getValue();
                byte[] data = fetch(client, token, ITEMS + meta.id + "/content", meta);
                if (data.length != meta.size) throw new SyncError(CHANGED);
                result.put(file.getKey(), data);
            }
            return result;
        } catch (SyncError safe) {
            throw new IOException(safe.getMessage());
        } catch (IOException network) {
            throw new IOException("无法读取 OneDrive，请检查网络后重试。");
        } catch (Exception | StackOverflowError invalid) {
            throw new IOException(INVALID);
        }
    }

    private static Map<String, Entry> inventory(Call.Factory client, String token, String folder)
            throws IOException, JSONException {
        String children = ITEMS + folder + "/children?";
        String page = children + "$select=id,name,size,file,eTag,cTag,folder,remoteItem,deleted&$top=100";
        Set<String> visited = new HashSet<>(), ids = new HashSet<>();
        Map<String, Entry> records = new LinkedHashMap<>();
        int links = 0, lists = 0;
        while (true) {
            if (visited.size() >= 8 || !visited.add(page)) throw new SyncError(INVALID);
            JSONObject data = json(client, token, page);
            JSONArray rows = data.optJSONArray("value");
            if (rows == null) throw new SyncError(INVALID);
            for (int index = 0; index < rows.length(); index++) {
                JSONObject item = rows.optJSONObject(index);
                if (item == null) throw new SyncError(INVALID);
                if (!item.isNull("deleted")) continue;
                Object raw = item.opt("name");
                if (!(raw instanceof String)) throw new SyncError(INVALID);
                String name = (String) raw;
                if (!DeviceList.accepts(name)) {
                    String lower = name.toLowerCase(Locale.ROOT);
                    if (lower.startsWith("pva1-") || lower.endsWith(".pvlist")
                            || lower.startsWith("pvm1-") || lower.endsWith(".pvlink")) {
                        throw new SyncError(CONFLICT);
                    }
                    continue;
                }
                boolean link = name.endsWith(".pvlink");
                if (link ? ++links > 128 : ++lists > 64) throw new SyncError("OneDrive 中的设备文件过多。");
                Entry record = new Entry(item, link ? MAX_LINK : MAX_LIST);
                if (record.id.equals(folder) || records.containsKey(name) || !ids.add(record.id)) {
                    throw new SyncError(CONFLICT);
                }
                records.put(name, record);
            }
            if (data.isNull("@odata.nextLink")) return records;
            Object next = data.opt("@odata.nextLink");
            if (!(next instanceof String) || !safeUrl((String) next)
                    || !((String) next).replace("%21", "!").startsWith(children)) {
                throw new SyncError(UNSAFE);
            }
            page = (String) next;
        }
    }

    private static JSONObject json(Call.Factory client, String token, String url) throws IOException, JSONException {
        byte[] bytes = fetch(client, token, url, null);
        return new JSONObject(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString());
    }

    private static boolean safeUrl(String url) {
        if (url == null || url.length() > 16384) return false;
        for (int i = 0; i < url.length(); i++) {
            char c = url.charAt(i);
            if (c < 33 || c > 126 || c == '\\' || c == '#') return false;
        }
        return true;
    }

    private static boolean downloadUrl(String url) {
        if (!safeUrl(url)) return false;
        try {
            URI uri = URI.create(url);
            String host = uri.getHost();
            if (!"https".equals(uri.getScheme()) || host == null || !host.equals(uri.getRawAuthority())) {
                return false;
            }
            host = host.toLowerCase(Locale.ROOT);
            return host.endsWith(".1drv.com") || host.endsWith(".files.live.com")
                    || host.endsWith(".storage.live.com") || host.endsWith(".onedrive.live.com")
                    || host.endsWith(".sharepoint.com");
        } catch (IllegalArgumentException invalid) {
            return false;
        }
    }

    private static byte[] fetch(Call.Factory client, String token, String url, Entry file) throws IOException {
        if (!url.startsWith(DRIVE)) throw new SyncError(UNSAFE);
        int limit = file == null ? MAX_PAGE : file.size;
        for (int hop = 0; hop < 2; hop++) {
            if (Thread.currentThread().isInterrupted()) throw new SyncError("已取消读取 OneDrive。");
            Request.Builder request = new Request.Builder().url(url).header("Accept-Encoding", "identity");
            if (hop == 0) {
                request.header("Authorization", "Bearer " + token);
                if (file != null && file.tag.startsWith("\"")) request.header("If-Match", file.tag);
            }
            try (Response response = client.newCall(request.build()).execute()) {
                int status = response.code();
                if (status == 302 && hop == 0 && file != null) {
                    url = response.header("Location");
                    if (response.headers("Location").size() != 1 || !downloadUrl(url)) throw new SyncError(UNSAFE);
                    continue; // Build a fresh CDN request with no Graph authorization or version headers.
                }
                if (status == 401 || status == 403) {
                    throw new SyncError(hop != 0 ? CHANGED : status == 401 ? LOGIN : "请检查微软账号的 OneDrive 读取授权。");
                }
                if (status == 404 && !url.startsWith(ITEMS) && hop == 0) {
                    throw new SyncError("未找到 OneDrive 设备文件夹，请确认电脑已同步并选择了相同的同步方式。");
                }
                if (status == 404 || status == 409 || status == 412) throw new SyncError(CHANGED);
                if (status == 429 || status >= 500) throw new SyncError("OneDrive 繁忙，请稍后刷新。");
                if (status != 200) throw new SyncError(status >= 300 && status < 400 ? UNSAFE : INVALID);
                ResponseBody body = response.body();
                if (body == null || !"identity".equalsIgnoreCase(response.header("Content-Encoding", "identity"))
                        || body.contentLength() > limit || body.source().request(limit + 1L)) {
                    throw new SyncError(file == null ? INVALID : CHANGED);
                }
                return body.source().readByteArray();
            }
        }
        throw new SyncError(UNSAFE);
    }
}
