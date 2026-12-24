package io.pureview.remote;

import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.io.OutputStream;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.concurrent.TimeUnit;
import java.util.function.IntConsumer;

import okhttp3.Call;
import okhttp3.HttpUrl;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;

/** One user-initiated download. Only a verified APK is moved into FileProvider's private directory. */
final class ApkDownload {
    static final class Invalid extends IOException {
        Invalid() { super("更新包校验失败，请重新检查更新。"); }
    }

    private final Call.Factory client;
    private volatile Call call;
    private volatile boolean canceled;

    ApkDownload(Call.Factory client) { this.client = client; }

    void cancel() {
        canceled = true;
        Call running = call;
        if (running != null) running.cancel();
    }

    private Call request(Request request) {
        Call next = client.newCall(request);
        call = next;
        if (canceled) next.cancel();
        return next;
    }

    private void active() throws InterruptedIOException {
        if (canceled || Thread.currentThread().isInterrupted()) throw new InterruptedIOException();
    }

    private static boolean assetHost(HttpUrl url) {
        if (url == null || !url.isHttps() || url.port() != 443 || !url.username().isEmpty()
                || !url.password().isEmpty() || url.fragment() != null) return false;
        return switch (url.host()) {
            case "release-assets.githubusercontent.com", "objects.githubusercontent.com",
                    "github-releases.githubusercontent.com" -> true;
            default -> false;
        };
    }

    File fetch(File cache, AndroidRelease requested, String installed, IntConsumer progress) throws IOException {
        active();
        // A local cache entry is a display hint, never authorization to fetch code.
        AndroidRelease release = AndroidRelease.latest(this::request);
        if (!release.tag.equals(requested.tag) || !release.newerThan(installed)) throw new Invalid();
        File folder = new File(cache, "app-update");
        Files.createDirectories(folder.toPath());
        File target = new File(folder, release.tag + ".apk");
        if (target.isFile() && target.length() == release.size) {
            try (InputStream in = Files.newInputStream(target.toPath())) {
                if (copy(in, null, release, progress)) return target;
            }
        }
        // Temporary files are never reachable via a content URI.
        File stage = File.createTempFile("pv-update-", ".part", cache);
        try {
            transfer(stage, release, progress);
            active();
            Files.move(stage.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING,
                    StandardCopyOption.ATOMIC_MOVE);
            return target;
        } finally {
            Files.deleteIfExists(stage.toPath());
        }
    }

    // At most one completed version is kept if the installer was canceled.
    static void prune(File cache, String installed) {
        File[] files = new File(cache, "app-update").listFiles();
        if (files == null) return;
        for (File file : files) {
            String name = file.getName();
            if (!name.endsWith(".apk")) continue;
            AndroidRelease release = AndroidRelease.parse(name.substring(0, name.length() - 4));
            if (release != null && !release.newerThan(installed)) file.delete();
        }
    }

    private void transfer(File stage, AndroidRelease release, IntConsumer progress) throws IOException {
        HttpUrl url = HttpUrl.get(release.downloadUrl());
        for (int i = 0; i <= 3; i++) {
            active();
            Request req = new Request.Builder().url(url).header("User-Agent", "PureViewRemote-Android")
                    .header("Accept-Encoding", "identity").build();
            Call download = request(req);
            download.timeout().timeout(3, TimeUnit.MINUTES);
            try (Response response = download.execute()) {
                if (response.isRedirect()) {
                    String location = response.header("Location");
                    url = location == null ? null : url.resolve(location);
                    if (!assetHost(url)) throw new Invalid();
                    continue;
                }
                ResponseBody body = response.body();
                if (response.code() != 200 || body == null) throw new IOException();
                if (body.contentLength() >= 0 && body.contentLength() != release.size) throw new Invalid();
                try (OutputStream out = Files.newOutputStream(stage.toPath())) {
                    if (!copy(body.byteStream(), out, release, progress)) throw new Invalid();
                }
                return;
            }
        }
        throw new Invalid();
    }

    private boolean copy(InputStream in, OutputStream out, AndroidRelease release, IntConsumer progress)
            throws IOException {
        MessageDigest sha;
        try { sha = MessageDigest.getInstance("SHA-256"); }
        catch (NoSuchAlgorithmException impossible) { throw new AssertionError(impossible); }
        long read = 0;
        int percent = -1;
        byte[] buffer = new byte[64 * 1024];
        for (int n; (n = in.read(buffer)) != -1;) {
            active();
            read += n;
            if (read > release.size) return false;
            sha.update(buffer, 0, n);
            if (out != null) out.write(buffer, 0, n);
            int now = (int) (read * 100 / release.size);
            if (percent != now) {
                percent = now;
                progress.accept(now);
            }
        }
        active();
        if (read != release.size) return false;
        StringBuilder digest = new StringBuilder("sha256:");
        for (byte b : sha.digest()) digest.append(Integer.toHexString((b & 255) + 256), 1, 3);
        return release.digest.contentEquals(digest);
    }
}
