package io.pureview.remote;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.regex.Pattern;
import okhttp3.Call;
import okhttp3.MediaType;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.ResponseBody;
import org.json.JSONException;
import org.json.JSONObject;
import static io.pureview.remote.GraphDirectory.DRIVE;
import static io.pureview.remote.GraphDirectory.ITEMS;
import io.pureview.remote.GraphDirectory.Entry;
import io.pureview.remote.GraphDirectory.SyncError;

/** One connection attempt on a worker thread. Only the host may create the file. */
final class AccountMailbox implements AccountAccess.Mailbox {
    private static final String UNAVAILABLE = "请先在被控电脑的「我的设备」中开启同账号免输码。";
    private static final String CHANGED = "同账号连接请求已变更，请重新连接。";
    private static final String INVALID = "无法验证同账号连接文件，请确认应用专属目录和文件未共享。";
    private static final String LOGIN = "请重新登录同一个人微软账号，并授权应用专属目录。";
    private static final String NETWORK = "无法连接 OneDrive，请检查网络后重试。";
    private static final String ROOT = DRIVE + "special/approot?$select=id,folder,shared,file,remoteItem,deleted,"
            + "createdBy,lastModifiedBy";
    private static final String FIELDS = "?$select=id,name,file,size,eTag,parentReference,folder,shared,"
            + "remoteItem,deleted,createdBy,lastModifiedBy";
    private static final int MAX_METADATA = 32 * 1024;
    private static final int MAX_TEXT = 1024;
    private static final Pattern ASK = Pattern.compile("ask\\|[0-9a-f]{32}\\|[0-9a-f]{64}");
    private final Call.Factory client;
    private final String token, name;
    private String folder, itemId, version, epoch;
    private boolean submitted;

    static final class Item {
        final String text, etag;
        Item(String text, String etag) {
            this.text = text;
            this.etag = etag;
        }
    }

    AccountMailbox(String token, String did) throws IOException {
        this(token, did, GraphDirectory.client());
    }

    AccountMailbox(String token, String did, Call.Factory client) throws IOException {
        if (token == null || token.length() > 65536 || !token.matches("[!-~]+")) throw new AccountAccess.Failure(LOGIN);
        if (did == null || !did.matches("(?!PV)[A-Z0-9]{4,32}")) throw new AccountAccess.Failure(INVALID);
        this.client = client;
        this.token = token;
        name = "pvs1-" + did + ".pvaccess";
    }

    /** Null indicates an unchanged version. Never accept an eTag from a different attempt. */
    @Override public Item read(String previous) throws IOException {
        try {
            if (previous == null || (!previous.isEmpty() && !previous.equals(version))) throw new SyncError(CHANGED);
            if (folder == null) {
                JSONObject root = metadata(request(ROOT), false);
                if (!isPrivate(root) || root.optJSONObject("folder") == null || !root.isNull("file")) {
                    throw new SyncError(INVALID);
                }
                folder = GraphDirectory.itemId(root);
            }
            Request.Builder query = request(ITEMS + folder + ":/" + name + FIELDS);
            if (!previous.isEmpty()) query.header("If-None-Match", previous);
            JSONObject item = metadata(query, !previous.isEmpty());
            if (item == null) return null;
            Entry file = validate(item);
            if (file.tag.equals(previous)) return null;
            String text = new String(GraphDirectory.download(client, token, file), StandardCharsets.US_ASCII);
            String[] marker = AccountAccess.marker(text);
            if (submitted && marker[0].equals("ok") && (user(item, "createdBy") == null
                    || user(item, "lastModifiedBy") == null)) throw new SyncError(INVALID);
            String current = marker[1];
            if (epoch != null && !epoch.equals(current)) throw new SyncError(CHANGED);
            epoch = current;
            itemId = file.id;
            version = file.tag;
            return new Item(text, version);
        } catch (SyncError | AccountAccess.Failure safe) {
            throw new AccountAccess.Failure(safe.getMessage());
        } catch (IOException network) {
            throw new AccountAccess.Failure(NETWORK);
        } catch (JSONException | RuntimeException | StackOverflowError invalid) {
            throw new AccountAccess.Failure(INVALID);
        }
    }

