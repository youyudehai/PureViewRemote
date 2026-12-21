package io.pureview.remote;

import java.io.IOException;
import java.util.ArrayDeque;
import java.util.ArrayList;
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

/** Complete Graph transactions with synthetic responses only. */
public final class AccountMailboxTest {
    private static final String TOKEN = "simulated_do_not_log";
    private static final String DID = "12345678", NAME = "pvs1-" + DID + ".pvaccess";
    private static final String DIR = "folder!1", FILE = "item!2";
    private static final String TAG = "\"{version},1\"", ASK_TAG = "\"{version},2\"", OK_TAG = "\"{version},3\"";
    private static final String EPOCH = "1".repeat(32);
    private static final String OPEN = "open|" + EPOCH;
    private static final String ASK = "ask|" + EPOCH + "|" + "a".repeat(64);
    private static final String OK = "ok|" + ASK.substring(4) + "|" + "b".repeat(64) + "|" + "c".repeat(24)
            + "|fake_cipher-textBBBBBBBB";
    private static final String CDN = "https://my.microsoftpersonalcontent.com:443/file?signature=" + TOKEN;

    private static final class Script {
        final ArrayDeque<Response.Builder> replies = new ArrayDeque<>();
        final List<Request> sent = new ArrayList<>();
        final OkHttpClient client = new OkHttpClient.Builder().followRedirects(false).addInterceptor(chain -> {
            Request request = chain.request();
            sent.add(request);
            assertTrue(request.url().isHttps());
            assertEquals("identity", request.header("Accept-Encoding"));
            if ("graph.microsoft.com".equals(request.url().host())) {
                assertEquals("Bearer " + TOKEN, request.header("Authorization"));
                assertFalse(request.url().toString().contains(TOKEN));
            } else {
                assertEquals("GET", request.method());
                assertEquals("my.microsoftpersonalcontent.com", request.url().host());
                assertNull(request.header("Authorization"));
                assertNull(request.header("If-Match"));
                assertNull(request.header("If-None-Match"));
                assertNull(request.header("Cookie"));
            }
            if (replies.isEmpty()) fail("Unexpected network access");
            return replies.remove().request(request).protocol(Protocol.HTTP_1_1).message("offline").build();
        }).build();

        Script response(int status, Object body) {
            Buffer bytes = new Buffer().writeUtf8(body.toString());
            replies.add(new Response.Builder().code(status).body(ResponseBody.create(bytes, null, -1L)));
            return this;
        }
        Script ok(Object body) { return response(200, body); }
        Script redirect(String url) {
            response(302, "");
            replies.getLast().header("Location", url);
            return this;
        }
        AccountMailbox box() throws IOException { return new AccountMailbox(TOKEN, DID, client); }
        void denied() {
            sanitized(assertThrows(IOException.class, () -> box().read("")));
            assertTrue(replies.isEmpty());
            for (Request request : sent) assertEquals("GET", request.method());
        }
    }

    private static void sanitized(IOException error) {
        String message = error.getMessage();
        assertNotNull(message);
        for (String part : new String[]{TOKEN, ASK, "https://", "fake_cipher-text"}) assertFalse(message.contains(part));
        assertNull(error.getCause());
    }
    private static JSONObject root() throws Exception {
        return new JSONObject().put("id", DIR).put("folder", new JSONObject());
    }
    private static JSONObject owner(String id) throws Exception {
        return new JSONObject().put("user", new JSONObject().put("id", id));
    }
    private static JSONObject file(String text, String tag) throws Exception {
        return new JSONObject().put("id", FILE).put("name", NAME).put("size", text.length()).put("eTag", tag)
                .put("file", new JSONObject()).put("parentReference", new JSONObject().put("id", DIR))
                .put("createdBy", owner("alice")).put("lastModifiedBy", owner("alice"));
    }
    private static Script opened() throws Exception {
        return new Script().ok(root()).ok(file(OPEN, TAG)).ok(OPEN);
    }

