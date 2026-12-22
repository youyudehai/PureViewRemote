package io.pureview.remote;

import java.io.IOException;
import java.net.Proxy;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import okhttp3.Call;
import okhttp3.HttpUrl;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/** Read-only Microsoft Graph access. Never cache bearer tokens or preauthenticated URLs. */
public final class GraphDirectory {
    static final String DRIVE = "https://graph.microsoft.com/v1.0/me/drive/";
    static final String ITEMS = DRIVE + "items/";
    // Get the folder itself by path. A closing colon belongs only before a suffix like /children.
    private static final String ACCOUNT = "root:/PureView%20Remote%20-%20Account";
    private static final String INVALID = "OneDrive 返回的设备目录格式无效。";
    private static final String CONFLICT = "OneDrive 设备目录有冲突副本，请在电脑上检查后重试。";
    private static final String CHANGED = "OneDrive 设备目录正在变化，请稍后刷新。";
    private static final String PAGE = "无法验证 OneDrive 的分页链接，请刷新重试。（OD-P）";
    private static final String GRAPH = "OneDrive 接口返回了意外的跳转，已停止读取。（OD-G）";
    private static final String DOWNLOAD = "无法验证 OneDrive 的下载链接，已停止读取。（OD-D）";
    private static final String REDIRECT = "OneDrive 下载地址要求再次跳转，已停止读取。（OD-R）";
    private static final String LOGIN = "微软登录已失效，请重新登录。";
    private static final int MAX_PAGE = 512 * 1024;
    private static final int MAX_LIST = 65536;
    private static final int MAX_LINK = 320;

    private GraphDirectory() {}

    /** Call on a worker thread. The account folder and app folder are distinct namespaces. */
    public static Map<String, byte[]> read(String accessToken, boolean appFolder) throws IOException {
        return read(accessToken, appFolder, client());
    }

    // Reuse warm HTTPS connections across the list, profile and account request.
    // No cookies, cache or default credentials. Each call supplies its own token.
    private static final class Http {
        static final OkHttpClient CLIENT = new OkHttpClient.Builder()
                .connectionPool(new okhttp3.ConnectionPool(4, 20, TimeUnit.SECONDS))
                .proxy(Proxy.NO_PROXY)
                .followRedirects(false).followSslRedirects(false).retryOnConnectionFailure(false)
                .connectTimeout(5, TimeUnit.SECONDS).readTimeout(12, TimeUnit.SECONDS)
                .callTimeout(18, TimeUnit.SECONDS).build();
    }

    static OkHttpClient client() { return Http.CLIENT; }

    // Keep diagnostics independent of Graph response bodies, signed URLs and transport exceptions.
    static final class SyncError extends IOException {
        SyncError(String message) { super(message); }
    }

    static final class Entry {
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

    static String itemId(JSONObject item) throws SyncError {
        Object id = item.opt("id");
        if (!(id instanceof String) || !((String) id).matches("[a-zA-Z0-9!_-]{1,256}")) {
            throw new SyncError(INVALID);
        }
        return (String) id;
    }

    // Injection point for offline tests. No callers can provide a Graph host or folder path.
    static Map<String, byte[]> read(String token, boolean appFolder, Call.Factory client) throws IOException {
        return read(token, appFolder, client, new DevicePresence());
    }

    static Map<String, byte[]> read(String token, boolean appFolder, Call.Factory client, DevicePresence reports)
            throws IOException {
        return scan(token, appFolder, client, reports, true);
    }

    static DevicePresence presence(String token, boolean appFolder, Call.Factory client) throws IOException {
        DevicePresence reports = new DevicePresence();
        scan(token, appFolder, client, reports, false);
        return reports;
    }

