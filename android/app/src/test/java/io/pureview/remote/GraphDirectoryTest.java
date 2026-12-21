package io.pureview.remote;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import okhttp3.OkHttpClient;
import okhttp3.Protocol;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;
import okio.Buffer;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

/** All requests terminate in an in-memory interceptor, before DNS or network I/O. */
public final class GraphDirectoryTest {
    private static final String TOKEN = "simulated_access_token";
    private static final String DRIVE = "https://graph.microsoft.com/v1.0/me/drive/";
    private static final String CHILDREN = DRIVE + "items/drive!1/children?";
    private static final String ROOT = "{\"id\":\"drive!1\",\"folder\":{}}";
    private static final String LIST = "pva1-00112233445566778899aabbccddeeff.pvlist";
    private static final String LINK = "pvm1-12345678.pvlink";
    private static final String CDN = "https://abc.files.1drv.com/content?signature=do-not-echo";

    private static final class Script {
        final List<Request> sent = new ArrayList<>();
        final ArrayDeque<Response.Builder> replies = new ArrayDeque<>();
        final OkHttpClient client = new OkHttpClient.Builder().addInterceptor(chain -> {
            Request request = chain.request();
            sent.add(request);
            assertEquals("GET", request.method());
            assertEquals("identity", request.header("Accept-Encoding"));
            assertFalse(request.url().toString().contains(TOKEN));
            if ("graph.microsoft.com".equals(request.url().host())) {
                assertEquals("Bearer " + TOKEN, request.header("Authorization"));
            } else {
                assertNull(request.header("Authorization"));
                assertNull(request.header("If-Match"));
                assertNull(request.header("Cookie"));
            }
            if (replies.isEmpty()) throw new AssertionError("unexpected request");
            return replies.remove().request(request).protocol(Protocol.HTTP_1_1).message("offline").build();
        }).build();

        Script response(int code, String body) {
            Buffer bytes = new Buffer().writeUtf8(body);
            // Unknown length exercises the bounded streaming path, including oversized bodies.
            replies.add(new Response.Builder().code(code).body(ResponseBody.create(bytes, null, -1L)));
            return this;
        }

        Script ok(String value) { return response(200, value); }
        Script redirect(String location) {
            response(302, "");
            Response.Builder last = replies.getLast();
            if (location != null) last.addHeader("Location", location);
            return this;
        }

        IOException failed() {
            IOException failure = assertThrows(IOException.class, () -> GraphDirectory.read(TOKEN, false, client));
            assertFalse(failure.getMessage().contains(TOKEN));
            assertFalse(failure.getMessage().contains("do-not-echo"));
            assertNull(failure.getCause());
            assertTrue(replies.isEmpty());
            return failure;
        }

        void failsWith(String diagnostic) {
            String message = failed().getMessage();
            assertTrue(message, message.contains(diagnostic));
            assertFalse(message.contains("https://"));
        }
    }

    private static JSONObject item(String id, String name, int size) throws Exception {
        return new JSONObject().put("id", id).put("name", name).put("size", size)
                .put("file", new JSONObject()).put("eTag", "\"{TEST},1\"");
    }

    private static String page(String next, JSONObject... items) throws Exception {
        JSONArray values = new JSONArray();
        for (JSONObject item : items) values.put(item);
        return new JSONObject().put("value", values).put("@odata.nextLink", next).toString();
    }

    private static Script listing(JSONObject... items) throws Exception {
        return new Script().ok(ROOT).ok(page(null, items));
    }