    private static JSONObject brief() throws Exception {
        return new JSONObject().put("id", FILE).put("name", NAME).put("size", ASK.length())
                .put("file", new JSONObject());
    }

    @Test public void acceptsCreatedOnlyOnPutAndIgnoresDifferentFolderEditor() throws Exception {
        JSONObject folder = root().put("createdBy", owner("app")).put("lastModifiedBy", owner("alice"));
        Script script = new Script().ok(folder).ok(file(OPEN, TAG)).ok(OPEN)
                .response(201, file(ASK, ASK_TAG)).response(304, "");
        AccountMailbox box = script.box();
        assertEquals(ASK_TAG, box.write(ASK, box.read("").etag));
        assertNull(box.read(ASK_TAG));
        assertTrue(script.replies.isEmpty());
        new Script().response(201, root()).denied();
        new Script().ok(root()).response(201, file(OPEN, TAG)).denied();
    }

    @Test public void verifiesFolderAndFilePermissionsUsingActiveLoginAppId() throws Exception {
        String appId = "e1b0946d-d094-47c5-baf0-4ac62722ed47";
        JSONObject shared = new JSONObject().put("scope", "users").put("owner", owner("alice"));
        JSONObject folder = root().put("shared", shared);
        JSONObject marker = file(OPEN, TAG).put("shared", shared);
        String acl = "{\"value\":[{\"roles\":[\"write\"],\"grantedTo\":{\"application\":{\"id\":\""
                + appId + "\"}}}]}";
        Script script = new Script().ok(folder).ok(acl).ok(marker).ok(acl).ok(OPEN);
        AccountMailbox box = new AccountMailbox(TOKEN, DID, appId, script.client);
        assertEquals(OPEN, box.read("").text);
        assertEquals(GraphDirectory.ITEMS + DIR + "/permissions", script.sent.get(1).url().toString());
        assertEquals(GraphDirectory.ITEMS + FILE + "/permissions", script.sent.get(3).url().toString());
        Script other = new Script().ok(folder).ok(acl);
        AccountMailbox wrong = new AccountMailbox(TOKEN, DID, "5d9cd326-2be3-41e9-836c-8b76c992b5c4", other.client);
        IOException failure = assertThrows(IOException.class, () -> wrong.read(""));
        sanitized(failure);
        assertTrue(failure.getMessage().contains("AC-SHARE"));
        new Script().ok(root()).ok(file(OPEN, TAG).put("name", "different").put("shared", shared)).denied();
    }

    @Test public void incompletePutReceiptRechecksOriginalFileExactlyOnce() throws Exception {
        for (int success : new int[]{200, 201}) {
            JSONObject receipt = success == 200
                    ? file(ASK, ASK_TAG).put("parentReference", new JSONObject().put("driveType", "personal"))
                    : brief();
            Script script = opened().response(success, receipt).ok(file(ASK, ASK_TAG)).ok(ASK)
                    .ok(file(OK, OK_TAG)).ok(OK);
            AccountMailbox box = script.box();
            String etag = box.write(ASK, box.read("").etag);
            assertEquals(ASK_TAG, etag);
            assertEquals(6, script.sent.size());
            assertEquals("PUT", script.sent.get(3).method());
            assertEquals(TAG, script.sent.get(3).header("If-Match"));
            Request check = script.sent.get(4);
            assertEquals("GET", check.method());
            assertEquals(script.sent.get(1).url(), check.url());
            assertNull(check.header("If-None-Match"));
            assertEquals(ASK_TAG, script.sent.get(5).header("If-Match"));
            assertEquals(OK, box.read(etag).text);
            assertTrue(script.replies.isEmpty());
        }
    }

