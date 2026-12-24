package io.pureview.remote;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.List;

import okhttp3.OkHttpClient;
import okhttp3.Protocol;
import okhttp3.Response;
import okhttp3.ResponseBody;
import okio.Buffer;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import static org.junit.Assert.*;

public final class ApkDownloadTest {
    private static final String ASSET = "https://release-assets.githubusercontent.com/public/private-url?sig=value";
    private static final String META = "https://api.github.com/repos/youyudehai/PureViewRemote/releases?per_page=20&page=1";
    @Rule public final TemporaryFolder cache = new TemporaryFolder();

    private static final class Origin {
        final AndroidRelease version = AndroidRelease.parse("android-v2.10.0");
        final List<String> seen = new ArrayList<>();
        final byte[] bytes = new byte[180_000];
        final JSONObject asset;
        final JSONObject metadata;
        String location = ASSET;
        int status = 200;
        long length = -1;

        Origin() throws Exception {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest(bytes);
            StringBuilder digest = new StringBuilder("sha256:");
            for (byte b : hash) digest.append(String.format("%02x", b));
            asset = new JSONObject().put("name", "PureViewRemote.apk").put("size", bytes.length)
                    .put("browser_download_url", version.downloadUrl())
                    .put("state", "uploaded").put("digest", digest.toString());
            metadata = new JSONObject().put("tag_name", version.tag).put("draft", false)
                    .put("prerelease", false).put("assets", new JSONArray().put(asset));
        }

        ApkDownload downloader() {
            return new ApkDownload(new OkHttpClient.Builder().followRedirects(false).addInterceptor(chain -> {
                String url = chain.request().url().toString();
                seen.add(url);
                assertNull(chain.request().header("Cookie"));
                assertNull(chain.request().header("Authorization"));
                Response.Builder response = new Response.Builder().request(chain.request())
                        .protocol(Protocol.HTTP_1_1).message("offline").code(200);
                Buffer body = new Buffer();
                long expected = -1;
                if (url.equals(META)) {
                    body.writeUtf8(new JSONArray().put(metadata).toString());
                } else if (url.equals(version.downloadUrl()) && location != null) {
                    response.code(302).header("Location", location);
                } else if (url.equals(ASSET) || url.equals(version.downloadUrl())) {
                    response.code(status);
                    body.write(bytes);
                    expected = length;
                } else throw new AssertionError("Unexpected host");
                return response.body(ResponseBody.create(body, null, expected)).build();
            }).build());
        }
    }

    private void rejected(Origin origin) {
        assertThrows(IOException.class, () -> origin.downloader().fetch(cache.getRoot(),
                origin.version, "2.9.9", progress -> {}));
        for (File file : cache.getRoot().listFiles()) {
            assertTrue(file.isDirectory());
            assertEquals(0, file.list().length);
        }
    }

    @Test public void metadataAndBytesVerifiedEvenOnInstallerRetry() throws Exception {
        Origin origin = new Origin();
        List<Integer> steps = new ArrayList<>();
        File apk = origin.downloader().fetch(cache.getRoot(), origin.version, "2.9.9", steps::add);
        assertEquals(List.of(META, origin.version.downloadUrl(), ASSET), origin.seen);
        assertEquals("app-update", apk.getParentFile().getName());
        assertEquals(100, (int) steps.get(steps.size() - 1));
        assertArrayEquals(origin.bytes, Files.readAllBytes(apk.toPath()));
        origin.seen.clear();
        origin.downloader().fetch(cache.getRoot(), origin.version, "2.9.9", p -> {});
        assertEquals(List.of(META), origin.seen);
        byte[] damaged = origin.bytes.clone();
        damaged[50] ^= 1;
        Files.write(apk.toPath(), damaged);
        origin.seen.clear();
        origin.location = null;
        origin.downloader().fetch(cache.getRoot(), origin.version, "2.9.9", p -> {});
        assertEquals(List.of(META, origin.version.downloadUrl()), origin.seen);
        assertArrayEquals(origin.bytes, Files.readAllBytes(apk.toPath()));
        ApkDownload.prune(cache.getRoot(), origin.version.version);
        assertFalse(apk.exists());
    }

