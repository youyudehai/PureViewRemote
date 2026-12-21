package io.pureview.remote;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Base64;
import okhttp3.Call;
import okhttp3.MediaType;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.ResponseBody;
import org.json.JSONException;
import org.json.JSONObject;
import org.json.JSONTokener;

import static io.pureview.remote.GraphDirectory.DRIVE;
import static io.pureview.remote.GraphDirectory.ITEMS;
import io.pureview.remote.GraphDirectory.Entry;

/** A single display-only profile in the signed-in user's application folder. */
final class ProfileCloud {
    private static final String FILE = "pureview-profile-v1.json";
    private static final String ROOT = DRIVE + "special/approot?$select=id,folder,shared,file,remoteItem,deleted";
    private static final String FIELDS = "?$select=id,name,file,size,eTag,parentReference,folder,shared,"
            + "remoteItem,deleted,createdBy,lastModifiedBy";
    private static final String INVALID = "OneDrive 个人资料格式异常，已停止同步。";
    private static final String LOGIN = "请重新登录微软账号并允许使用 OneDrive 应用专属目录。";
    private static final String OWNER = "无法核实 OneDrive 个人资料的归属，请检查账号。";
    private static final String CHANGED = "云端资料已变更，请刷新后重试。";
    private static final String NETWORK = "无法同步个人资料，请检查 OneDrive 连接后重试。";
    private static final int MAX_FILE = 65536, MAX_PHOTO = 45000, MAX_META = 32 * 1024;

    static final class Failure extends IOException {
        private Failure(String message) { super(message); }
    }

    static final class Snapshot {
        final String rootId, itemId, etag, nickname;
        final byte[] avatar;
        private final String owner;
        private final int size;

        private Snapshot(String root, String owner, Entry file, String name, byte[] photo) {
            rootId = root;
            this.owner = owner;
            itemId = file == null ? "" : file.id;
            etag = file == null ? "" : file.tag;
            size = file == null ? 0 : file.size;
            nickname = name;
            avatar = photo;
        }
    }

    private final String token;
    private final Call.Factory client;

    private ProfileCloud(String token, Call.Factory client) throws Failure {
        if (token == null || token.length() > 65536 || !token.matches("[!-~]+")) throw new Failure(LOGIN);
        this.token = token;
        this.client = client;
    }

    static Snapshot read(String token, Snapshot cached) throws IOException {
        return read(token, cached, GraphDirectory.client());
    }

    static Snapshot read(String token, Snapshot cached, Call.Factory client) throws IOException {
        return perform(() -> new ProfileCloud(token, client).load(cached, false));
    }

    static Snapshot write(String token, Snapshot expected, String nickname, byte[] avatar) throws IOException {
        return write(token, expected, nickname, avatar, GraphDirectory.client());
    }

    static Snapshot write(String token, Snapshot expected, String nickname, byte[] avatar,
                          Call.Factory client) throws IOException {
        if (expected == null || avatar == null || avatar.length > MAX_PHOTO) throw new Failure(INVALID);
        byte[] photo = avatar.clone();
        return perform(() -> new ProfileCloud(token, client).save(expected, nickname, photo));
    }

    private interface Operation { Snapshot run() throws IOException, JSONException; }

    // Never display Graph error bodies, temporary URLs, file data or credentials.
    private static Snapshot perform(Operation operation) throws IOException {
        try {
            return operation.run();
        } catch (Failure safe) {
            throw safe;
        } catch (GraphDirectory.SyncError unavailable) {
            throw new Failure(OWNER);
        } catch (IOException network) {
            throw new Failure(NETWORK);
        } catch (Exception | StackOverflowError invalid) {
            throw new Failure(INVALID);
        }
    }

    private static Entry entry(JSONObject item, String root) throws IOException {
        Entry file = new Entry(item, MAX_FILE);
        JSONObject parent = item.optJSONObject("parentReference");
        if (root.equals(file.id) || !FILE.equals(item.opt("name")) || parent == null
                || !root.equals(parent.opt("id")) || !item.isNull("deleted")
                || !file.tag.equals(item.opt("eTag")) || !file.tag.startsWith("\"")) throw new Failure(INVALID);
        return file;
    }