    @Test public void catchesFastReplyWithoutLosingItsVersionToPolling() throws Exception {
        Script script = opened().response(201, brief()).ok(file(OK, OK_TAG)).ok(OK).response(304, "");
        AccountMailbox box = script.box();
        String cursor = box.write(ASK, box.read("").etag);
        assertNotEquals(TAG, cursor);
        assertNotEquals(OK_TAG, cursor);
        int requests = script.sent.size();
        AccountMailbox.Item reply = box.read(cursor);
        assertEquals(OK, reply.text);
        assertEquals(OK_TAG, reply.etag);
        assertEquals(requests, script.sent.size());
        assertThrows(IOException.class, () -> box.read(cursor));
        assertNull(box.read(reply.etag));
        assertEquals(OK_TAG, script.sent.get(requests).header("If-None-Match"));
        assertTrue(script.replies.isEmpty());
    }

    @Test public void conflictingPartialReceiptsAndConflictingReadbacksAbort() throws Exception {
        for (JSONObject bad : new JSONObject[]{brief().put("id", "different"), brief().put("name", "other"),
                brief().put("parentReference", new JSONObject().put("id", "elsewhere")),
                brief().put("size", ASK.length() + 1), brief().put("size", 4.5),
                brief().put("lastModifiedBy", owner("bob")), brief().put("eTag", "*"),
                brief().put("eTag", TAG), brief().put("remoteItem", new JSONObject())}) {
            Script script = opened().response(201, bad);
            AccountMailbox box = script.box();
            box.read("");
            sanitized(assertThrows(IOException.class, () -> box.write(ASK, TAG)));
            assertEquals(4, script.sent.size());
        }
        for (Script script : new Script[]{
                opened().response(201, brief()).ok(file(ASK, ASK_TAG).put("id", "replaced")),
                opened().response(201, brief()).ok(file(ASK, TAG)),
                opened().response(201, brief()).ok(file(ASK, ASK_TAG)).ok(ASK.replace("a".repeat(64), "d".repeat(64))),
                opened().response(201, brief()).ok(file(ASK, ASK_TAG).put("shared", new JSONObject()))
                        .response(403, TOKEN),
                opened().response(201, brief()).ok(file(ASK, ASK_TAG).put("createdBy", owner("bob"))
                        .put("lastModifiedBy", owner("bob"))),
                opened().response(201, brief()).ok(file(OK, OK_TAG)).ok(OK.replace("a".repeat(64), "d".repeat(64))),
                opened().response(201, brief()).redirect(CDN)}) {
            AccountMailbox box = script.box();
            box.read("");
            sanitized(assertThrows(IOException.class, () -> box.write(ASK, TAG)));
            assertThrows(IOException.class, () -> box.write(ASK, TAG));
            assertTrue(script.replies.isEmpty());
            assertEquals(1, script.sent.stream().filter(r -> r.method().equals("PUT")).count());
        }
    }

    @Test public void missingActorMayBeConfirmedOnlyBySameFileVersion() throws Exception {
        for (boolean match : new boolean[]{true, false}) {
            JSONObject projected = file(OK, OK_TAG);
            projected.remove("createdBy");
            Script script = opened().ok(file(ASK, ASK_TAG)).ok(projected).ok(OK)
                    .ok(file(OK, match ? OK_TAG : TAG));
            AccountMailbox box = script.box();
            box.write(ASK, box.read("").etag);
            if (match) assertEquals(OK, box.read(ASK_TAG).text);
            else sanitized(assertThrows(IOException.class, () -> box.read(ASK_TAG)));
            assertEquals(GraphDirectory.ITEMS + FILE, script.sent.get(6).url().toString());
            assertTrue(script.replies.isEmpty());
        }
    }

    @Test public void diagnosticsSeparateFolderFileWriteAndPermissionErrors() throws Exception {
        IOException rootError = assertThrows(IOException.class, () -> new Script().response(400, TOKEN).box().read(""));
        IOException fileError = assertThrows(IOException.class, () -> new Script().ok(root())
                .response(400, TOKEN).box().read(""));
        IOException privacy = assertThrows(IOException.class, () -> new Script().ok(root()
                .put("shared", new JSONObject())).response(403, TOKEN).box().read(""));
        AccountMailbox box = opened().response(400, TOKEN).box();
        box.read("");
        IOException write = assertThrows(IOException.class, () -> box.write(ASK, TAG));
        for (IOException error : new IOException[]{rootError, fileError, privacy, write}) sanitized(error);
        assertTrue(rootError.getMessage().contains("AC-ROOT"));
        assertTrue(fileError.getMessage().contains("AC-FILE"));
        assertTrue(write.getMessage().contains("AC-PUT"));
        assertTrue(privacy.getMessage().contains("AC-ACL"));
    }