    @Test public void readsDefaultFolderAndStripsGraphHeadersBeforeCdn() throws Exception {
        String next = CHILDREN.replace("!", "%21") + "$skiptoken=test%2Bpage";
        String link = "https://10.126.126.1:8443/#pvpin=" + PairingTest.DIGEST + "&did=12345678&mesh=1";
        Script script = new Script().ok(ROOT)
                .ok(page(next, item("doc!1", LIST, 2), item("vault", "pv1-any.pvault", 42),
                        new JSONObject().put("deleted", new JSONObject())))
                .ok(page(null, item("doc!2", LINK, link.length()), item("photo", "Photo.jpg", 900000)))
                .redirect(CDN).ok("{}").ok(link);
        Map<String, byte[]> result = GraphDirectory.read(TOKEN, false, script.client);
        assertEquals(2, result.size());
        assertArrayEquals("{}".getBytes(StandardCharsets.UTF_8), result.get(LIST));
        assertArrayEquals(link.getBytes(StandardCharsets.UTF_8), result.get(LINK));
        assertEquals(6, script.sent.size());
        assertTrue(script.sent.get(0).url().toString().startsWith(DRIVE + "root:/PureView%20Remote%20-%20Account?"));
        assertTrue(script.sent.get(1).url().toString().startsWith(CHILDREN));
        assertEquals(next, script.sent.get(2).url().toString());
        assertEquals(DRIVE + "items/doc!1/content", script.sent.get(3).url().toString());
        assertEquals("\"{TEST},1\"", script.sent.get(3).header("If-Match"));
        assertEquals(CDN, script.sent.get(4).url().toString());
        assertEquals(DRIVE + "items/doc!2/content", script.sent.get(5).url().toString());
    }

    @Test public void appFolderIsSeparateAndEmptyIsAllowed() throws Exception {
        Script script = listing();
        assertTrue(GraphDirectory.read(TOKEN, true, script.client).isEmpty());
        assertEquals(2, script.sent.size());
        assertTrue(script.sent.get(0).url().toString().startsWith(DRIVE + "special/approot?"));
    }

    @Test public void rejectsPaginationOutsideChosenFolderAndLoops() throws Exception {
        for (String page : new String[]{CHILDREN.replace("drive!", "other!") + "x",
                CHILDREN.replace("graph.microsoft.com", "other.example") + "x",
                CHILDREN + "x#fragment", CHILDREN + "a\\b", CHILDREN + "a\nb",
                CHILDREN.replace("/children?", "/../children?") + "x"}) {
            new Script().ok(ROOT).ok(page(page)).failsWith("OD-P");
        }
        String next = page(CHILDREN + "$skiptoken=repeat");
        new Script().ok(ROOT).ok(next).ok(next).failsWith("OD-P");
        Script pages = new Script().ok(ROOT);
        for (int i = 0; i < 8; i++) pages.ok(page(CHILDREN + "page=" + i));
        pages.failsWith("OD-P");
    }

    @Test public void acceptsPersonalDownloadsWithDefaultPortAndSignedQuery() throws Exception {
        String query = "UniqueId={01234567-89AB-CDEF-0123-456789ABCDEF}&authkey=do-not-echo%2B%3D&v=1&v=2";
        for (String host : new String[]{"my.microsoftpersonalcontent.com", "onedrive.live.com",
                "storage.live.com", "files.live.com", "cache.onedrive.live.com", "cdn.storage.live.com",
                "web.files.live.com", "cdn.files.1drv.com", "test-my.sharepoint.com"}) {
            for (String port : new String[]{"", ":443"}) {
                String location = "https://" + host.toUpperCase(Locale.ROOT) + port + "/download?" + query;
                Script script = listing(item("doc", LIST, 2)).redirect(location).ok("{}");
                Map<String, byte[]> result = GraphDirectory.read(TOKEN, true, script.client);
                assertArrayEquals("{}".getBytes(StandardCharsets.UTF_8), result.get(LIST));
                assertEquals(4, script.sent.size());
                Request download = script.sent.get(3);
                assertTrue(download.url().isHttps());
                assertEquals(host, download.url().host());
                assertEquals(443, download.url().port());
                assertEquals(query, download.url().encodedQuery());
                assertNull(download.header("Authorization"));
                assertNull(download.header("If-Match"));
                assertTrue(script.replies.isEmpty());
            }
        }
    }

