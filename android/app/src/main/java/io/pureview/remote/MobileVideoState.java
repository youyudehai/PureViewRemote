package io.pureview.remote;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.HashSet;
import java.util.Iterator;
import java.util.Set;

/** UI-thread state. A configuration acknowledgement is not proof that HDR conversion started. */
final class MobileVideoState {
    final JSONObject config = new JSONObject();
    final JSONObject runtime = new JSONObject();
    private final Set<Integer> seen = new HashSet<>();
    private long pendingUntil;
    private String pendingDisplay;
    private boolean triedAvc, triedSmaller;

    private static void merge(JSONObject target, JSONObject delta) {
        if (delta == null) return;
        Iterator<String> keys = delta.keys();
        while (keys.hasNext()) {
            String key = keys.next();
            try { target.put(key, delta.opt(key)); }
            catch (JSONException invalid) { /* Ignore malformed optional statistics. */ }
        }
    }

    void update(JSONObject settings, JSONObject details) {
        merge(config, settings);
        if (details != null && details.has("backend")) {
            pendingUntil = 0;
            // Never carry capabilities from a previous encoder into a new one.
            for (String key : new String[]{"hdr_fallback", "hdr_detected", "hot_bitrate", "native_nvenc"}) {
                runtime.remove(key);
            }
        }
        merge(runtime, details);
        if (details != null && details.has("backend") && !converting()) {
            triedAvc = triedSmaller = false;
            if (runtime.optBoolean("hdr_fallback")) pendingDisplay = null;
        }
    }

    int monitor() {
        JSONObject display = runtime.optJSONObject("monitor");
        return display == null ? config.optInt("monitor_index") : display.optInt("index");
    }

    boolean converting() { return runtime.optString("backend").startsWith("hdr_"); }

    String displayKey() {
        JSONObject display = runtime.optJSONObject("monitor");
        if (display == null || display.optInt("index", -1) < 0 || display.optString("device").isEmpty())
            return null;
        return SessionPreferences.digest(display.optInt("index") + "\n" + display.optString("device")
                + "\n" + display.optString("name"));
    }

    boolean canRestoreHdr() {
        JSONObject display = runtime.optJSONObject("monitor");
        return runtime.optBoolean("mobile_hdr_restore") && runtime.optInt("viewer_count") == 1
                && display != null && display.optInt("index", -1) >= 0
                && runtime.optBoolean("hdr_detected") && !runtime.optBoolean("hdr_fallback")
                && "off".equals(config.optString("hdr_mode")) && !converting();
    }

    boolean hint() {
        if (converting() || runtime.optBoolean("hdr_fallback") || !"off".equals(config.optString("hdr_mode", "off"))) {
            seen.add(monitor());
            return false;
        }
        return runtime.optBoolean("hdr_detected") && seen.add(monitor());
    }

    String hdr(long now) {
        if (now < pendingUntil) return "HDR 切换中";
        if (converting()) return "HDR→SDR";
        if (runtime.optBoolean("hdr_fallback")) return "HDR 转换失败";
        if (runtime.optBoolean("hdr_detected")) return "检测到 HDR";
        return runtime.isNull("hdr_detected") ? "HDR 未知" : "未检测到 HDR";
    }

    boolean toggleOff() {
        return converting() || (!runtime.optBoolean("hdr_fallback")
                && !"off".equals(config.optString("hdr_mode", "off")));
    }

    JSONObject toggleHdr(long now) throws JSONException {
        if (now < pendingUntil) return null;
        seen.add(monitor());
        pendingUntil = now + 4_000;
        JSONObject patch = MobileQuality.settings();
        if (toggleOff()) return patch.put("hdr_mode", "off");
        return mobileColor(patch).put("hdr_mode", "sdr");
    }

    // Preserve the selected tier, dimensions, frame rate and bitrate. Desktop
    // profiles can otherwise carry 4:4:4 through an HDR encoder restart.
    JSONObject mobileColor(JSONObject patch) throws JSONException {
        String codec = patch.optString("codec", config.optString("codec"));
        if (!"h264".equals(codec) && !"hevc".equals(codec)) patch.put("codec", "h264");
        return patch.put("chroma", "420");
    }

    void hdrSent(boolean enable) {
        triedAvc = triedSmaller = false;
        pendingDisplay = enable ? displayKey() : null;
    }

    // Called only for a rendered frame of the current stream. A settings
    // acknowledgement or a frame from the pre-conversion stream is insufficient.
    String confirmedDisplay() {
        if (pendingDisplay == null || !converting() || runtime.optBoolean("hdr_fallback")
                || !"sdr".equals(config.optString("hdr_mode"))) return null;
        String requested = pendingDisplay;
        pendingDisplay = null;
        return requested.equals(displayKey()) ? requested : null;
    }

    // Only after the local decoder retry failed. The host checks sole ownership
    // again under its settings lock. Never persist a recovery tier or change HDR.
    JSONObject recoverHdr(JSONObject stream) throws JSONException {
        if (stream == null || !converting() || runtime.optBoolean("hdr_fallback")
                || runtime.optInt("viewer_count") != 1 || pendingUntil != 0
                || !"sdr".equals(config.optString("hdr_mode")) || triedSmaller) return null;
        String codec = stream.optString("codec");
        JSONObject patch = MobileQuality.settings().put("mobile_preset", true)
                .put("codec", "h264").put("chroma", "420");
        if (codec.startsWith("hvc1") || codec.startsWith("hev1") || codec.startsWith("av01")
                || "444".equals(config.optString("chroma"))) {
            if (triedAvc) return null;
            triedAvc = true;
            return patch;
        }
        if (!codec.startsWith("avc1") && !codec.startsWith("avc3")) return null;
        int w = stream.optInt("width"), h = stream.optInt("height");
        if (w < 2 || h < 2 || w > 8192 || h > 8192) return null;
        int fps = config.optInt("fps", 30);
        double scale = Math.min(1, Math.min(1920.0 / Math.max(w, h), 1080.0 / Math.min(w, h)));
        if (scale == 1 && fps <= 30) return null;
        triedSmaller = true;
        return patch.put("width", Math.max(2, (int)(w * scale) & ~1))
                .put("height", Math.max(2, (int)(h * scale) & ~1))
                .put("fps", Math.min(30, fps));
    }
}
