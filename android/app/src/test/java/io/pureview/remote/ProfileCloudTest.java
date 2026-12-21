package io.pureview.remote;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import okhttp3.OkHttpClient;
import okhttp3.Protocol;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;
import okio.Buffer;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

import io.pureview.remote.ProfileCloud.Failure;
import io.pureview.remote.ProfileCloud.Snapshot;

public final class ProfileCloudTest {
    private static final String TOKEN = "synthetic-token", TAG = "\"v1\"", NEXT = "\"v2\"";
    private static final String NAME = "pureview-profile-v1.json";
    private static final String CONTENT = "{\"v\":1,\"nickname\":\"书房用户\",\"avatar\":\"\"}";

    private static final class Script {
        final List<Request> sent = new ArrayList<>();
        final ArrayDeque<Response.Builder> replies = new ArrayDeque<>();
        final OkHttpClient client = new OkHttpClient.Builder().followRedirects(false).addInterceptor(chain -> {
            Request req = chain.request();
            sent.add(req);
            assertTrue(req.url().isHttps());
            if ("graph.microsoft.com".equals(req.url().host())) {
                assertEquals("Bearer " + TOKEN, req.header("Authorization"));
                assertTrue(req.url().toString().startsWith(GraphDirectory.DRIVE));
            } else {
                assertEquals("my.microsoftpersonalcontent.com", req.url().host());
                assertNull(req.header("Authorization"));
                assertNull(req.header("If-Match"));
                assertEquals("GET", req.method());
            }
            if (replies.isEmpty()) fail("Unexpected network request");
            return replies.remove().message("synthetic").protocol(Protocol.HTTP_1_1).request(req).build();
        }).build();
        Script reply(int code, Object data) {
            replies.add(new Response.Builder().code(code).body(ResponseBody.create(data.toString(), null)));
            return this;
        }
        Script ok(Object data) { return reply(200, data); }
        Script absent() throws Exception { return ok(folder()).reply(404, ""); }
        Script profile(String data) throws Exception {
            return ok(folder()).ok(file(data)).ok(data).ok(file(data));
        }
        Snapshot read(Snapshot old) throws IOException {
            return ProfileCloud.read(TOKEN, old, client);
        }
        Snapshot write(Snapshot expected, String name, byte[] photo) throws IOException {
            return ProfileCloud.write(TOKEN, expected, name, photo, client);
        }
        void denied() {
            Failure e = assertThrows(Failure.class, () -> read(null));
            assertNull(e.getCause());
            assertFalse(e.getMessage().contains(TOKEN));
            for (Request r : sent) assertEquals("GET", r.method());
        }
    }

    private static JSONObject person(String id) throws Exception {
        return new JSONObject().put("user", new JSONObject().put("id", id));
    }

    private static JSONObject folder() throws Exception {
        return new JSONObject().put("id", "folder!1").put("folder", new JSONObject())
                .put("shared", new JSONObject().put("scope", "anonymous").put("owner", person("alice")));
    }

    private static JSONObject file(String data) throws Exception {
        return new JSONObject().put("name", NAME).put("id", "file!2").put("file", new JSONObject())
                .put("size", data.getBytes(StandardCharsets.UTF_8).length).put("eTag", TAG)
                .put("createdBy", person("alice")).put("lastModifiedBy", person("alice"))
                .put("parentReference", new JSONObject().put("id", "folder!1"));
    }

    // A plain 192×192 grayscale JPEG without EXIF.
    private static byte[] jpeg() {
        return Base64.getDecoder().decode(
                "/9j/4AAQSkZJRgABAgAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIs"
                + "IxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCADAAMABAREA/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcI"
                + "CQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcY"
                + "GRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKj"
                + "pKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/9oACAEBAAA/APn+"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiii"
                + "iiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiiv/9k=");
    }

    @Test public void emptyAccountDoesNotProbeOrUploadOnLoginAndConditionalCreateOnly() throws Exception {
        JSONObject unknown = folder();
        unknown.remove("shared");
        Script quiet = new Script().ok(unknown).reply(404, "missing");
        Snapshot empty = quiet.read(null);
        assertEquals("", empty.nickname);
        assertEquals("", empty.itemId);
        assertEquals(0, empty.avatar.length);
        assertEquals(2, quiet.sent.size());
        Script create = new Script().absent().reply(201, file(CONTENT));
        Snapshot saved = create.write(new Script().absent().read(null), "书房用户", new byte[0]);
        assertEquals("书房用户", saved.nickname);
        assertEquals("file!2", saved.itemId);
        Request put = create.sent.get(2);
        assertEquals("*", put.header("If-None-Match"));
        assertEquals("fail", put.url().queryParameter("@microsoft.graph.conflictBehavior"));
        assertTrue(put.url().encodedPath().endsWith("/folder!1:/" + NAME + ":/content"));
        Buffer body = new Buffer();
        put.body().writeTo(body);
        JSONObject stored = new JSONObject(body.readUtf8());
        assertEquals(1, stored.getInt("v"));
        assertEquals("", stored.getString("avatar"));
        assertEquals(saved.nickname, stored.getString("nickname"));
    }