    @Test public void readsOnlyPrivateFolderAndWritesOneConditionalPublicRequest() throws Exception {
        Script script = new Script().ok(root()).ok(file(OPEN, TAG)).redirect(CDN).ok(OPEN)
                .ok(file(ASK, ASK_TAG)).response(304, "").ok(file(ASK, ASK_TAG)).ok(file(OK, OK_TAG)).ok(OK);
        AccountMailbox box = script.box();
        AccountMailbox.Item first = box.read("");
        assertEquals(OPEN, first.text);
        assertEquals(TAG, first.etag);
        String etag = box.write(ASK, first.etag);
        assertEquals(ASK_TAG, etag);
        assertNull(box.read(etag));
        assertNull(box.read(etag));
        AccountMailbox.Item reply = box.read(etag);
        assertEquals(OK, reply.text);
        assertEquals(OK_TAG, reply.etag);
        assertTrue(script.replies.isEmpty());
        List<Request> sent = script.sent;
        assertEquals(9, sent.size());
        assertEquals("/v1.0/me/drive/special/approot", sent.get(0).url().encodedPath());
        assertEquals("/v1.0/me/drive/items/" + DIR + ":/" + NAME, sent.get(1).url().encodedPath());
        assertEquals("/v1.0/me/drive/items/" + FILE + "/content", sent.get(2).url().encodedPath());
        assertEquals(TAG, sent.get(2).header("If-Match"));
        Request put = sent.get(4);
        assertEquals("PUT", put.method());
        assertEquals(sent.get(2).url(), put.url());
        assertEquals(TAG, put.header("If-Match"));
        Buffer bytes = new Buffer();
        put.body().writeTo(bytes);
        assertEquals(ASK, bytes.readUtf8());
        for (int i = 5; i <= 7; i++) assertEquals(ASK_TAG, sent.get(i).header("If-None-Match"));
        assertEquals(OK_TAG, sent.get(8).header("If-Match"));
        sanitized(assertThrows(IOException.class, () -> box.write(ASK, reply.etag)));
    }

    @Test public void missingOrUntrustedFolderOrFileDoesNotTriggerUpload() throws Exception {
        for (String facet : new String[]{"deleted", "remoteItem"}) {
            new Script().ok(root().put(facet, new JSONObject())).denied();
            new Script().ok(root()).ok(file(OPEN, TAG).put(facet, new JSONObject())).denied();
        }
        Script folder = new Script().ok(root().put("shared", new JSONObject())).response(403, TOKEN);
        folder.denied();
        assertEquals("/v1.0/me/drive/items/" + DIR + "/permissions", folder.sent.get(1).url().encodedPath());
        Script item = new Script().ok(root()).ok(file(OPEN, TAG).put("shared", new JSONObject())).response(403, TOKEN);
        item.denied();
        assertEquals("/v1.0/me/drive/items/" + FILE + "/permissions", item.sent.get(2).url().encodedPath());
        for (JSONObject invalid : new JSONObject[]{
                file(OPEN, TAG).put("name", "pvs1-87654321.pvaccess"),
                file(OPEN, TAG).put("parentReference", new JSONObject().put("id", "elsewhere")),
                file(OPEN, TAG).put("id", "../foo"), file(OPEN, TAG).put("id", DIR),
                file(OPEN, TAG).put("folder", new JSONObject()), file(OPEN, TAG).put("size", 1025),
                file(OPEN, TAG).put("lastModifiedBy", owner("bob")),
                file(OPEN, TAG).put("createdBy", owner(" ")),
                file(OPEN, "*"), file(OPEN, "\"foo\",\"bar\""), file(OPEN, "bare")}) {
            new Script().ok(root()).ok(invalid).denied();
        }
        new Script().ok(root()).response(404, TOKEN).denied();
        new Script().response(304, TOKEN).denied();
        new Script().response(200, "x".repeat(32769)).denied();
        for (String bad : new String[]{"other app data", OPEN + "\n", OPEN + "|extra", "open|abc", "ok|" + TOKEN}) {
            new Script().ok(root()).ok(file(bad, TAG)).ok(bad).denied();
        }
        new Script().ok(root()).ok(file(OPEN, TAG)).ok(OPEN + "x").denied();
    }

