package io.pureview.remote;

import org.json.JSONException;
import org.json.JSONObject;

/** Temporary encoder choices. Never write a physical display mode or change HDR here. */
final class MobileQuality {
    enum Mode {
        ORIGINAL("原画 · 恢复连接时的编码"),
        SMART("智能 · 优先原分辨率，动态调码"),
        ECONOMY("省流 · 720p / 30 FPS"),
        BALANCED("均衡 · 1080p / 60 FPS"),
        QHD("2K · 1440p / 60 FPS"),
        UHD("4K · 2160p / 60 FPS"),
        COMPATIBLE("兼容 · H.264 720p / 30 FPS"),
        RESYNC("重新同步画面");

        final String title;
        Mode(String title) { this.title = title; }
    }

    interface Hardware {
        boolean supports(String codec, int width, int height, int fps);
    }

    final String codec;
    final int width, height, fps, rate;

    private MobileQuality(String codec, int width, int height, int fps, int rate) {
        this.codec = codec;
        this.width = width;
        this.height = height;
        this.fps = fps;
        this.rate = rate;
    }

    // Pick the largest decodable, aspect-preserving output. A smaller source
    // is never enlarged. Only Smart may silently reduce the requested tier.
    static MobileQuality select(Mode mode, int sourceW, int sourceH, String preferred,
                                int originalRate, Hardware hardware) {
        if (sourceW < 2 || sourceH < 2 || sourceW > 32768 || sourceH > 32768) return null;
        int limit = switch (mode) {
            case SMART, UHD -> 2160;
            case QHD -> 1440;
            case BALANCED -> 1080;
            case ECONOMY, COMPATIBLE -> 720;
            default -> 0;
        };
        String first = "h264".equals(preferred) ? "h264" : "hevc";
        String second = "hevc".equals(first) ? "h264" : "hevc";
        for (int tier : new int[]{2160, 1440, 1080, 720}) {
            if (tier > limit) continue;
            double scale = Math.min(1, Math.min(tier * 16.0 / 9 / Math.max(sourceW, sourceH),
                    (double) tier / Math.min(sourceW, sourceH)));
            int width = Math.max(2, (int) (sourceW * scale) & ~1);
            int height = Math.max(2, (int) (sourceH * scale) & ~1);
            if (mode == Mode.COMPATIBLE) return new MobileQuality("h264", width, height, 30, 6);
            int fps = mode == Mode.ECONOMY ? 30 : 60;
            for (; fps >= 30; fps -= 30) {
                for (String codec : new String[]{first, second}) {
                    if (!hardware.supports(codec, width, height, fps)) continue;
                    int pixels = width * height;
                    int rate = pixels > 2560 * 1440 ? 36 : pixels > 1920 * 1080 ? 22
                            : pixels > 1280 * 720 ? 12 : 7;
                    if (mode == Mode.ECONOMY) rate = 4;
                    if (mode == Mode.SMART) rate = Math.min(rate, Math.max(2, originalRate));
                    return new MobileQuality(codec, width, height, fps, rate);
                }
                if (mode != Mode.SMART) break;
            }
            if (mode != Mode.SMART) break;
        }
        return null;
    }

    static JSONObject settings() throws JSONException {
        return new JSONObject().put("type", "set_video").put("persist", false);
    }

    static JSONObject automaticRate(int rate) throws JSONException {
        return settings().put("mobile_auto", true).put("bitrate_mbps", rate);
    }

    JSONObject patch(boolean drawMouse) throws JSONException {
        return settings().put("codec", codec).put("chroma", "420")
                .put("width", width).put("height", height).put("fps", fps)
                .put("bitrate_mbps", rate).put("draw_mouse", drawMouse)
                .put("gop_seconds", 1).put("auto_bitrate", false);
    }

    static JSONObject restore(JSONObject original, boolean trackpad) throws JSONException {
        JSONObject patch = settings();
        for (String key : new String[]{"codec", "chroma", "width", "height", "fps",
                "bitrate_mbps", "draw_mouse", "gop_seconds", "auto_bitrate"}) {
            if (original != null && original.has(key)) patch.put(key, original.get(key));
        }
        if (!patch.has("width") || !patch.has("height")) patch.put("width", 0).put("height", 0);
        if (trackpad) patch.put("draw_mouse", true);
        return patch;
    }
}