    /** Send only the ephemeral public request, never a private key, password, or pairing URL. */
    @Override public String write(String text, String etag) throws IOException {
        if (submitted || version == null || !version.equals(etag) || text == null
                || !ASK.matcher(text).matches() || !text.startsWith("ask|" + epoch + "|")) {
            throw new AccountAccess.Failure(CHANGED);
        }
        submitted = true; // A failed PUT may already have committed. Do not retry implicitly.
        try {
            RequestBody body = RequestBody.create(text.getBytes(StandardCharsets.US_ASCII),
                    MediaType.get("application/octet-stream"));
            Request.Builder put = request(ITEMS + itemId + "/content").header("If-Match", version).put(body);
            Entry saved = validate(metadata(put, false));
            if (saved.size != text.length() || saved.tag.equals(version)) throw new SyncError(CHANGED);
            version = saved.tag;
            return version;
        } catch (SyncError safe) {
            throw new AccountAccess.Failure(safe.getMessage());
        } catch (IOException network) {
            throw new AccountAccess.Failure(NETWORK);
        } catch (JSONException | RuntimeException | StackOverflowError invalid) {
            throw new AccountAccess.Failure(INVALID);
        }
    }

    private static boolean isPrivate(JSONObject item) throws JSONException, SyncError {
        String creator = user(item, "createdBy"), editor = user(item, "lastModifiedBy");
        return item.isNull("shared") && item.isNull("deleted") && item.isNull("remoteItem")
                && (creator == null || editor == null || creator.equals(editor));
    }

    private static String user(JSONObject item, String field) throws JSONException, SyncError {
        if (item.isNull(field)) return null;
        JSONObject author = item.getJSONObject(field);
        if (author.isNull("user")) return null;
        JSONObject user = author.getJSONObject("user");
        if (user.isNull("id")) return null;
        Object id = user.opt("id");
        if (!(id instanceof String) || !((String) id).matches("[!-~]{1,256}")) throw new SyncError(INVALID);
        return (String) id;
    }

    private Entry validate(JSONObject item) throws IOException, JSONException {
        Entry file = new Entry(item, MAX_TEXT);
        if (!isPrivate(item) || !name.equals(item.opt("name")) || file.id.equals(folder)
                || !folder.equals(item.getJSONObject("parentReference").opt("id"))
                || !file.tag.equals(item.opt("eTag")) || !file.tag.startsWith("\"")) {
            throw new SyncError(INVALID);
        }
        if (itemId != null && !itemId.equals(file.id)) throw new SyncError(CHANGED);
        return file;
    }

    private Request.Builder request(String url) throws IOException {
        if (Thread.currentThread().isInterrupted()) throw new SyncError("已取消同账号连接。");
        return new Request.Builder().url(url).header("Authorization", "Bearer " + token)
                .header("Accept-Encoding", "identity").header("Cache-Control", "no-cache");
    }

    private JSONObject metadata(Request.Builder query, boolean conditional) throws IOException, JSONException {
        try (Response response = client.newCall(query.build()).execute()) {
            int status = response.code();
            if (conditional && status == 304) return null;
            if (status == 401 || status == 403) throw new SyncError(LOGIN);
            if (status == 404) throw new SyncError(UNAVAILABLE);
            if (status == 409 || status == 412) throw new SyncError(CHANGED);
            if (status == 429 || status >= 500) throw new SyncError("OneDrive 繁忙，请稍后重试。");
            ResponseBody body = response.body();
            if (status != 200 || body == null || body.contentLength() > MAX_METADATA
                    || !"identity".equalsIgnoreCase(response.header("Content-Encoding", "identity"))
                    || body.source().request(MAX_METADATA + 1L)) throw new SyncError(INVALID);
            byte[] bytes = body.source().readByteArray();
            return new JSONObject(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString());
        }
    }
}