    @Test public void rejectsInvalidRedirectsAndSecondHop() throws Exception {
        JSONObject one = item("doc", LIST, 2);
        for (String url : new String[]{null, "/relative", "http://abc.1drv.com/file", "https://1drv.com/file",
                "https://abc.1drv.com.attacker.example/file", "https://abc.1drv.com:444/file",
                "https://abc.1drv.com:/file", "https://abc.1drv.com:0443/file",
                "https://abc.1drv.com:443:443/file", "https://@abc.1drv.com/file",
                "https://prefix.my.microsoftpersonalcontent.com/file", "https://microsoftpersonalcontent.com/file",
                "https://untrusted.live.com/file", "https://bad..files.live.com/file",
                "https://-bad.1drv.com/file", "https://bad-.1drv.com/file", "https://bad_name.1drv.com/file",
                "https://" + "a".repeat(64) + ".1drv.com/file", "https://%61bc.1drv.com/file",
                "https://files.live.com./file", "https://files.live.com/file?x=has space",
                "https://files.live.com/file?x=%", "https://files.live.com/file?x=%2g",
                "https://user@abc.1drv.com/file", "https://abc.1drv.com/file#fragment",
                "https://evil.test\\@abc.1drv.com/file", "https://graph.microsoft.com/v1.0/me"}) {
            listing(one).redirect(url).failsWith("OD-D");
        }
        Script duplicate = listing(one).redirect(CDN);
        duplicate.replies.getLast().addHeader("Location", CDN);
        duplicate.failsWith("OD-D");
        new Script().redirect(CDN).failsWith("OD-G");
        new Script().ok(ROOT).redirect(CDN).failsWith("OD-G");
        listing(one).response(307, "").failsWith("OD-G");
        listing(one).redirect(CDN).redirect(CDN).failsWith("OD-R");
        listing(one).redirect(CDN).response(307, "").failsWith("OD-R");
        listing(one).redirect(CDN).response(403, TOKEN).failed();
    }

    @Test public void rejectsUnsafeMetadataAndConflictsBeforeAnyDownload() throws Exception {
        JSONObject one = item("doc", LIST, 2);
        for (String root : new String[]{"{\"id\":\"../me\",\"folder\":{}}", "{\"id\":\"ok\"}",
                "{\"id\":\"ok\",\"folder\":{},\"remoteItem\":{}}"}) new Script().ok(root).failed();
        for (JSONObject bad : new JSONObject[]{item("bad/id", LINK, 2), item("doc2", LIST, 2),
                item("doc", LINK, 2), item("doc2", LIST.toUpperCase(Locale.ROOT), 2),
                item("doc2", LINK.replace(".", " (copy)."), 2),
                item("doc2", LINK, 2).put("remoteItem", new JSONObject()),
                item("doc2", LINK, 2).put("folder", new JSONObject()),
                item("doc2", LINK, 2).put("eTag", "*"), item("doc2", LINK, 2).put("size", 1.5)}) {
            listing(one, bad).failed();
        }
    }

    @Test public void boundsEachNamespaceAndEachReceivedBody() throws Exception {
        for (JSONObject bad : new JSONObject[]{item("a", LINK, 321), item("b", LIST, 65537), item("c", LIST, 0)}) {
            listing(bad).failed();
        }
        for (boolean links : new boolean[]{true, false}) {
            JSONObject[] items = new JSONObject[links ? 129 : 65];
            for (int i = 0; i < items.length; i++) {
                String name = links ? "pvm1-" + (10000 + i) + ".pvlink"
                        : String.format(Locale.ROOT, "pva1-%032x.pvlist", i);
                items[i] = item("doc" + i, name, 10);
            }
            listing(items).failed();
        }
        listing(item("doc", LIST, 2)).ok("x").failed();
        listing(item("doc", LINK, 320)).ok("x".repeat(321)).failed();
        new Script().ok("x".repeat(512 * 1024 + 1)).failed();
    }

    @Test public void diagnosticsNeverRevealCredentialsOrResponseData() {
        Script script = new Script();
        for (String bad : new String[]{null, "", TOKEN + "\nHeader", "two words"}) {
            assertThrows(IOException.class, () -> GraphDirectory.read(bad, false, script.client));
        }
        assertTrue(script.sent.isEmpty());
        for (int code : new int[]{401, 403, 404, 409, 412, 429, 502}) {
            new Script().response(code, TOKEN).failed();
        }
        OkHttpClient networkFailure = new OkHttpClient.Builder().addInterceptor(chain -> {
            throw new IOException(TOKEN + CDN);
        }).build();
        IOException failure = assertThrows(IOException.class, () -> GraphDirectory.read(TOKEN, true, networkFailure));
        assertFalse(failure.getMessage().contains(TOKEN));
        assertNull(failure.getCause());
    }

