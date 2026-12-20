package io.pureview.remote;

import org.json.JSONObject;
import org.junit.Test;
import java.nio.ByteBuffer;
import static org.junit.Assert.*;
import static io.pureview.remote.MobileQuality.Mode.*;

public class MobileQualityTest {
    private static final MobileQuality.Hardware ANY = (c, w, h, f) -> true;
    private static final MobileQuality.Hardware NONE = (c, w, h, f) -> false;

    @Test public void profilesRespectMonitorAspectAndNeverUpscale() {
        MobileQuality wide = MobileQuality.select(BALANCED, 3440, 1440, "hevc", 20, ANY);
        assertEquals(1920, wide.width);
        assertEquals(802, wide.height);
        assertEquals(60, wide.fps);
        MobileQuality tall = MobileQuality.select(ECONOMY, 2160, 3840, "hevc", 20, ANY);
        assertEquals(720, tall.width);
        assertEquals(1280, tall.height);
        assertEquals(30, tall.fps);
        assertEquals(4, tall.rate);
        MobileQuality small = MobileQuality.select(UHD, 1280, 720, "h264", 20, ANY);
        assertEquals(1280, small.width);
        assertEquals(720, small.height);
        assertNull(MobileQuality.select(UHD, 0, 0, "hevc", 20, ANY));
    }

    @Test public void smartPrioritizesResolutionAndRequiresDeviceSupport() {
        MobileQuality.Hardware phone = (c, w, h, f) -> "hevc".equals(c) && (w <= 2560 || f <= 30);
        MobileQuality smart = MobileQuality.select(SMART, 3840, 2160, "h264", 18, phone);
        assertEquals("hevc", smart.codec);
        assertEquals(3840, smart.width);
        assertEquals(30, smart.fps);
        assertEquals(18, smart.rate);
        assertNull(MobileQuality.select(UHD, 3840, 2160, "h264", 18, phone));
        assertEquals(60, MobileQuality.select(QHD, 3840, 2160, "h264", 18, phone).fps);
        assertNull(MobileQuality.select(SMART, 1920, 1080, "hevc", 18, NONE));
        assertEquals("h264", MobileQuality.select(COMPATIBLE, 1920, 1080, "hevc", 18, NONE).codec);
    }

    @Test public void patchesAreTemporaryAndAutomaticAdjustmentsChangeOnlyRate() throws Exception {
        JSONObject hd = MobileQuality.select(UHD, 3840, 2160, "hevc", 20, ANY).patch(false);
        assertFalse(hd.getBoolean("draw_mouse"));
        assertFalse(hd.getBoolean("persist"));
        assertFalse(hd.has("hdr_mode"));
        assertFalse(hd.has("mobile_auto"));
        JSONObject smart = MobileQuality.automaticRate(9);
        assertTrue(smart.getBoolean("mobile_auto"));
        assertEquals(9, smart.getInt("bitrate_mbps"));
        assertFalse(smart.getBoolean("persist"));
        assertEquals(4, smart.length());
        JSONObject original = new JSONObject().put("width", 2560).put("height", 1440)
                .put("hdr_mode", "sdr").put("monitor_index", 2).put("draw_mouse", false);
        JSONObject restored = MobileQuality.restore(original, true);
        assertEquals(2560, restored.getInt("width"));
        assertTrue(restored.getBoolean("draw_mouse"));
        assertFalse(restored.has("monitor_index"));
        assertFalse(restored.has("hdr_mode"));
    }

    @Test public void hdrPromptsOnlyOnceAndWaitsForActualEncoderConfirmation() throws Exception {
        MobileVideoState state = new MobileVideoState();
        JSONObject display = new JSONObject().put("index", 1);
        state.update(new JSONObject().put("hdr_mode", "off"), new JSONObject()
                .put("monitor", display).put("backend", "nvenc_d3d11").put("hdr_detected", true));
        assertTrue(state.hint());
        assertFalse(state.hint());
        JSONObject patch = state.toggleHdr(100);
        assertEquals("sdr", patch.getString("hdr_mode"));
        assertFalse(patch.getBoolean("persist"));
        assertNull(state.toggleHdr(300));
        state.update(new JSONObject().put("hdr_mode", "sdr"), new JSONObject().put("viewer_count", 2));
        assertFalse(state.converting());
        assertEquals("HDR 切换中", state.hdr(400));
        state.update(null, new JSONObject().put("backend", "hdr_gpu").put("hdr_detected", true));
        assertTrue(state.converting());
        assertEquals("off", state.toggleHdr(500).getString("hdr_mode"));
        state.update(new JSONObject().put("hdr_mode", "off"), new JSONObject()
                .put("backend", "ddagrab").put("hdr_fallback", true));
        assertFalse(state.converting());
        assertEquals("HDR 转换失败", state.hdr(510));
        assertFalse(state.hint());
        state.update(null, new JSONObject().put("backend", "ddagrab").put("hdr_detected", true)
                .put("monitor", new JSONObject().put("index", 2)));
        assertTrue(state.hint());
    }

