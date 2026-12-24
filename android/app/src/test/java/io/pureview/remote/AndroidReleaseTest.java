package io.pureview.remote;

import java.io.IOException;
import java.util.ArrayDeque;
import java.util.List;
import java.util.concurrent.TimeUnit;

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

public final class AndroidReleaseTest {
    private static final String PREFIX = "https://github.com/youyudehai/PureViewRemote/releases/download/";

    private static JSONObject release(String tag, String name) throws Exception {
        JSONObject asset = new JSONObject().put("name", name).put("state", "uploaded").put("size", 500)
                .put("digest", "sha256:" + "b".repeat(64))
                .put("browser_download_url", PREFIX + tag + "/" + name);
        return new JSONObject().put("tag_name", tag).put("assets", new JSONArray().put(asset))
                .put("prerelease", false).put("draft", false);
    }

    private static JSONObject apk(String tag) throws Exception {
        return release(tag, "PureViewRemote.apk");
    }

    private static final class Feed {
        final ArrayDeque<String> pages = new ArrayDeque<>();
        int status = 200, sent;
        final OkHttpClient client = new OkHttpClient.Builder().addInterceptor(chain -> {
            Request request = chain.request();
            assertEquals("GET", request.method());
            assertEquals("https://api.github.com/repos/youyudehai/PureViewRemote/releases?per_page=20&page="
                    + (++sent), request.url().toString());
            assertNull(request.header("Cookie"));
            assertNull(request.header("Authorization"));
            assertEquals("PureViewRemote-Android", request.header("User-Agent"));
            if (pages.isEmpty()) throw new AssertionError("Unexpected page");
            Buffer body = new Buffer().writeUtf8(pages.removeFirst());
            return new Response.Builder().request(request).protocol(Protocol.HTTP_1_1)
                    .code(status).message("offline").body(ResponseBody.create(body, null, -1L)).build();
        }).build();

        Feed page(JSONArray results) {
            pages.add(results.toString());
            return this;
        }

        AndroidRelease get() throws IOException { return AndroidRelease.latest(client); }
    }

    @Test public void numericVersionOrderIsIndependentOfPlatformPrefixAndUploadOrder() throws Exception {
        JSONArray page = new JSONArray().put(release("v10.0.1", "PureViewRemote.exe"))
                .put(apk("v2.8.11").put("draft", true))
                .put(apk("android-v3.0").put("prerelease", true))
                .put(apk("v2.8.9")).put(apk("android-v2.8.10")).put(apk("v2.8.6"));
        AndroidRelease result = new Feed().page(page).get();
        assertEquals("2.8.10", result.version);
        assertEquals(PREFIX + "android-v2.8.10/PureViewRemote.apk", result.downloadUrl());
        assertTrue(result.newerThan("2.8.9"));
        assertFalse(result.newerThan("2.8.10"));
        assertFalse(result.newerThan("2.9.0"));
        assertFalse(result.newerThan("unknown"));
        assertFalse(AndroidRelease.parse("v2.9").newerThan("2.9.0"));
        assertTrue(AndroidRelease.parse("v2.10.0").newerThan("2.9"));
    }

    @Test public void sharedReleaseMayListTheExeFirst() throws Exception {
        JSONObject both = release("v2.9", "PureViewRemote.exe");
        both.getJSONArray("assets").put(apk("v2.9").getJSONArray("assets").get(0));
        AndroidRelease result = new Feed().page(new JSONArray().put(both)).get();
        assertEquals("2.9", result.version);
        assertEquals(PREFIX + "v2.9/PureViewRemote.apk", result.downloadUrl());
    }

    @Test public void rejectsNonStableOrNonAndroidTagsIncludingPathAndQueryInjection() {
        for (String tag : List.of("", "windows-v3.0.0", "v01.2.3", "v3.0rc1", "v3.0.0-beta",
                "android-v3.0.1/other", "v1.2.3..", "v1.2.3?next=elsewhere", "4.2.1",
                "v9.99999999999", "v4.0.1\n", "v3.0.0#fragment", "android-v+3.0.1", "v2.3.4.5"))
            assertNull(tag, AndroidRelease.parse(tag));
        assertNull(AndroidRelease.parse(null));
    }

    @Test public void requiresRealUploadedApkFromThisRepoWithMatchingTag() throws Exception {
        JSONObject empty = apk("v8.0"), pending = apk("v8.0"), missing = apk("v8.0");
        empty.getJSONArray("assets").getJSONObject(0).put("size", 0);
        pending.getJSONArray("assets").getJSONObject(0).put("state", "starter");
        missing.remove("draft");
        JSONArray page = new JSONArray().put(empty).put(pending).put(missing)
                .put(release("v8.0", "PureViewRemote-debug.apk"));
        for (String url : List.of("https://example.com/PureViewRemote.apk",
                PREFIX + "v7.0/PureViewRemote.apk", PREFIX + "v8.0/PureViewRemote.apk?x=1",
                PREFIX + "v8.0/PureViewRemote.apk#ignore", PREFIX + "v8.0/PureViewRemote.exe")) {
            JSONObject spoof = apk("v8.0");
            spoof.getJSONArray("assets").getJSONObject(0).put("browser_download_url", url);
            page.put(spoof);
        }
        assertThrows(IOException.class, new Feed().page(page)::get);
        assertEquals("2.8.7", new Feed().page(page.put(apk("v2.8.7"))).get().version);
    }

    @Test public void windowsOnlyPagesDoNotHideAndroidAndSearchIsBounded() throws Exception {
        JSONArray windows = new JSONArray();
        for (int i = 0; i < 20; i++) windows.put(release("v9." + i, "PureViewRemote.exe"));
        Feed found = new Feed().page(windows).page(new JSONArray().put(apk("v2.8.7")));
        assertEquals("2.8.7", found.get().version);
        assertEquals(2, found.sent);
        Feed empty = new Feed().page(windows).page(windows).page(windows);
        assertThrows(IOException.class, empty::get);
        assertEquals(3, empty.sent);
    }

    @Test public void unavailableOrOversizedPagesAreNotTreatedAsUpToDate() throws Exception {
        for (int code : new int[]{302, 403, 404, 429, 503}) {
            Feed unavailable = new Feed().page(new JSONArray().put(apk("v2.9")));
            unavailable.status = code;
            assertThrows(IOException.class, unavailable::get);
        }
        for (String value : List.of("{}", "[]", "unavailable", "[".repeat(1_048_577))) {
            Feed malformed = new Feed();
            malformed.pages.add(value);
            assertThrows(IOException.class, malformed::get);
        }
    }

    @Test public void dailyChecksRetryFailuresAndHandleClockRollback() {
        long hour = TimeUnit.HOURS.toMillis(1);
        assertEquals(0, AppUpdates.remaining(1, 0, false));
        assertEquals(0, AppUpdates.remaining(1, 1000, false));
        assertEquals(23 * hour, AppUpdates.remaining(1 + hour, 1, false));
        assertEquals(0, AppUpdates.remaining(1 + 24 * hour, 1, false));
        assertEquals(1, AppUpdates.remaining(hour, 1, true));
        assertEquals(0, AppUpdates.remaining(hour + 1, 1, true));
    }
}