    @Test public void disallowsRedirectsToOtherReleasesHostsAndHttp() throws Exception {
        for (String redirect : List.of("http://release-assets.githubusercontent.com/app",
                "https://user@release-assets.githubusercontent.com/app",
                "https://release-assets.githubusercontent.com:8443/app", ASSET + "#fragment",
                "https://release-assets.githubusercontent.com.example.org/app",
                "https://github.com/owner/other-repo/release/app", "/relative/app")) {
            Origin origin = new Origin();
            origin.location = redirect;
            rejected(origin);
            assertEquals(2, origin.seen.size());
        }
    }

    @Test public void missingOrMalformedMetadataStopsBeforeFetchingBytes() throws Exception {
        for (String digest : List.of("", "sha1:" + "c".repeat(64), "sha256:" + "1".repeat(63))) {
            Origin origin = new Origin();
            origin.asset.put("digest", digest);
            rejected(origin);
            assertEquals(List.of(META), origin.seen);
        }
        for (Object size : List.of(0, -1, 1.5, "180000", 1024 * 1024 * 257)) {
            Origin origin = new Origin();
            origin.asset.put("size", size);
            rejected(origin);
            assertEquals(List.of(META), origin.seen);
        }
        Origin origin = new Origin();
        assertThrows(IOException.class, () -> origin.downloader().fetch(cache.getRoot(),
                AndroidRelease.parse("v2.10.0"), "2.9.9", p -> {}));
        assertThrows(IOException.class, () -> origin.downloader().fetch(cache.getRoot(),
                origin.version, "2.10.0", p -> {}));
        assertEquals(List.of(META, META), origin.seen);
    }

    @Test public void rejectsTruncationExcessBytesTamperingOrProtocolErrors() throws Exception {
        for (int offset : new int[]{-1, 1}) {
            Origin size = new Origin();
            size.asset.put("size", size.bytes.length + offset);
            rejected(size);
        }
        Origin length = new Origin();
        length.length = length.bytes.length - 1;
        rejected(length);
        Origin payload = new Origin();
        payload.bytes[0] ^= 1;
        rejected(payload);
        Origin http = new Origin();
        http.status = 206;
        rejected(http);
    }

    @Test public void cancelMidDownloadLeavesNoInstallableFile() throws Exception {
        Origin origin = new Origin();
        ApkDownload task = origin.downloader();
        assertThrows(IOException.class, () -> task.fetch(cache.getRoot(), origin.version, "2.9.9",
                progress -> task.cancel()));
        assertEquals(1, cache.getRoot().list().length);
        assertEquals(0, new File(cache.getRoot(), "app-update").list().length);
    }

    @Test public void packageSignerNameAndBothVersionFieldsMustAgree() {
        byte[] identity = {1,2,3};
        assertTrue(ApkInstaller.compatible("pv", 8, identity, "2.9", "pv", 9, identity.clone(), "2.9"));
        assertFalse(ApkInstaller.compatible("pv", 8, identity, "2.9", "pv", 8, identity, "2.9"));
        assertFalse(ApkInstaller.compatible("pv", 8, identity, "2.9", "pv", 7, identity, "2.9"));
        assertFalse(ApkInstaller.compatible("pv", 8, identity, "2.9", "other", 9, identity, "2.9"));
        assertFalse(ApkInstaller.compatible("pv", 8, identity, "2.9", "pv", 9, identity, "2.8"));
        assertFalse(ApkInstaller.compatible("pv", 8, identity, "2.9", "pv", 9, null, "2.9"));
        assertFalse(ApkInstaller.compatible("pv", 8, identity, "2.9", "pv", 9, new byte[]{1}, "2.9"));
    }
}
