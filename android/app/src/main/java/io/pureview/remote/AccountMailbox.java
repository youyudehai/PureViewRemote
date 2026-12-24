package io.pureview.remote;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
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

/** One connection attempt on a worker thread. Only the host creates its authorization file. */
final class AccountMailbox implements AccountAccess.Mailbox {
    private static final String UNAVAILABLE = "请确认手机和电脑已登录同一微软个人账号，并保持电脑的被控服务运行。";
    private static final String CHANGED = "同账号连接请求已变更，请重新连接。";
    private static final String INVALID = "OneDrive 返回的同账号连接信息不完整或格式异常，请重新连接。";
    private static final String IDENTITY = "无法核实 OneDrive 文件的创建者和修改者，已停止同账号连接。";
    private static final String LOGIN = "请重新登录同一个人微软账号，并授权应用专属目录。";
    private static final String NETWORK = "无法连接 OneDrive，请检查网络后重试。";
    private static final String ROOT = DRIVE + "special/approot?$select=id,folder,shared,file,remoteItem,deleted";
    private static final String FIELDS = "?$select=id,name,file,size,eTag,parentReference,folder,shared,"
            + "remoteItem,deleted,createdBy,lastModifiedBy";
    private static final String DOWNLOAD_URL = "@microsoft.graph.downloadUrl";
    private static final int MAX_METADATA = 32 * 1024;
    private static final int MAX_TEXT = 1024;
    private static final Pattern ASK = Pattern.compile("ask\\|[0-9a-f]{32}\\|[0-9a-f]{64}");
    // Local cursor only. Unlike a Graph eTag it is unquoted, and never goes over HTTP.
    private static final String READY = "reply-ready";
    private final Call.Factory client;
    private final String token, name;
    private String folder, itemId, version, epoch, owner;
    private String stage = "AC-INIT";
    private Item pending;
    private boolean submitted;
    private boolean projectUrl = true;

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
        if (token == null || token.length() > 65536 || !token.matches("[!-~]+")) throw failure(LOGIN);
        if (did == null || !did.matches("(?!PV)[A-Z0-9]{4,32}")) throw failure(INVALID);
        this.client = client;
        this.token = token;
        name = "pvs2-" + did + ".pvaccess";
    }

    private AccountAccess.Failure failure(String safeMessage) {
        return new AccountAccess.Failure(safeMessage.contains("（AC-")
                ? safeMessage : safeMessage + "（" + stage + "）");
    }

    @Override public boolean replyBuffered() { return pending != null; }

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
                JSONObject root = metadata(request(ROOT));
                String id = GraphDirectory.itemId(root);
                String account = GraphPrivacy.rootOwner(root);
                owner = account != null ? account : probe(id);
                folder = id;
            }
            stage = submitted ? "AC-POLL" : "AC-FILE";
            JSONObject item = lookup(previous);
            if (item == null) return null;
            Entry file = validate(item);
            if (file.tag.equals(previous)) return null;
            return download(file, item);
        } catch (SyncError | AccountAccess.Failure safe) {
            throw failure(safe.getMessage());
        } catch (IOException network) {
            throw failure(NETWORK);
        } catch (Exception | StackOverflowError invalid) {
            throw failure(INVALID);
        }
    }

    private JSONObject lookup(String previous) throws IOException, JSONException {
        String url = ITEMS + folder + ":/" + name + FIELDS;
        boolean conditional = !previous.isEmpty();
        while (true) {
            Request.Builder query = request(projectUrl ? url + "," + DOWNLOAD_URL : url);
            if (conditional) query.header("If-None-Match", previous);
            Request lookup = query.build();
            try (Response response = client.newCall(lookup).execute()) {
                // A rejected optional projection costs one extra GET at most per attempt.
                if (response.code() != 400 || !projectUrl) return parseMetadata(lookup, response, conditional);
                projectUrl = false;
            }
        }
    }

    private Item download(Entry file, JSONObject item) throws IOException, JSONException {
        stage = "AC-CONTENT";
        // Only the just-validated metadata GET can supply a link. Never retain
        // it on the mailbox or use links from a partial write receipt.
        byte[] data = GraphDirectory.download(client, token, file, item.opt(DOWNLOAD_URL));
        String text = new String(data, StandardCharsets.US_ASCII);
        String[] marker = AccountAccess.marker(text);
        if (epoch != null && !epoch.equals(marker[1])) throw new SyncError(CHANGED);
        // A preauthenticated CDN redirect may outlive the Graph version it described.
        if (marker[0].equals("ok")) recheck(file);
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
            JSONObject receipt = metadata(put);
            if (abbreviated(receipt)) return confirm(receipt, text);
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
        if (!itemId.equals(GraphDirectory.itemId(receipt))) throw new SyncError(CHANGED);
        String tag = checkReceipt(receipt, folder, name, ask.length());
        if (version.equals(tag)) throw new SyncError(CHANGED);
        GraphPrivacy.verified(receipt, owner); // The readback below must supply any missing actors.
        stage = "AC-CHECK";
        JSONObject item = lookup("");
        Entry file = validate(item);
        if (file.tag.equals(version)) throw new SyncError(CHANGED);
        if (file.size == ask.length()) {
            if (tag != null && !tag.equals(file.tag)) throw new SyncError(CHANGED);
            // Two concurrent asks have the exact same size. Only accept this attempt's bytes.
            if (!download(file, item).text.equals(ask)) throw new SyncError(CHANGED);
            return version;
        }
        // The PC may already have replaced our ask with its encrypted response.
        // Buffer the verified item instead of making its version the next conditional GET.
        if (file.size < ask.length() || file.tag.equals(tag)) throw new SyncError(CHANGED);
        Item reply = download(file, item);
        if (!reply.text.startsWith("ok|" + ask.substring(4) + "|")) throw new SyncError(CHANGED);
        pending = reply;
        return READY;
    }

    private static boolean abbreviated(JSONObject item) {
        JSONObject parent = item.optJSONObject("parentReference");
        return item.isNull("eTag") || parent == null || parent.isNull("id")
                || !item.has("size") || !item.has("file") || !item.has("name");
    }

    private static String checkReceipt(JSONObject item, String folder, String name, int bytes)
            throws SyncError, JSONException {
        Object size = item.opt("size");
        String tag = item.isNull("eTag") ? null : item.getString("eTag");
        if ((item.has("name") && !name.equals(item.opt("name")))
                || (item.has("file") && item.optJSONObject("file") == null)
                || (item.has("size") && (!(size instanceof Integer || size instanceof Long)
                    || ((Number) size).longValue() != bytes))
                || (!item.isNull("parentReference") && !item.getJSONObject("parentReference").isNull("id")
                    && !folder.equals(item.getJSONObject("parentReference").opt("id")))
                || (tag != null && !tag.matches("\"[!#-~]{1,512}\""))) throw new SyncError(CHANGED);
        return tag;
    }

    private static Entry entry(JSONObject item, String folder, String name, String id) throws SyncError, JSONException {
        Entry file = new Entry(item, MAX_TEXT);
        if (!name.equals(item.opt("name")) || file.id.equals(folder) || !item.isNull("deleted")
                || !folder.equals(item.getJSONObject("parentReference").opt("id"))
                || !file.tag.equals(item.opt("eTag")) || !file.tag.startsWith("\"")) throw new SyncError(INVALID);
        if (id != null && !id.equals(file.id)) throw new SyncError(CHANGED);
        return file;
    }

    private Entry validate(JSONObject item) throws IOException, JSONException {
        Entry file = entry(item, folder, name, itemId);
        if (!GraphPrivacy.verified(item, owner)) recheck(file);
        return file;
    }

    private void recheck(Entry file) throws IOException, JSONException {
        stage = "AC-AUTH";
        JSONObject item = metadata(request(ITEMS + file.id));
        Entry live = entry(item, folder, name, file.id);
        if (!live.tag.equals(file.tag) || live.size != file.size) throw new SyncError(CHANGED);
        if (!GraphPrivacy.verified(item, owner)) throw new SyncError(IDENTITY);
    }

    private static String randomHex(SecureRandom random) {
        byte[] value = new byte[16];
        random.nextBytes(value);
        return AuthProof.hex(value, value.length);
    }

    // If approot has no owner, use a fresh, conflict-protected write by this OAuth session.
    // Only a confirmed creation can establish identity. Never use an existing file for this.
    private String probe(String directory) throws IOException, JSONException {
        stage = "AC-PROBE";
        return probeOwner(token, client, directory);
    }

    // Called only after validating the current token and Graph's app-root ID.
    static String probeOwner(String token, Call.Factory client, String directory) throws IOException, JSONException {
        SecureRandom random = new SecureRandom();
        String filename = "pvcheck-" + randomHex(random) + ".tmp";
        String url = ITEMS + directory + ":/" + filename + ":/content?@microsoft.graph.conflictBehavior=fail";
        byte[] bytes = randomHex(random).getBytes(StandardCharsets.US_ASCII);
        RequestBody body = RequestBody.create(bytes, MediaType.get("application/octet-stream"));
        JSONObject receipt = metadata(client, request(token, url).header("If-None-Match", "*").put(body));
        String id = GraphDirectory.itemId(receipt);
        if (id.equals(directory)) throw new SyncError(INVALID);
        String tag = checkReceipt(receipt, directory, filename, bytes.length);
        String writer = GraphPrivacy.probeWriter(receipt);
        JSONObject item = abbreviated(receipt) || writer == null
                ? metadata(client, request(token, ITEMS + id)) : receipt;
        Entry created = entry(item, directory, filename, id);
        if (created.size != bytes.length || (tag != null && !tag.equals(created.tag))) throw new SyncError(CHANGED);
        String identity = GraphPrivacy.probeWriter(item);
        if (identity == null) throw new SyncError(IDENTITY);
        GraphPrivacy.verified(receipt, identity); // Reject contradictions in a partial receipt.
        // Clean up exactly this version. A conflict or timeout must never trigger a broader delete.
        try (Response ignored = client.newCall(request(token, ITEMS + created.id)
                .header("If-Match", created.tag).delete().build()).execute()) {
            // The probe contains only random bytes. Never follow a redirect or retry on failure.
        } catch (IOException | RuntimeException ignored) { }
        return identity;
    }

    private Request.Builder request(String url) throws IOException {
        return request(token, url);
    }

    private static Request.Builder request(String token, String url) throws IOException {
        if (Thread.currentThread().isInterrupted()) throw new SyncError("已取消同账号连接。");
        if (!url.startsWith("https://graph.microsoft.com/v1.0/")) throw new SyncError(INVALID);
        return new Request.Builder().url(url).header("Authorization", "Bearer " + token)
                .header("Accept-Encoding", "identity").header("Cache-Control", "no-cache");
    }

    private JSONObject metadata(Request.Builder query) throws IOException, JSONException {
        return metadata(client, query);
    }

    private static JSONObject metadata(Call.Factory client, Request.Builder query)
            throws IOException, JSONException {
        Request request = query.build();
        try (Response response = client.newCall(request).execute()) {
            return parseMetadata(request, response, false);
        }
    }

    private static JSONObject parseMetadata(Request request, Response response, boolean conditional)
            throws IOException, JSONException {
        int status = response.code();
        if (conditional && status == 304) return null;
        if (status == 401 || status == 403) throw new SyncError(LOGIN);
        if (status == 404) throw new SyncError(UNAVAILABLE);
        if (status == 409 || status == 412) throw new SyncError(CHANGED);
        if (status == 429 || status >= 500) throw new SyncError("OneDrive 繁忙，请稍后重试。");
        ResponseBody body = response.body();
        boolean put = "PUT".equals(request.method());
        boolean create = put && "*".equals(request.header("If-None-Match"));
        boolean success = create ? status == 201 : status == 200 || (put && status == 201);
        if (!success || body == null || body.contentLength() > MAX_METADATA
                || !"identity".equalsIgnoreCase(response.header("Content-Encoding", "identity"))
                || body.source().request(MAX_METADATA + 1L)) throw new SyncError(INVALID);
        byte[] bytes = body.source().readByteArray();
        return new JSONObject(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString());
    }
}
