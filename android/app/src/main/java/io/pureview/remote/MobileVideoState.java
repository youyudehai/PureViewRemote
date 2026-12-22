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
        return MobileQuality.settings().put("hdr_mode", toggleOff() ? "off" : "sdr");
    }
}