    @Test public void rejectsWritesWithoutLiveMatchingEpochAndVersion() throws Exception {
        Script script = opened();
        for (String invalid : new String[]{"123../foo", "lowercase", "12", null}) {
            assertThrows(IOException.class, () -> new AccountMailbox(TOKEN, invalid, script.client));
        }
        assertThrows(IOException.class, () -> new AccountMailbox("bad\ntoken", DID, script.client));
        AccountMailbox box = script.box();
        assertThrows(IOException.class, () -> box.write(ASK, TAG));
        assertThrows(IOException.class, () -> box.read("*"));
        assertTrue(script.sent.isEmpty());
        box.read("");
        assertThrows(IOException.class, () -> box.write(ASK, "\"obsolete\""));
        for (String value : new String[]{null, OPEN, OK, ASK + "1", ASK.replace('1', '2'), ASK.toUpperCase(),
                ASK + "\n", TOKEN, "ask|" + EPOCH + "|bad"}) {
            sanitized(assertThrows(IOException.class, () -> box.write(value, TAG)));
        }
        assertEquals(3, script.sent.size());
    }

    @Test public void redirectsAndWriteConflictsNeverRetryOrExposeSecrets() throws Exception {
        new Script().redirect(CDN).denied();
        new Script().ok(root()).ok(file(OPEN, TAG)).redirect("https://evil.example/" + TOKEN).denied();
        new Script().ok(root()).ok(file(OPEN, TAG)).redirect(CDN).redirect(CDN).denied();
        for (Script script : new Script[]{opened().redirect(CDN), opened().response(412, TOKEN),
                opened().response(403, TOKEN), opened().ok(file(ASK, ASK_TAG).put("id", "changed")),
                opened().ok(file(ASK, TAG)), opened().ok(file(OPEN, ASK_TAG))}) {
            AccountMailbox box = script.box();
            box.read("");
            sanitized(assertThrows(IOException.class, () -> box.write(ASK, TAG)));
            sanitized(assertThrows(IOException.class, () -> box.write(ASK, TAG)));
            assertEquals(4, script.sent.size());
            assertTrue(script.replies.isEmpty());
        }
        OkHttpClient failed = new OkHttpClient.Builder().addInterceptor(chain -> {
            throw new IOException(TOKEN + CDN);
        }).build();
        sanitized(assertThrows(IOException.class, () -> new AccountMailbox(TOKEN, DID, failed).read("")));
    }

    @Test public void requiresFreshReplyFromSameUserAndOriginalHostEpoch() throws Exception {
        String changed = OK.replace(EPOCH, "2".repeat(32));
        for (Script script : new Script[]{opened().ok(file(ASK, ASK_TAG)).ok(file(changed, OK_TAG)).ok(changed),
                opened().ok(file(ASK, ASK_TAG)).ok(file(OK, OK_TAG).put("lastModifiedBy", new JSONObject())).ok(OK),
                opened().ok(file(ASK, ASK_TAG)).ok(file(OK, OK_TAG).put("id", "different"))}) {
            AccountMailbox box = script.box();
            box.read("");
            box.write(ASK, TAG);
            sanitized(assertThrows(IOException.class, () -> box.read(ASK_TAG)));
            assertTrue(script.replies.isEmpty());
        }
    }
}
