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

    @Test public void officeRequiresHardwareHevcAndRequestsNativeHqOnlyWhenItFits() throws Exception {
        assertTrue(ORIGINAL.adaptive());
        assertTrue(OFFICE.adaptive());
        assertTrue(SMART.adaptive());
        assertFalse(UHD.adaptive());
        MobileQuality.Hardware limited = (c, w, h, f) -> "h264".equals(c) || f <= 30;
        assertNull(MobileQuality.select(OFFICE, 3840, 2160, "h264", 50, limited));
        MobileQuality office = MobileQuality.select(OFFICE, 3840, 2160, "h264", 10, ANY);
        assertEquals("hevc", office.codec);
        assertEquals(3840, office.width);
        assertEquals(60, office.fps);
        assertEquals(30, office.rate);
        JSONObject initial = new JSONObject().put("preset", "ull").put("hdr_mode", "sdr");
        JSONObject patch = office.patch(false, initial);
        assertEquals("hq", patch.getString("preset"));
        assertEquals(0, patch.getInt("width"));
        assertEquals(0, patch.getInt("height"));
        assertFalse(patch.getBoolean("persist"));
        assertFalse(patch.has("hdr_mode"));
        assertFalse(patch.getBoolean("auto_bitrate"));
        JSONObject scaled = MobileQuality.select(OFFICE, 7680, 4320, "hevc", 50, ANY).patch(false, initial);
        assertEquals(3840, scaled.getInt("width"));
        assertEquals(2160, scaled.getInt("height"));
        assertEquals(12, MobileQuality.select(OFFICE, 1920, 1080, "hevc", 50, ANY).rate);
        assertEquals("ull", MobileQuality.restore(initial, false).getString("preset"));
        assertEquals("ull", MobileQuality.select(SMART, 1920, 1080, "hevc", 10, ANY)
                .patch(false, initial).getString("preset"));
    }

    @Test public void patchesAreTemporaryAndAutomaticAdjustmentsChangeOnlyRate() throws Exception {
        JSONObject hd = MobileQuality.select(UHD, 3840, 2160, "hevc", 20, ANY).patch(false, null);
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
            next = b.sample(i * 1000L, 1000, 54, 6, 54, 9, 12, 20, true, 0);
            if (i < 5) assertEquals(0, next);
        }
        assertEquals(14, next);
        for (int i = 6; i <= 13; i++) {
            next = b.sample(i * 1000L, 1000, 60, 0, 59, 9, 14, 14, true, 0);
            if (i < 13) assertEquals(0, next);
        }
        assertEquals(16, next);
        for (int i = 14; i <= 18; i++) {
            next = b.sample(i * 1000L, 1000, 54, 6, 54, 9, 12, 16, true, 0);
        }
        assertEquals(14, next);
        for (int i = 19; i < 42; i++) {
            assertEquals(0, b.sample(i * 1000L, 1000, 60, 0, 59, 9, 14, 14, true, 0));
        }
        assertEquals(16, b.sample(42000, 1000, 60, 0, 59, 9, 14, 14, true, 0));
    }

    @Test public void recoveredFramesAndSingleRttSpikesDoNotCutOrPromoteTheRate() {
        MobileBitrate b = new MobileBitrate();
        b.reset(0, 30);
        for (int i = 1; i <= 10; i++) {
            long rtt = i % 2 == 0 ? 100 : 8;
            assertEquals(0, b.sample(i * 1000L, 1000, 60, 0, 59, rtt, 8, 30, true, i * 8L));
        }
        assertEquals(0, b.sample(11000, 1000, 60, 0, 59, 0, 8, 30, true, 80));
        assertEquals(0, b.sample(12000, 1000, 54, 6, 54, 8, 8, 30, true, 80));
        assertEquals(21, b.sample(13000, 1000, 54, 6, 54, 8, 8, 30, true, 80));
        for (int i = 14; i < 26; i++) {
            assertEquals(0, b.sample(i * 1000L, 1000, 60, 0, 59, 8, 8, 21, true, i * 8L));
        }
    }

    @Test public void noAdjustmentUntilHostConfirmsRequestedRate() {
        MobileBitrate b = new MobileBitrate();
        b.reset(0, 30);
        for (int i = 1; i <= 10; i++) {
            assertEquals(0, b.sample(i * 1000L, 1000, 50, 10, 50, 8, 8, 15, true, 0));
        }
        assertEquals(0, b.sample(11000, 1000, 50, 10, 50, 8, 8, 30, true, 0));
        assertEquals(21, b.sample(12000, 1000, 50, 10, 50, 8, 8, 30, true, 0));
        for (int i = 13; i < 24; i++) {
            assertEquals(0, b.sample(i * 1000L, 1000, 50, 10, 50, 8, 8, 30, true, 0));
        }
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
            assertEquals(0, b.sample(i * 1000L, 1000, 1, 0, 0, 80, -1, 20, true, 0));
            assertEquals(0, b.sample(i * 1000L, 1000, 60, 10, 10, 300, 100, 20, false, 0));
            assertEquals(0, b.sample(i * 1000L, 5000, 60, 10, 10, 300, 100, 20, true, 0));
        }
    }

    @Test public void rememberedHdrDoesNotFollowAReusedMonitorIndex() throws Exception {
        MobileVideoState state = new MobileVideoState();
        assertNull(state.displayKey());
        JSONObject monitor = new JSONObject().put("index", 0).put("device", "screen-1");
        state.update(null, new JSONObject().put("monitor", monitor));
        String key = state.displayKey();
        assertNotNull(key);
        monitor.put("width", 1920);
        assertEquals(key, state.displayKey());
        monitor.put("device", "screen-2");
        assertNotEquals(key, state.displayKey());
    }

    @Test public void hdrPreferenceRequiresLiveSupportOnTheSameSoloDisplay() throws Exception {
        MobileVideoState state = new MobileVideoState();
        JSONObject runtime = new JSONObject().put("viewer_count", 1).put("hdr_detected", true)
                .put("monitor", new JSONObject().put("index", 2));
        state.update(new JSONObject().put("hdr_mode", "off"), runtime);
        assertFalse(state.canRestoreHdr());
        state.update(null, new JSONObject().put("mobile_hdr_restore", true));
        assertTrue(state.canRestoreHdr());
        assertEquals(2, state.monitor());
        for (JSONObject change : new JSONObject[]{new JSONObject().put("viewer_count", 2),
                new JSONObject().put("hdr_detected", false), new JSONObject().put("hdr_fallback", true),
                new JSONObject().put("monitor", new JSONObject())}) {
            state.update(null, runtime.put("hdr_fallback", false));
            state.update(null, change);
            assertFalse(state.canRestoreHdr());
        }
    }

    @Test public void repeatedSevereGapsAreNotMistakenForAnIdleDesktop() {
        MobileBitrate b = new MobileBitrate();
        b.reset(0, 20);
        assertEquals(0, b.sample(1000, 1000, 2, 3, 2, 45, 8, 20, true, 0));
        assertEquals(14, b.sample(2000, 1000, 2, 3, 2, 45, 8, 20, true, 0));
        for (int i = 3; i <= 15; ++i)
            assertEquals(0, b.sample(i * 1000L, 1000, 2, 0, 2, 45, 8, 14, true, 0));
    }

    @Test public void usesMeasuredRttInflationOrSlowDecodeRatherThanAbsoluteRtt() {
        for (boolean network : new boolean[]{false, true}) {
            MobileBitrate b = new MobileBitrate();
            b.reset(0, 20);
            for (int i = 1; i <= 6; i++)
                assertEquals(0, b.sample(i * 1000L, 1000, 60, 0, 60, 80, 7, 20, true, 0));
            for (int i = 7; i <= 8; i++) {
                int next = b.sample(i * 1000L, 1000, 60, 0, network ? 60 : 20,
                        network ? 155 : 80, network ? 7 : 60, 20, true, 0);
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
            int next = b.sample(i * 1000L, 1000, 60, 0, 60, i < 5 ? 8 : 90, 9, rate, true, 0);
            if (next > 0) rate = next;
            if (rate < 20) backedOff = true;
            assertTrue(rate >= 16);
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

    private static JSONObject hdrMonitor() throws Exception {
        return new JSONObject().put("device", "display-1").put("index", 0).put("name", "HDR");
    }

    @Test public void hdrUses420AndOnlyConfirmsAfterConversionOnTheRequestedScreen() throws Exception {
        MobileVideoState state = new MobileVideoState();
        state.update(new JSONObject().put("codec", "hevc").put("chroma", "444").put("hdr_mode", "off"),
                new JSONObject().put("backend", "ddagrab").put("monitor", hdrMonitor()));
        String display = state.displayKey();
        assertNotNull(display);
        JSONObject request = state.toggleHdr(100);
        assertEquals("420", request.getString("chroma"));
        assertFalse(request.has("codec"));
        assertFalse(request.has("width"));
        assertFalse(request.has("mobile_preset"));
        state.hdrSent(true);
        state.update(new JSONObject().put("hdr_mode", "sdr"), null);
        assertNull(state.confirmedDisplay());
        state.update(null, new JSONObject().put("backend", "hdr_gpu"));
        assertEquals(display, state.confirmedDisplay());
        assertNull(state.confirmedDisplay());
        assertFalse(state.toggleHdr(101).has("chroma"));
        state.hdrSent(false);
        assertNull(state.confirmedDisplay());

        state.hdrSent(true);
        state.update(null, new JSONObject().put("backend", "hdr_gpu")
                .put("monitor", hdrMonitor().put("index", 1)));
        assertNull(state.confirmedDisplay());
        state.hdrSent(true);
        state.update(null, new JSONObject().put("backend", "ddagrab").put("hdr_fallback", true));
        assertNull(state.confirmedDisplay());
        state.update(null, new JSONObject().put("backend", "hdr_gpu"));
        assertNull(state.confirmedDisplay());
    }

    @Test public void hdrRecoveryKeeps4kFirstAndNeverOverwritesPreferences() throws Exception {
        MobileVideoState state = new MobileVideoState();
        JSONObject stream = new JSONObject().put("codec", "hvc1").put("width", 3840).put("height", 2160);
        state.update(new JSONObject().put("hdr_mode", "sdr").put("codec", "hevc").put("fps", 60),
                new JSONObject().put("backend", "hdr_gpu").put("viewer_count", 2));
        assertNull(state.recoverHdr(stream));
        state.update(null, new JSONObject().put("viewer_count", 1));
        JSONObject avc = state.recoverHdr(stream);
        assertTrue(avc.getBoolean("mobile_preset"));
        assertFalse(avc.getBoolean("persist"));
        assertFalse(avc.has("width"));
        assertFalse(avc.has("fps"));
        assertFalse(avc.has("hdr_mode"));
        assertEquals("h264", avc.getString("codec"));
        assertEquals("420", avc.getString("chroma"));
        assertNull(state.recoverHdr(stream));
        state.update(avc, new JSONObject().put("backend", "hdr_gpu"));
        stream.put("codec", "avc1");
        JSONObject smaller = state.recoverHdr(stream);
        assertEquals(1920, smaller.getInt("width"));
        assertEquals(1080, smaller.getInt("height"));
        assertEquals(30, smaller.getInt("fps"));
        assertFalse(smaller.getBoolean("persist"));
        assertNull(state.recoverHdr(stream));
    }

    @Test public void noAutomaticTierChangeForNormalDesktopOrAlreadySmallAvc() throws Exception {
        MobileVideoState state = new MobileVideoState();
        JSONObject stream = new JSONObject().put("codec", "avc1").put("width", 720).put("height", 1280);
        state.update(new JSONObject().put("hdr_mode", "sdr").put("fps", 60),
                new JSONObject().put("backend", "ddagrab").put("viewer_count", 1));
        assertNull(state.recoverHdr(stream));
        state.update(new JSONObject().put("fps", 30), new JSONObject().put("backend", "hdr_gpu"));
        assertNull(state.recoverHdr(stream));
        state.update(new JSONObject().put("fps", 60), null);
        JSONObject retry = state.recoverHdr(stream);
        assertEquals(720, retry.getInt("width"));
        assertEquals(1280, retry.getInt("height"));
        assertEquals(30, retry.getInt("fps"));
    }
}
