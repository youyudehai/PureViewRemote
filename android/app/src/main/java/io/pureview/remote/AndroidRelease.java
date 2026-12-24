package io.pureview.remote;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.util.concurrent.TimeUnit;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import okhttp3.Call;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;

/** Public release metadata only. No login headers, device IDs, executable content or redirects. */
final class AndroidRelease implements Comparable<AndroidRelease> {
    private static final String REPO = "youyudehai/PureViewRemote";
    private static final String API = "https://api.github.com/repos/" + REPO + "/releases?per_page=20&page=";
    private static final String APK = "PureViewRemote.apk";
    private static final String NUMBER = "(0|[1-9][0-9]{0,8})";
    private static final Pattern TAG = Pattern.compile("(?:android-)?v" + NUMBER + "\\." + NUMBER
            + "(?:\\." + NUMBER + ")?");
    private static final int MAX_BYTES = 1024 * 1024;

    private static final long MAX_APK = 256L * 1024 * 1024;
    private static final Pattern DIGEST = Pattern.compile("sha256:[a-f0-9]{64}");

    final String tag, version, digest;
    final long size;
    private final int major, minor, patch;

    private AndroidRelease(String tag, Matcher parsed, long size, String digest) {
        this.size = size;
        this.digest = digest;
        this.tag = tag;
        version = tag.substring(tag.indexOf('v') + 1);
        major = Integer.parseInt(parsed.group(1));
        minor = Integer.parseInt(parsed.group(2));
        patch = parsed.group(3) == null ? 0 : Integer.parseInt(parsed.group(3));
    }

    static AndroidRelease parse(String tag) {
        if (tag == null || tag.length() > 40) return null;
        Matcher match = TAG.matcher(tag);
        return match.matches() ? new AndroidRelease(tag, match, 0, "") : null;
    }

    String downloadUrl() {
        return "https://github.com/" + REPO + "/releases/download/" + tag + "/" + APK;
    }

    @Override public int compareTo(AndroidRelease other) {
        if (major != other.major) return Integer.compare(major, other.major);
        if (minor != other.minor) return Integer.compare(minor, other.minor);
        return Integer.compare(patch, other.patch);
    }

    boolean newerThan(String installedVersion) {
        AndroidRelease installed = parse("v" + installedVersion);
        return installed != null && compareTo(installed) > 0;
    }

    private static AndroidRelease candidate(JSONObject release) {
        if (release == null || !Boolean.FALSE.equals(release.opt("draft"))
                || !Boolean.FALSE.equals(release.opt("prerelease"))) return null;
        AndroidRelease version = parse(release.optString("tag_name"));
        JSONArray assets = release.optJSONArray("assets");
        if (version == null || assets == null) return null;
        for (int i = 0; i < assets.length(); i++) {
            JSONObject asset = assets.optJSONObject(i);
            if (asset != null && APK.equals(asset.opt("name")) && "uploaded".equals(asset.opt("state"))
                    && version.downloadUrl().equals(asset.opt("browser_download_url"))
                    && (asset.opt("size") instanceof Integer || asset.opt("size") instanceof Long)
                    && asset.optLong("size") > 0 && asset.optLong("size") <= MAX_APK
                    && asset.opt("digest") instanceof String digest && DIGEST.matcher(digest).matches()) {
                Matcher parsed = TAG.matcher(version.tag);
                if (parsed.matches()) return new AndroidRelease(version.tag, parsed, asset.optLong("size"), digest);
            }
        }
        return null;
    }

    static OkHttpClient client() {
        return new OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
                .retryOnConnectionFailure(false).connectTimeout(5, TimeUnit.SECONDS)
                .callTimeout(9, TimeUnit.SECONDS).build();
    }

    static AndroidRelease latest() throws IOException {
        return latest(client());
    }

    // A more recent EXE-only release can be listed first. Only request further
    // pages if an entire page lacks an installable Android release.
    static AndroidRelease latest(Call.Factory client) throws IOException {
        for (int page = 1; page <= 3; page++) {
            if (Thread.currentThread().isInterrupted()) throw new IOException();
            Request request = new Request.Builder().url(API + page)
                    .header("Accept", "application/vnd.github+json")
                    .header("User-Agent", "PureViewRemote-Android").build();
            JSONArray releases;
            try (Response response = client.newCall(request).execute()) {
                ResponseBody body = response.body();
                if (response.code() != 200 || body == null || body.contentLength() > MAX_BYTES
                        || body.source().request(MAX_BYTES + 1L)) throw new IOException();
                releases = new JSONArray(body.string());
            } catch (JSONException malformed) {
                throw new IOException();
            }
            AndroidRelease best = null;
            for (int i = 0; i < releases.length(); i++) {
                AndroidRelease match = candidate(releases.optJSONObject(i));
                if (match != null && (best == null || match.compareTo(best) > 0)) best = match;
            }
            if (best != null) return best;
            if (releases.length() < 20) break;
        }
        // An empty or unusable feed is not evidence the installation is current.
        throw new IOException();
    }
}