    private Snapshot load(Snapshot cached, boolean writing) throws IOException, JSONException {
        JSONObject directory = metadata(request(ROOT), false);
        String root = GraphDirectory.itemId(directory);
        String owner = GraphPrivacy.rootOwner(directory);
        if (cached != null && !root.equals(cached.rootId)) {
            if (writing) throw new Failure(CHANGED);
            cached = null;
        }
        if (cached != null && cached.owner != null) {
            if (owner != null && !owner.equals(cached.owner)) throw new Failure(CHANGED);
            owner = cached.owner;
        }
        JSONObject item = metadata(request(ITEMS + root + ":/" + FILE + FIELDS), true);
        if (item == null) {
            if (cached != null && cached.itemId.isEmpty()) return cached;
            if (writing) throw new Failure(CHANGED);
            return new Snapshot(root, owner, null, "", new byte[0]);
        }
        Entry file = entry(item, root);
        boolean same = cached != null && file.id.equals(cached.itemId)
                && file.tag.equals(cached.etag) && file.size == cached.size;
        if (writing && !same) throw new Failure(CHANGED);
        // A missing profile never triggers a probe. Keep a verified owner only
        // with this app-root ID, and never associate a profile with a login by name.
        if (owner == null) owner = AccountMailbox.probeOwner(token, client, root);
        if (!GraphPrivacy.verified(item, owner)) {
            JSONObject details = metadata(request(ITEMS + file.id), false);
            Entry live = entry(details, root);
            if (!file.id.equals(live.id) || !file.tag.equals(live.tag) || file.size != live.size)
                throw new Failure(CHANGED);
            if (!GraphPrivacy.verified(details, owner)) throw new Failure(OWNER);
        }
        if (same) return cached;
        byte[] content = GraphDirectory.download(client, token, file);
        // A signed CDN URL may outlive the metadata used to fetch it.
        JSONObject live = metadata(request(ITEMS + file.id), false);
        Entry checked = entry(live, root);
        if (!file.id.equals(checked.id) || !file.tag.equals(checked.tag) || file.size != checked.size)
            throw new Failure(CHANGED);
        if (!GraphPrivacy.verified(live, owner)) throw new Failure(OWNER);
        JSONObject data = profileData(content);
        String name = data.getString("nickname"), encoded = data.getString("avatar");
        if (encoded.length() > MAX_PHOTO * 4 / 3) throw new Failure(INVALID);
        byte[] photo = Base64.getDecoder().decode(encoded);
        if (!encoded.equals(Base64.getEncoder().encodeToString(photo))) throw new Failure(INVALID);
        validate(name, photo);
        return new Snapshot(root, owner, file, name, photo);
    }

    private Snapshot save(Snapshot expected, String name, byte[] photo) throws IOException, JSONException {
        validate(name, photo);
        byte[] bytes = new JSONObject().put("v", 1).put("nickname", name)
                .put("avatar", Base64.getEncoder().encodeToString(photo)).toString().getBytes(StandardCharsets.UTF_8);
        if (bytes.length > MAX_FILE) throw new Failure(INVALID);
        load(expected, true);
        if (name.equals(expected.nickname) && Arrays.equals(photo, expected.avatar)) return expected;

        boolean create = expected.itemId.isEmpty();
        String owner = expected.owner;
        if (owner == null) owner = AccountMailbox.probeOwner(token, client, expected.rootId);
        String path = create ? ITEMS + expected.rootId + ":/" + FILE + ":/content?@microsoft.graph.conflictBehavior=fail"
                : ITEMS + expected.itemId + "/content";
        Request.Builder upload = request(path).put(RequestBody.create(bytes, MediaType.get("application/octet-stream")));
        if (create) upload.header("If-None-Match", "*");
        else upload.header("If-Match", expected.etag);
        JSONObject receipt = metadata(upload, false);
        String id = GraphDirectory.itemId(receipt);
        JSONObject parent = receipt.optJSONObject("parentReference");
        if (expected.rootId.equals(id) || (!create && !id.equals(expected.itemId))
                || (receipt.has("name") && !FILE.equals(receipt.opt("name")))
                || (receipt.has("file") && receipt.optJSONObject("file") == null)
                || (receipt.has("size") && receipt.optLong("size", -1) != bytes.length)
                || (!receipt.isNull("parentReference") && (parent == null || (!parent.isNull("id")
                    && !expected.rootId.equals(parent.opt("id")))))
                || expected.etag.equals(receipt.opt("eTag"))) throw new Failure(CHANGED);
        boolean verified = GraphPrivacy.verified(receipt, owner);
        if (verified && parent != null && !parent.isNull("id") && receipt.has("size")
                && receipt.has("name") && receipt.has("file") && !receipt.isNull("eTag")) {
            return new Snapshot(expected.rootId, owner, entry(receipt, expected.rootId), name, photo);
        }
        // Graph can return only a subset of the driveItem. Never repeat the PUT.
        Snapshot actual = load(new Snapshot(expected.rootId, owner, null, "", new byte[0]), false);
        if (!expected.rootId.equals(actual.rootId) || !id.equals(actual.itemId)
                || expected.etag.equals(actual.etag) || !name.equals(actual.nickname)
                || !Arrays.equals(photo, actual.avatar)
                || (!receipt.isNull("eTag") && !actual.etag.equals(receipt.opt("eTag"))))
            throw new Failure(CHANGED);
        return actual;
    }