    @Test public void verifiedRedirectNoBearerAndNoRepeatedDownload() throws Exception {
        byte[] photo = jpeg();
        String data = CONTENT.replace("\"avatar\":\"\"", "\"avatar\":\"" + Base64.getEncoder().encodeToString(photo) + "\"");
        Script s = new Script().ok(folder()).ok(file(data)).reply(302, "");
        s.replies.getLast().header("Location", "https://my.microsoftpersonalcontent.com/image?signature=temporary");
        Snapshot profile = s.ok(data).ok(file(data)).read(null);
        assertArrayEquals(photo, profile.avatar);
        assertEquals("书房用户", profile.nickname);
        assertEquals(TAG, s.sent.get(2).header("If-Match"));
        assertSame(profile, s.ok(folder()).ok(file(data)).read(profile));
        assertEquals(7, s.sent.size());
    }

    @Test public void writesOnlyTheObservedVersionAndChecksSparseReceipt() throws Exception {
        String updated = CONTENT.replace("书房用户", "新用户");
        Snapshot before = new Script().profile(CONTENT).read(null);
        JSONObject item = file(updated).put("eTag", NEXT);
        Script s = new Script().ok(folder()).ok(file(CONTENT)).ok(new JSONObject().put("id", before.itemId))
                .ok(folder()).ok(item).ok(updated).ok(item);
        Snapshot result = s.write(before, "新用户", new byte[0]);
        assertEquals("新用户", result.nickname);
        assertEquals(NEXT, result.etag);
        assertEquals(TAG, s.sent.get(2).header("If-Match"));
        assertEquals(GraphDirectory.ITEMS + "file!2/content", s.sent.get(2).url().toString());
        assertEquals(1, s.sent.stream().filter(r -> r.method().equals("PUT")).count());
    }

    @Test public void rejectsReplacedFilesActorChangesAndStaleVersionsWithoutOverwriting() throws Exception {
        Snapshot before = new Script().profile(CONTENT).read(null);
        for (Script s : new Script[]{
                new Script().ok(folder().put("id", "other")),
                new Script().ok(folder().put("shared", new JSONObject().put("owner", person("bob")))),
                new Script().absent(),
                new Script().ok(folder()).ok(file(CONTENT).put("id", "other")),
                new Script().ok(folder()).ok(file(CONTENT).put("eTag", NEXT)),
                new Script().ok(folder()).ok(file(CONTENT).put("lastModifiedBy", person("bob")))}) {
            assertThrows(Failure.class, () -> s.write(before, "新版", new byte[0]));
            for (Request r : s.sent) assertEquals("GET", r.method());
        }
        Script stale = new Script().ok(folder()).ok(file(CONTENT)).reply(412, TOKEN);
        Failure e = assertThrows(Failure.class, () -> stale.write(before, "新版", new byte[0]));
        assertFalse(e.getMessage().contains(TOKEN));
        assertEquals(3, stale.sent.size());
    }

    @Test public void refusesConflictingRedirectsAndUnverifiedFiles() throws Exception {
        new Script().ok(folder().put("remoteItem", new JSONObject())).denied();
        new Script().ok(folder()).ok(file(CONTENT).put("parentReference", new JSONObject().put("id", "other"))).denied();
        new Script().ok(folder()).ok(file(CONTENT).put("createdBy", person("bob"))).denied();
        new Script().ok(folder()).ok(file(CONTENT).put("size", 65537)).denied();
        new Script().ok(folder()).ok(file(CONTENT)).ok(CONTENT).ok(file(CONTENT).put("eTag", NEXT)).denied();
        Script r = new Script().ok(folder()).ok(file(CONTENT)).reply(302, "");
        r.replies.getLast().header("Location", "https://untrusted.invalid/" + TOKEN);
        r.denied();
    }

    @Test public void rejectsUnknownSchemasHiddenNamesInvalidOrOversizedImages() throws Exception {
        for (String bad : new String[]{CONTENT.replace("1", "2"), CONTENT.replace("1", "true"),
                CONTENT.replace("1", "1,\"v\":1"), CONTENT.replace("1", "1,\"other\":0"),
                CONTENT + CONTENT, CONTENT.replace("书房用户", "a\\n"),
                CONTENT.replace("avatar\":\"\"", "avatar\":\"AA==\"")})
            new Script().profile(bad).denied();
        Snapshot before = new Script().absent().read(null);
        Script s = new Script();
        byte[] wrongSize = jpeg();
        for (int i = 0; i < wrongSize.length - 9; i++) {
            if ((wrongSize[i] & 255) == 0xff && (wrongSize[i + 1] & 255) == 0xc0) {
                wrongSize[i + 6]++;
                break;
            }
        }
        for (byte[] bad : new byte[][]{wrongSize, new byte[45001], new byte[]{0, 0, 1}}) {
            assertThrows(Failure.class, () -> s.write(before, "错误头像", bad));
        }
        assertTrue(s.sent.isEmpty());
    }
}