    private static JSONObject marker(String did, int size, long when) throws Exception {
        return item("online!" + did, "pvonline1-" + did + ".pvstatus", size)
                .put("lastModifiedDateTime", java.time.Instant.ofEpochSecond(when).toString());
    }

    @Test public void readsStatusWithDirectoryWithoutDownloadingHeartbeats() throws Exception {
        long now = 1800000000L;
        Script script = listing(item("doc", LIST, 2), marker("12345678", 16, now - 150),
                marker("87654321", 17, now), marker("FREE", 16, now + 61)).ok("{}");
        DevicePresence seen = new DevicePresence();
        Map<String, byte[]> files = GraphDirectory.read(TOKEN, true, script.client, seen);
        assertEquals(1, files.size());
        assertTrue(files.containsKey(LIST));
        assertEquals(3, script.sent.size());
        assertTrue(script.sent.get(1).url().toString().contains("lastModifiedDateTime"));
        assertEquals("no-cache", script.sent.get(1).header("Cache-Control"));
        assertEquals(DevicePresence.State.ONLINE, seen.state("12345678", now));
        assertEquals(DevicePresence.State.OFFLINE, seen.state("12345678", now + 1));
        assertEquals(DevicePresence.State.OFFLINE, seen.state("87654321", now));
        assertEquals(DevicePresence.State.UNKNOWN, seen.state("FREE", now));
        assertEquals(DevicePresence.State.UNKNOWN, seen.state("missing", now));
    }

    @Test public void periodicCheckIsMetadataOnlyAndHandlesPagingInWindowsDirectory() throws Exception {
        long now = 1800000000L;
        String next = CHILDREN + "$skiptoken=status";
        Script script = new Script().ok(ROOT)
                .ok(page(next, item("doc", LIST, 300), marker("ABCD", 16, now)))
                .ok(page(null, item("link", LINK, 80), marker("87654321", 16, now - 600)));
        DevicePresence reports = GraphDirectory.presence(TOKEN, false, script.client);
        assertEquals(3, script.sent.size());
        assertTrue(script.sent.get(0).url().toString().contains("root:/PureView"));
        assertEquals(DevicePresence.State.ONLINE, reports.state("ABCD", now));
        assertEquals(DevicePresence.State.OFFLINE, reports.state("87654321", now));
        Script bad = new Script().ok(ROOT).ok(page(DRIVE + "items/other/children?",
                marker("ABCD", 16, now)));
        assertThrows(IOException.class, () -> GraphDirectory.presence(TOKEN, true, bad.client));
        assertEquals(2, bad.sent.size());
    }

    @Test public void invalidMarkersNeverGrantPresenceOrBreakDiscovery() throws Exception {
        long now = 1800000000L;
        for (JSONObject bad : new JSONObject[] {
                marker("12345678", 15, now), marker("12345678", 16, now).put("size", 16.2),
                marker("12345678", 16, now).put("lastModifiedDateTime", "today"),
                marker("12345678", 16, now).put("remoteItem", new JSONObject()),
                marker("12345678", 16, now).put("deleted", new JSONObject()),
                marker("12345678", 16, now).put("name", "pvonline1-12345678.pvstatus.bak"),
                marker("12345678", 16, now).put("folder", new JSONObject())
        }) {
            Script script = listing(bad);
            DevicePresence seen = GraphDirectory.presence(TOKEN, true, script.client);
            assertEquals(DevicePresence.State.UNKNOWN, seen.state("12345678", now));
            assertEquals(2, script.sent.size());
        }
        Script duplicate = listing(marker("ABCD", 16, now), marker("ABCD", 17, now));
        assertEquals(DevicePresence.State.UNKNOWN, GraphDirectory.presence(TOKEN,true,duplicate.client)
                .state("ABCD", now));
    }
}
