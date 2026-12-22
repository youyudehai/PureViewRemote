package io.pureview.remote;

import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.os.Build;

import java.util.Locale;

/** Device capability queries run on the decoder worker, never on the UI or socket reader. */
final class DecoderSupport implements MobileQuality.Hardware {
    private MediaCodecInfo[] decoders;

    private static boolean hardware(MediaCodecInfo info) {
        if (Build.VERSION.SDK_INT >= 29) return info.isHardwareAccelerated();
        // Android 8/9 do not expose isHardwareAccelerated. Exclude known software codecs.
        String name = info.getName().toLowerCase(Locale.ROOT);
        return (name.startsWith("omx.") || name.startsWith("c2."))
                && !name.startsWith("omx.google.") && !name.startsWith("c2.android.")
                && !name.startsWith("c2.google.") && !name.contains(".sw.")
                && !name.contains(".ffmpeg.");
    }

    static String label(MediaCodecInfo info) {
        return (hardware(info) ? (Build.VERSION.SDK_INT >= 29 ? "硬解" : "预计硬解") : "软解")
                + " · " + info.getName();
    }

    @Override public boolean supports(String codec, int width, int height, int fps) {
        return find("hevc".equals(codec) ? "video/hevc" : "video/avc", width, height, fps) != null;
    }

    void prepare() {
        if (decoders != null) return;
        try { decoders = new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos(); }
        catch (RuntimeException unavailable) { /* find() retries when metadata arrives. */ }
    }

    String find(String mime, int width, int height, int fps) {
        prepare();
        if (decoders == null) return null;
        for (MediaCodecInfo info : decoders) {
            try {
                if (info.isEncoder() || !hardware(info)) continue;
                for (String type : info.getSupportedTypes()) {
                    if (!mime.equalsIgnoreCase(type)) continue;
                    MediaCodecInfo.VideoCapabilities video = info.getCapabilitiesForType(type).getVideoCapabilities();
                    if (video != null && (fps > 0 ? video.areSizeAndRateSupported(width, height, fps)
                            : video.isSizeSupported(width, height))) return info.getName();
                }
            } catch (RuntimeException unavailable) { /* Some vendor profiles omit video ranges. */ }
        }
        return null;
    }
}