    private Request.Builder request(String url) throws Failure {
        if (Thread.currentThread().isInterrupted()) throw new Failure("已取消资料同步。");
        return new Request.Builder().url(url).header("Authorization", "Bearer " + token)
                .header("Accept-Encoding", "identity").header("Cache-Control", "no-cache");
    }

    private JSONObject metadata(Request.Builder query, boolean optional) throws IOException, JSONException {
        Request request = query.build();
        try (Response response = client.newCall(request).execute()) {
            int status = response.code();
            if (optional && status == 404) return null;
            if (status == 401 || status == 403) throw new Failure(LOGIN);
            if (status == 404 || status == 409 || status == 412) throw new Failure(CHANGED);
            if (status == 429 || status >= 500) throw new Failure("OneDrive 繁忙，请稍后刷新资料。");
            boolean put = "PUT".equals(request.method());
            boolean create = put && "*".equals(request.header("If-None-Match"));
            boolean success = create ? status == 201 : status == 200 || (put && status == 201);
            ResponseBody body = response.body();
            if (!success || body == null || body.contentLength() > MAX_META
                    || !"identity".equalsIgnoreCase(response.header("Content-Encoding", "identity"))
                    || body.source().request(MAX_META + 1L)) throw new Failure(INVALID);
            return json(body.source().readByteArray());
        }
    }

    private static JSONObject json(byte[] bytes) throws IOException, JSONException {
        String text = StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString();
        JSONTokener reader = new JSONTokener(text);
        JSONObject result = new JSONObject(reader);
        if (reader.nextClean() != 0) throw new Failure(INVALID);
        return result;
    }

    // Android's JSONObject silently overwrites duplicate keys. Require exactly
    // three scalar fields before treating this document as safe to replace.
    private static JSONObject profileData(byte[] bytes) throws IOException, JSONException {
        JSONTokener in = new JSONTokener(StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(bytes)).toString());
        JSONObject result = new JSONObject();
        for (int i = 0; i < 3; i++) {
            if (in.nextClean() != (i == 0 ? '{' : ',') || in.nextClean() != '"') throw new Failure(INVALID);
            String key = in.nextString('"');
            if (result.has(key) || in.nextClean() != ':') throw new Failure(INVALID);
            if (key.equals("v")) {
                if (in.nextClean() != '1') throw new Failure(INVALID);
                result.put(key, 1);
            } else {
                if ((!key.equals("nickname") && !key.equals("avatar")) || in.nextClean() != '"')
                    throw new Failure(INVALID);
                result.put(key, in.nextString('"'));
            }
        }
        if (in.nextClean() != '}' || in.nextClean() != 0) throw new Failure(INVALID);
        return result;
    }

    private static void validate(String name, byte[] photo) throws Failure {
        if (name == null || !name.equals(AppProfile.nickname(name)) || photo.length > MAX_PHOTO)
            throw new Failure(INVALID);
        if (photo.length == 0) return;
        // Bound the raster before Android's decoder sees any compressed data.
        int n = photo.length;
        if (n < 16 || word(photo, 0) != 0xffd8 || word(photo, n - 2) != 0xffd9) throw new Failure(INVALID);
        boolean frame = false;
        for (int p = 2; p + 4 <= n;) {
            int marker = word(photo, p), size = word(photo, p + 2);
            if (marker < 0xffc0 || size < 2 || size > n - p - 2 || marker == 0xffe1 || marker == 0xfffe)
                throw new Failure(INVALID);
            if (marker == 0xffc0 || marker == 0xffc2) {
                if (frame || size < 11 || photo[p + 4] != 8 || word(photo, p + 5) != 192
                        || word(photo, p + 7) != 192) throw new Failure(INVALID);
                frame = true;
            } else if (marker == 0xffda && frame) return;
            p += size + 2;
        }
        throw new Failure(INVALID);
    }

    private static int word(byte[] data, int offset) {
        return (data[offset] & 255) << 8 | (data[offset + 1] & 255);
    }
}