    private static Map<String, byte[]> scan(String token, boolean appFolder, Call.Factory client,
                                            DevicePresence reports, boolean loadFiles) throws IOException {
        if (token == null || token.length() > 65536 || !token.matches("[!-~]+")) throw new IOException(LOGIN);
        try {
            String path = DRIVE + (appFolder ? "special/approot" : ACCOUNT);
            JSONObject root = json(client, token, path + "?$select=id,folder,remoteItem,deleted");
            if (root.optJSONObject("folder") == null || !root.isNull("remoteItem") || !root.isNull("deleted")) {
                throw new SyncError(INVALID);
            }
            Map<String, Entry> files = inventory(client, token, itemId(root), reports, loadFiles);
            Map<String, byte[]> result = new LinkedHashMap<>();
            for (Map.Entry<String, Entry> file : files.entrySet()) {
                result.put(file.getKey(), download(client, token, file.getValue()));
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

    private static Map<String, Entry> inventory(Call.Factory client, String token, String folder,
                                                DevicePresence reports, boolean loadFiles)
            throws IOException, JSONException {
        String children = ITEMS + folder + "/children?";
        String page = children + "$select=id,name,size,file,eTag,cTag,folder,remoteItem,deleted,lastModifiedDateTime&$top=100";
        Set<String> visited = new HashSet<>(), ids = new HashSet<>();
        Map<String, Entry> records = new LinkedHashMap<>();
        int links = 0, lists = 0;
        while (true) {
            if (visited.size() >= 8 || !visited.add(page)) throw new SyncError(PAGE);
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
                if (name.startsWith("pvonline1-")) reports.observe(name, item);
                if (!loadFiles) continue;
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
                throw new SyncError(PAGE);
            }
            page = (String) next;
        }
    }

    private static JSONObject json(Call.Factory client, String token, String url) throws IOException, JSONException {
        byte[] bytes = fetch(client, token, url, null, null);
        return new JSONObject(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString());
    }

    private static boolean safeUrl(String url) {
        if (url == null || url.length() > 16384) return false;
        for (int i = 0; i < url.length(); i++) {
            char c = url.charAt(i);
            if (c < 33 || c > 126 || c == '\\' || c == '#') return false;
            if (c == '%' && (i + 2 >= url.length() || Character.digit(url.charAt(i + 1), 16) < 0
                    || Character.digit(url.charAt(i + 2), 16) < 0)) return false;
        }
        return true;
    }

    private static HttpUrl downloadUrl(String url) throws SyncError {
        // Some signed OneDrive URLs contain literal braces in the query. Validate
        // and send the same OkHttp URL without decoding or rebuilding the query.
        if (!safeUrl(url) || !url.regionMatches(true, 0, "https://", 0, 8)) throw new SyncError(DOWNLOAD);
        int end = 8;
        while (end < url.length() && url.charAt(end) != '/' && url.charAt(end) != '?') end++;
        String authority = url.substring(8, end);
        String host = authority.endsWith(":443") ? authority.substring(0, authority.length() - 4) : authority;
        if (host.isEmpty() || host.length() > 253) throw new SyncError(DOWNLOAD);
        for (String label : host.split("\\.", -1)) {
            if (!label.matches("[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")) throw new SyncError(DOWNLOAD);
        }
        host = host.toLowerCase(Locale.ROOT);
        if (!(host.equals("my.microsoftpersonalcontent.com") || host.endsWith(".1drv.com")
                || host.equals("files.live.com") || host.endsWith(".files.live.com")
                || host.equals("storage.live.com") || host.endsWith(".storage.live.com")
                || host.equals("onedrive.live.com") || host.endsWith(".onedrive.live.com")
                || host.endsWith(".sharepoint.com"))) throw new SyncError(DOWNLOAD);
        HttpUrl parsed = HttpUrl.parse(url);
        if (parsed == null || !parsed.isHttps() || parsed.port() != 443 || !host.equals(parsed.host())
                || !parsed.username().isEmpty() || !parsed.password().isEmpty() || parsed.fragment() != null) {
            throw new SyncError(DOWNLOAD);
        }
        return parsed;
    }

    static byte[] download(Call.Factory client, String token, Entry file) throws IOException {
        return download(client, token, file, null);
    }

    static byte[] download(Call.Factory client, String token, Entry file, Object projected) throws IOException {
        HttpUrl direct = null;
        if (projected instanceof String) {
            try {
                direct = downloadUrl((String) projected);
            } catch (SyncError unsupported) {
                // Ignore unsupported hints; the normal /content path enforces the same allowlist.
            }
        }
        byte[] data = fetch(client, token, ITEMS + file.id + "/content", file, direct);
        if (data.length != file.size) throw new SyncError(CHANGED);
        return data;
    }

    private static byte[] fetch(Call.Factory client, String token, String url, Entry file, HttpUrl direct)
            throws IOException {
        if (!url.startsWith(DRIVE)) throw new SyncError(GRAPH);
        HttpUrl current = direct != null ? direct : HttpUrl.get(url);
        int limit = file == null ? MAX_PAGE : file.size;
        // -1 is an optional preauthenticated CDN read, 0 is Graph, 1 is its CDN redirect.
        // Only hop 0 may receive Graph credentials or supply a redirect.
        for (int hop = direct == null ? 0 : -1; hop < 2; hop++) {
            if (Thread.currentThread().isInterrupted()) throw new SyncError("已取消读取 OneDrive。");
            Request.Builder request = new Request.Builder().url(current).header("Accept-Encoding", "identity");
            if (hop == 0) {
                request.header("Authorization", "Bearer " + token);
                if (file == null) request.header("Cache-Control", "no-cache");
                if (file != null && file.tag.startsWith("\"")) request.header("If-Match", file.tag);
            }
            try (Response response = client.newCall(request.build()).execute()) {
                int status = response.code();
                if (hop < 0 && (status == 401 || status == 403 || status == 404 || status == 410)) {
                    // An expired hint can fall back once to the immutable ID and original If-Match.
                    current = HttpUrl.get(url);
                    continue;
                }
                if (status == 302 && hop == 0 && file != null) {
                    if (response.headers("Location").size() != 1) throw new SyncError(DOWNLOAD);
                    current = downloadUrl(response.header("Location"));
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
                if (status >= 300 && status < 400) throw new SyncError(hop == 0 ? GRAPH : REDIRECT);
                if (status != 200) throw new SyncError(INVALID);
                ResponseBody body = response.body();
                if (body == null || !"identity".equalsIgnoreCase(response.header("Content-Encoding", "identity"))
                        || body.contentLength() > limit || body.source().request(limit + 1L)) {
                    throw new SyncError(file == null ? INVALID : CHANGED);
                }
                return body.source().readByteArray();
            }
        }
        throw new SyncError(REDIRECT);
    }
}