    @Test public void burstLossLowersRateWithCooldownAndSlowRecovery() {
        MobileBitrate b = new MobileBitrate();
        b.reset(0, 20);
        int next = 0;
        for (int i = 1; i <= 5; i++) {
            next = b.sample(i * 1000L, 1000, 54, 6, 54, 9, 12, 20, true);
            if (i < 5) assertEquals(0, next);
        }
        assertEquals(14, next);
        for (int i = 6; i <= 17; i++) {
            next = b.sample(i * 1000L, 1000, 60, 0, 59, 9, 14, 14, true);
            if (i < 17) assertEquals(0, next);
        }
        assertEquals(16, next);
    }

    @Test public void avoidsAdaptingToIdleFramesBackgroundPausesAndSharedStreams() {
        assertFalse(MobileBitrate.eligible(false, true, 1));
        assertFalse(MobileBitrate.eligible(true, false, 1));
        assertFalse(MobileBitrate.eligible(true, true, 0));
        assertFalse(MobileBitrate.eligible(true, true, 2));
        assertTrue(MobileBitrate.eligible(true, true, 1));
        MobileBitrate b = new MobileBitrate();
        b.reset(0, 20);
        for (int i = 1; i < 20; i++) {
            assertEquals(0, b.sample(i * 1000L, 1000, 1, 0, 0, 80, -1, 20, true));
            assertEquals(0, b.sample(i * 1000L, 1000, 60, 10, 10, 300, 100, 20, false));
            assertEquals(0, b.sample(i * 1000L, 5000, 60, 10, 10, 300, 100, 20, true));
        }
    }

    @Test public void usesMeasuredRttInflationOrSlowDecodeRatherThanAbsoluteRtt() {
        for (boolean network : new boolean[]{false, true}) {
            MobileBitrate b = new MobileBitrate();
            b.reset(0, 20);
            for (int i = 1; i <= 6; i++)
                assertEquals(0, b.sample(i * 1000L, 1000, 60, 0, 60, 80, 7, 20, true));
            for (int i = 7; i <= 8; i++) {
                int next = b.sample(i * 1000L, 1000, 60, 0, network ? 60 : 20,
                        network ? 155 : 80, network ? 7 : 60, 20, true);
                assertEquals(i == 7 ? 0 : 16, next);
            }
        }
    }

    @Test public void higherStableRttAfterRouteChangeEventuallyRecoversQuality() {
        MobileBitrate b = new MobileBitrate();
        b.reset(0, 20);
        int rate = 20;
        boolean backedOff = false;
        for (int i = 1; i <= 120; i++) {
            int next = b.sample(i * 1000L, 1000, 60, 0, 60, i < 5 ? 8 : 90, 9, rate, true);
            if (next > 0) rate = next;
            if (rate < 20) backedOff = true;
        }
        assertTrue(backedOff);
        assertEquals(20, rate);
    }

    @Test public void nativeVideoUsesInBandNalsEvenIfMetadataAlsoIncludedAnMp4Record() {
        for (String codec : new String[]{"avc1", "hvc1"}) {
            VideoFormat format = VideoFormat.parse(codec, new byte[]{1, 2}, true);
            byte[] raw = {0,0,0,1,0x40,1,0,0,1,0x42,2,0,0,0,1,0x44,3};
            byte[] key = ByteBuffer.allocate(VideoFormat.HEADER + raw.length)
                    .put((byte)1).put((byte)1).putInt(5).putInt(12).putLong(900).put(raw).array();
            ByteBuffer converted = ByteBuffer.allocate(raw.length);
            assertEquals(900, format.writeSample(key, converted));
            assertArrayEquals(raw, converted.array());
        }
    }
}
