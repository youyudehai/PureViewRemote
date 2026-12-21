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
    private static final String INVALID = "OneDrive 返回的同账号连接信息不完整或格式异常，请重新连接。";
    private static final String IDENTITY = "无法确认连接文件由同一微软账号创建和修改，已停止连接。";
    private static final String LOGIN = "请重新登录同一个人微软账号，并授权应用专属目录。";
    private static final String NETWORK = "无法连接 OneDrive，请检查网络后重试。";
    private static final String ROOT = DRIVE + "special/approot?$select=id,folder,shared,file,remoteItem,deleted,"
            + "createdBy,lastModifiedBy";
    private static final String FIELDS = "?$select=id,name,file,size,eTag,parentReference,folder,shared,"
            + "remoteItem,deleted,createdBy,lastModifiedBy";
    private static final int MAX_METADATA = 32 * 1024;
    private static final int MAX_TEXT = 1024;
    private static final Pattern ASK = Pattern.compile("ask\\|[0-9a-f]{32}\\|[0-9a-f]{64}");
    // Local cursor only. Unlike a Graph eTag it is unquoted, and never goes over HTTP.
    private static final String READY = "reply-ready";
    private final Call.Factory client;
    private final String token, name, appId;
    private String folder, itemId, version, epoch, owner;
    private String stage = "AC-INIT";
    private Item pending;
    private boolean submitted;

    static final class Item {
        final String text, etag;
        Item(String text, String etag) {
            this.text = text;
            this.etag = etag;
        }
    }

    AccountMailbox(String token, String did) throws IOException {
        this(token, did, BuildConfig.MICROSOFT_CLIENT_ID);
    }

    AccountMailbox(String token, String did, String appId) throws IOException {
        this(token, did, appId, GraphDirectory.client());
    }

    AccountMailbox(String token, String did, Call.Factory client) throws IOException {
        this(token, did, BuildConfig.MICROSOFT_CLIENT_ID, client);
    }

    AccountMailbox(String token, String did, String appId, Call.Factory client) throws IOException {
        if (token == null || token.length() > 65536 || !token.matches("[!-~]+")) throw failure(LOGIN);
        if (did == null || !did.matches("(?!PV)[A-Z0-9]{4,32}")) throw failure(INVALID);
        this.client = client;
        this.token = token;
        this.appId = appId;
        name = "pvs1-" + did + ".pvaccess";
    }

    private AccountAccess.Failure failure(String safeMessage) {
        return new AccountAccess.Failure(safeMessage.contains("（AC-")
                ? safeMessage : safeMessage + "（" + stage + "）");
    }

    /** Null indicates an unchanged version. Never accept an eTag from a different attempt. */
    @Override public Item read(String previous) throws IOException {
        try {
            stage = "AC-READ";
            if (pending != null) {
                if (!READY.equals(previous)) throw new SyncError(CHANGED);
                Item ready = pending;
                pending = null;
                return ready;
            }
            if (previous == null || (!previous.isEmpty() && !previous.equals(version))) throw new SyncError(CHANGED);
            if (folder == null) {
                stage = "AC-ROOT";
                JSONObject root = metadata(request(ROOT), false);
                if (root.optJSONObject("folder") == null || !root.isNull("file")) {
                    throw new SyncError(INVALID);
                }
                String id = GraphDirectory.itemId(root);
                // Graph may attribute the app folder itself to the creating application.
                // Its creator is not the identity that authorized a connection.
                checkPrivacy(root);
                folder = id;
            }
            stage = submitted ? "AC-POLL" : "AC-FILE";
            JSONObject item = lookup(previous);
            if (item == null) return null;
            Entry file = validate(item);
            if (file.tag.equals(previous)) return null;
            return download(item, file);
        } catch (SyncError | AccountAccess.Failure safe) {
            throw failure(safe.getMessage());
        } catch (IOException network) {
            throw failure(NETWORK);
        } catch (Exception | StackOverflowError invalid) {
            throw failure(INVALID);
        }
    }

    private JSONObject lookup(String previous) throws IOException, JSONException {
        Request.Builder query = request(ITEMS + folder + ":/" + name + FIELDS);
        if (!previous.isEmpty()) query.header("If-None-Match", previous);
        return metadata(query, !previous.isEmpty());
    }

    private Item download(JSONObject item, Entry file) throws IOException, JSONException {
        stage = "AC-CONTENT";
        String text = new String(GraphDirectory.download(client, token, file), StandardCharsets.US_ASCII);
        String[] marker = AccountAccess.marker(text);
        if (epoch != null && !epoch.equals(marker[1])) throw new SyncError(CHANGED);
        if (submitted && marker[0].equals("ok")) {
            stage = "AC-AUTH";
            if (item.isNull("createdBy") || item.isNull("lastModifiedBy")) {
                // A projected response can omit the actor. Check the same version by ID once.
                item = metadata(request(ITEMS + file.id), false);
                Entry complete = validate(item);
                if (!complete.tag.equals(file.tag) || complete.size != file.size) throw new SyncError(CHANGED);
            }
            if (user(item, "createdBy") == null || user(item, "lastModifiedBy") == null) {
                throw new SyncError(IDENTITY);
            }
        }
        epoch = marker[1];
        itemId = file.id;
        version = file.tag;
        return new Item(text, version);
    }

    /** Send only the ephemeral public request, never a private key, password, or pairing URL. */
    @Override public String write(String text, String etag) throws IOException {
        stage = "AC-PUT";
        if (submitted || version == null || !version.equals(etag) || text == null
                || !ASK.matcher(text).matches() || !text.startsWith("ask|" + epoch + "|")) {
            throw failure(CHANGED);
        }
        submitted = true; // A failed PUT may already have committed. Do not retry implicitly.
        try {
            RequestBody body = RequestBody.create(text.getBytes(StandardCharsets.US_ASCII),
                    MediaType.get("application/octet-stream"));
            Request.Builder put = request(ITEMS + itemId + "/content").header("If-Match", version).put(body);
            JSONObject receipt = metadata(put, false);
            JSONObject parent = receipt.optJSONObject("parentReference");
            if (receipt.isNull("eTag") || parent == null || parent.isNull("id") || !receipt.has("size")
                    || !receipt.has("file") || !receipt.has("name")) return confirm(receipt, text);
            Entry saved = validate(receipt);
            if (saved.size != text.length() || saved.tag.equals(version)) throw new SyncError(CHANGED);
            version = saved.tag;
            return version;
        } catch (SyncError | AccountAccess.Failure safe) {
            throw failure(safe.getMessage());
        } catch (IOException network) {
            throw failure(NETWORK);
        } catch (Exception | StackOverflowError invalid) {
            throw failure(INVALID);
        }
    }

    // Graph's documented 201 for replacing content can omit parentReference and eTag.
    // Check every supplied field first, then read the original path once. Never repeat a PUT.
    private String confirm(JSONObject receipt, String ask) throws IOException, JSONException {
        Object size = receipt.opt("size");
        String tag = receipt.isNull("eTag") ? null : receipt.getString("eTag");
        if (!itemId.equals(GraphDirectory.itemId(receipt)) || !receipt.isNull("folder")
                || (receipt.has("name") && !name.equals(receipt.opt("name")))
                || (!receipt.isNull("shared") && !receipt.has("name"))
                || (receipt.has("file") && receipt.optJSONObject("file") == null)
                || (receipt.has("size") && (!(size instanceof Integer || size instanceof Long)
                    || ((Number) size).longValue() != ask.length()))
                || (!receipt.isNull("parentReference") && !receipt.getJSONObject("parentReference").isNull("id")
                    && !folder.equals(receipt.getJSONObject("parentReference").opt("id")))
                || (tag != null && (!tag.matches("\"[!#-~]{1,512}\"") || tag.equals(version)))) {
            throw new SyncError(CHANGED);
        }
        checkActors(receipt);
        checkPrivacy(receipt);
        stage = "AC-CHECK";
        JSONObject item = lookup("");
        Entry file = validate(item);
        if (file.tag.equals(version)) throw new SyncError(CHANGED);
        if (file.size == ask.length()) {
            if (tag != null && !tag.equals(file.tag)) throw new SyncError(CHANGED);
            // Two concurrent asks have the exact same size. Only accept this attempt's bytes.
            if (!download(item, file).text.equals(ask)) throw new SyncError(CHANGED);
            return version;
        }
        // The PC may already have replaced our ask with its encrypted response.
        // Buffer the verified item instead of making its version the next conditional GET.
        if (file.size < ask.length() || file.tag.equals(tag)) throw new SyncError(CHANGED);
        Item reply = download(item, file);
        if (!reply.text.startsWith("ok|" + ask.substring(4) + "|")) throw new SyncError(CHANGED);
        pending = reply;
        return READY;
    }

    private void checkPrivacy(JSONObject item) throws SyncError {
        if (!item.isNull("deleted") || !item.isNull("remoteItem")) throw new SyncError(INVALID);
        if (item.isNull("shared")) return;
        String previous = stage;
        stage = "AC-PRIV";
        GraphPrivacy.verify(item, appId, url -> metadata(request(url), false));
        stage = previous;
    }

    private void checkActors(JSONObject item) throws JSONException, SyncError {
        String creator = user(item, "createdBy"), editor = user(item, "lastModifiedBy");
        if (owner == null) owner = creator != null ? creator : editor;
        if (owner != null && ((creator != null && !owner.equals(creator))
                || (editor != null && !owner.equals(editor)))) throw new SyncError(IDENTITY);
    }

    private static String user(JSONObject item, String field) throws JSONException, SyncError {
        if (item.isNull(field)) return null;
        JSONObject author = item.getJSONObject(field);
        if (author.isNull("user")) return null;
        JSONObject user = author.getJSONObject("user");
        if (user.isNull("id")) return null;
        Object id = user.opt("id");
        if (!(id instanceof String) || !((String) id).matches("[!-~]{1,256}")) throw new SyncError(IDENTITY);
        return (String) id;
    }

    private Entry validate(JSONObject item) throws IOException, JSONException {
        Entry file = new Entry(item, MAX_TEXT);
        if (!name.equals(item.opt("name")) || file.id.equals(folder)
                || !folder.equals(item.getJSONObject("parentReference").opt("id"))
                || !file.tag.equals(item.opt("eTag")) || !file.tag.startsWith("\"")) {
            throw new SyncError(INVALID);
        }
        if (itemId != null && !itemId.equals(file.id)) throw new SyncError(CHANGED);
        checkActors(item);
        checkPrivacy(item);
        return file;
    }

    private Request.Builder request(String url) throws IOException {
        if (Thread.currentThread().isInterrupted()) throw new SyncError("已取消同账号连接。");
        if (!url.startsWith("https://graph.microsoft.com/v1.0/")) throw new SyncError(INVALID);
        return new Request.Builder().url(url).header("Authorization", "Bearer " + token)
                .header("Accept-Encoding", "identity").header("Cache-Control", "no-cache");
    }

    private JSONObject metadata(Request.Builder query, boolean conditional) throws IOException, JSONException {
        Request request = query.build();
        try (Response response = client.newCall(request).execute()) {
            int status = response.code();
            if (conditional && status == 304) return null;
            if (status == 401 || status == 403) throw new SyncError(LOGIN);
            if (status == 404) throw new SyncError(UNAVAILABLE);
            if (status == 409 || status == 412) throw new SyncError(CHANGED);
            if (status == 429 || status >= 500) throw new SyncError("OneDrive 繁忙，请稍后重试。");
            ResponseBody body = response.body();
            if ((status != 200 && !(status == 201 && request.method().equals("PUT")))
                    || body == null || body.contentLength() > MAX_METADATA
                    || !"identity".equalsIgnoreCase(response.header("Content-Encoding", "identity"))
                    || body.source().request(MAX_METADATA + 1L)) throw new SyncError(INVALID);
            byte[] bytes = body.source().readByteArray();
            return new JSONObject(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString());
        }
    }
}
