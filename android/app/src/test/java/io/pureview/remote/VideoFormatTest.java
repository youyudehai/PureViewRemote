package io.pureview.remote;

import org.junit.Test;

import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.Base64;

import static org.junit.Assert.*;

public class VideoFormatTest {
    // Decoder records from the project's FFmpeg testsrc / fMP4 pipeline (320x240).
    private static final String AVC = "AULAFP/hABZnQsAU2gUH7ARAAAADAEAAAAejxQqoAQAEaM48gA==";
    private static final String HEVC = "AQFgAAAAkAAAAAAAP/AA/P34+AAADwOgAAEAGEABDAH//wFgAAADAJAAAAMAAAMAP7oCQKEAAQAo"
            + "QgEBAWAAAAMAkAAAAwAAAwA/oAoIDxZbpKTC8BaAgAAAAwCAAAAHhKIAAQAGRAHAc8CJ";
    private static final String HEVC_CSD = "AAAAAUABDAH//wFgAAADAJAAAAMAAAMAP7oCQAAAAAFCAQEBYAAAAwCQAAADAAADAD+gCggPFlukpMLw"
            + "FoCAAAADAIAAAAeEAAAAAUQBwHPAiQ==";

    private static byte[] b64(String s) {
        return Base64.getDecoder().decode(s);
    }

    private static byte[] packet(int seq, boolean key, int... payload) {
        ByteBuffer b = ByteBuffer.allocate(VideoFormat.HEADER + payload.length);
        b.put((byte) 1).put((byte) (key ? 1 : 0)).putInt(seq).putInt(0x12345678).putLong(5000000000L);
        for (int value : payload) b.put((byte) value);
        return b.array();
    }

    private static byte[] convert(VideoFormat fmt, int... payload) {
        ByteBuffer out = ByteBuffer.allocate(64);
        assertEquals(5000000000L, fmt.writeSample(packet(1, true, payload), out));
        return Arrays.copyOf(out.array(), out.position());
    }

    private static void bad(Runnable test) {
        try {
            test.run();
            fail("Expected invalid video to be rejected");
        } catch (IllegalArgumentException expected) {
            // No BufferUnderflowException, BufferOverflowException or allocation on attacker lengths.
        }
    }

    @Test public void avcUsesSeparateCsdAndCompleteAnnexBFrames() {
        VideoFormat fmt = VideoFormat.parse("avc1.42c014", b64(AVC));
        assertEquals("video/avc", fmt.mime);
        assertEquals(26, fmt.csd0.length);
        assertEquals(0x67, fmt.csd0[4]);
        assertArrayEquals(new byte[]{0,0,0,1,104,-50,60,-128}, fmt.csd1);
        assertArrayEquals(new byte[]{0,0,0,1,6,3,0,0,0,1,101,7,9},
                convert(fmt, 0,0,0,2,6,3,0,0,0,3,101,7,9));
    }

    @Test public void hevcUsesOneCsdAndSkipsOptionalSeiArray() {
        byte[] csd = b64(HEVC);
        byte[] withSei = ByteBuffer.allocate(csd.length + 7).put(csd)
                .put(new byte[]{39,0,1,0,2,78,1}).array();
        withSei[22]++;
        for (String name : new String[]{"hvc1.1.6.L63.90", "hev1.1.6.L63.90"}) {
            VideoFormat fmt = VideoFormat.parse(name, withSei);
            assertEquals("video/hevc", fmt.mime);
            assertArrayEquals(b64(HEVC_CSD), fmt.csd0);
            assertNull(fmt.csd1);
            assertArrayEquals(new byte[]{0,0,0,1,38,1}, convert(fmt, 0,0,0,2,38,1));
        }
    }

    @Test public void lengthSizeComesFromConfigurationNotFromLookingForStartCodes() {
        byte[] config = b64(AVC);
        config[4] = (byte) 0xfc;
        assertArrayEquals(new byte[]{0,0,0,1,101}, convert(VideoFormat.parse("avc3", config), 1,101));
        config[4] = (byte) 0xfd;
        assertArrayEquals(new byte[]{0,0,0,1,101}, convert(VideoFormat.parse("avc1", config), 0,1,101));
        config[4] = (byte) 0xfe;
        bad(() -> VideoFormat.parse("avc1", config));
        // A 256-byte NAL starts with 00 00 01 00 in a 4-byte length-prefixed stream.
        byte[] pkt = packet(1, true, new int[260]);
        pkt[20] = 1;
        pkt[22] = 101;
        ByteBuffer out = ByteBuffer.allocate(260);
        VideoFormat.parse("avc1", b64(AVC)).writeSample(pkt, out);
        assertEquals(1, out.getInt(0));
        assertEquals(101, out.get(4));
    }

    @Test public void inBandAnnexBAndAv1SamplesKeepTheirNativeFraming() {
        VideoFormat raw = VideoFormat.parse("avc1", new byte[0]);
        assertArrayEquals(new byte[]{0,0,1,101}, convert(raw,0,0,1,101));
        assertArrayEquals(new byte[]{0,0,0,1,101}, convert(raw,0,0,0,1,101));
        bad(() -> convert(raw,1,2,3,4));
        VideoFormat av1 = VideoFormat.parse("av01.0.12M.08", new byte[]{-127,0,0,0});
        assertEquals("video/av01", av1.mime);
        assertArrayEquals(new byte[]{18,0,10,1,5}, convert(av1,18,0,10,1,5));
    }

    @Test public void rejectsTruncatedAndMislabeledConfigurationRecords() {
        byte[] avc = b64(AVC);
        byte[] hevc = b64(HEVC);
        for (int i = 1; i < avc.length; i++) {
            byte[] truncated = Arrays.copyOf(avc, i);
            bad(() -> VideoFormat.parse("avc1", truncated));
        }
        for (int i = 1; i < hevc.length; i++) {
            byte[] truncated = Arrays.copyOf(hevc, i);
            bad(() -> VideoFormat.parse("hvc1", truncated));
        }
        avc[8] = 0x68;
        bad(() -> VideoFormat.parse("avc1", avc));
        hevc[22] = 2;
        bad(() -> VideoFormat.parse("hvc1", hevc));
        bad(() -> VideoFormat.parse("vp09", avc));
        bad(() -> VideoFormat.parse("av01", new byte[]{0,1,2,3}));
        bad(() -> VideoFormat.parse("av01", new byte[VideoFormat.MAX_DESCRIPTION + 1]));
    }

    @Test public void rejectsBadSampleBeforeQueuingItToDecoder() {
        VideoFormat fmt = VideoFormat.parse("avc1", b64(AVC));
        bad(() -> convert(fmt,0,0,0,3,5));
        bad(() -> convert(fmt,0,0,0,0));
        bad(() -> convert(fmt,255,255,255,255));
        bad(() -> convert(fmt,0,0,0,1,4,0));
        bad(() -> fmt.writeSample(packet(1,true,0,0,0,1,5), ByteBuffer.allocate(4)));
        assertFalse(VideoFormat.valid(packet(1,true)));
        byte[] invalid = packet(1,true,5);
        invalid[0] = 2;
        assertFalse(VideoFormat.valid(invalid));
        invalid[0] = 1;
        invalid[10] = -1;
        assertFalse(VideoFormat.valid(invalid));
    }

    @Test public void queueBoundsLatencyAndRecoversOnlyFromAKeyFrame() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        assertFalse(frames.offer(packet(0, false, 1), 0));
        // With the decoder running even a 120 Hz paced queue keeps its six-frame limit.
        assertTrue(frames.offer(packet(0, true, 65), 0));
        assertNotNull(frames.poll(0));
        for (int i = 1; i <= 6; i++) assertTrue(frames.offer(packet(i, false, 65), i * 8));
        assertFalse(frames.offer(packet(7, false, 65), 56));
        assertNull(frames.poll(56));
        assertTrue(frames.takeRecovery(56));
        assertFalse(frames.offer(packet(8, false, 65), 57));
        assertFalse(frames.takeRecovery(57));
        byte[] key = packet(9,true,101);
        assertTrue(frames.offer(key, 58));
        assertSame(key, frames.poll(58).packet);
        assertNull(frames.poll(58));
        assertFalse(frames.takeRecovery(58));
        assertFalse(frames.offer(packet(11,false,65), 59));
        assertTrue(frames.takeRecovery(59));
        assertFalse(frames.offer(packet(10,false,65), 60));
        assertTrue(frames.offer(packet(-1,true,101), 61));
        assertTrue(frames.offer(packet(0,false,65), 62));
    }

    @Test public void startingCodecKeepsFirstKeyAndDrainsWhileMoreDeltasArrive() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        for (int i = 0; i < 10; i++) assertTrue(frames.offer(packet(i, i == 0, 65), i * 17));
        assertEquals(0, frames.poll(165).receivedMs);
        assertTrue(frames.offer(packet(10, false, 65), 170));
        for (int i = 1; i <= 10; i++) assertEquals(i * 17, frames.poll(170 + i * 3).receivedMs);
        assertFalse(frames.takeRecovery(201));
        assertTrue(frames.offer(packet(11, false, 65), 202));
    }

    @Test public void startupGraceDoesNotPermanentlyRaiseSteadyStateQueueLimit() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        for (int i = 0; i < 9; i++) assertTrue(frames.offer(packet(i, i == 0, 65), i * 17));
        assertNotNull(frames.poll(140));
        for (int i = 9; i <= 11; i++) {
            assertTrue(frames.offer(packet(i, false, 65), i * 17));
            assertNotNull(frames.poll(i * 17));
        }
        assertFalse(frames.offer(packet(12, false, 65), 204));
        assertTrue(frames.takeRecovery(204));
    }

    @Test public void gapAfterKeyStillShowsContiguousPrefixAndRejectsOrphans() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        assertTrue(frames.offer(packet(1, true, 65), 1));
        assertTrue(frames.offer(packet(2, false, 65), 17));
        assertFalse(frames.offer(packet(4, false, 65), 50));
        assertFalse(frames.offer(packet(5, false, 65), 67));
        assertEquals(1, frames.poll(70).receivedMs);
        assertEquals(17, frames.poll(71).receivedMs);
        assertNull(frames.poll(72));
        assertTrue(frames.takeRecovery(72));
        assertFalse(frames.offer(packet(6, false, 65), 83));
        assertTrue(frames.offer(packet(7, true, 65), 100));
        assertFalse(frames.takeRecovery(110));
    }

    @Test public void repairedWindowDrainsInOrderWithoutRequestingAnotherIdr() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        // Delayed key plus nine now-decodable UDP references in one receive tick.
        for (int i = 1; i <= 10; i++) assertTrue(frames.offer(packet(i, i == 1, 65), 100));
        for (int i = 1; i <= 10; i++)
            assertEquals(i, ByteBuffer.wrap(frames.poll(100 + i * 2).packet).getInt(2));
        assertNull(frames.poll(121));
        assertFalse(frames.takeRecovery(121));
        assertTrue(frames.offer(packet(11, false, 65), 122));
    }

    @Test public void shortBurstsKeepHardFrameAndMemoryBounds() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        for (int i = 1; i <= 12; i++) assertTrue(frames.offer(packet(i, i == 1, 65), i));
        assertFalse(frames.offer(packet(13, false, 65), 13));
        assertNull(frames.poll(13));
        byte[] large = Arrays.copyOf(packet(14, true, 65), VideoFormat.MAX_PACKET);
        assertTrue(frames.offer(large, 14));
        assertFalse(frames.offer(packet(15, false, 65), 14));
        assertNull(frames.poll(14));
    }

    @Test public void cooldownCanOnlyTriggerOneRetryAndFreshKeyCancelsIt() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        assertTrue(frames.offer(packet(1, true, 65), 0));
        assertFalse(frames.offer(packet(3, false, 65), 10));
        assertTrue(frames.takeRecovery(10));
        for (int i = 4; i < 44; i++) {
            int now = 10 + (i - 3) * 20;
            assertFalse(frames.offer(packet(i, false, 65), now));
            assertEquals(now == 610, frames.takeRecovery(now));
        }
        assertFalse(frames.takeRecovery(2_000));
        assertTrue(frames.offer(packet(44, true, 65), 2_010));
        assertFalse(frames.offer(packet(46, false, 65), 2_020));
        assertTrue(frames.takeRecovery(2_020));
        assertTrue(frames.offer(packet(47, true, 65), 2_030));
        assertFalse(frames.takeRecovery(2_620));
    }

    @Test public void slowDecoderDropsExpiredChainAtInputAndOutput() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        assertTrue(frames.offer(packet(10,true,101), 100));
        assertTrue(frames.offer(packet(11,false,65), 150));
        assertEquals(100, frames.poll(279).receivedMs);
        assertNull(frames.poll(330));
        assertTrue(frames.takeRecovery(330));
        assertFalse(frames.offer(packet(12,false,65), 331));
        assertTrue(frames.offer(packet(13,true,101), 332));
        assertFalse(frames.offer(packet(14,false,65), 512));
        assertNull(frames.poll(512));
        assertTrue(frames.takeRecovery(512));
    }

    @Test public void newerKeySupersedesStaleOrCorruptFramesAndCancelsRecovery() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        assertTrue(frames.offer(packet(1,true,101), 0));
        byte[] key = packet(2,true,101);
        assertTrue(frames.offer(key, 500));
        assertSame(key, frames.poll(500).packet);
        assertFalse(frames.takeRecovery(500));
        assertFalse(frames.offer(new byte[0], 501));
        assertFalse(frames.offer(packet(3,false,65), 502));
        assertTrue(frames.offer(packet(10,true,101), 503));
        assertFalse(frames.takeRecovery(503));
        frames.discard();
        assertFalse(frames.offer(packet(11,false,65), 504));
        assertTrue(frames.takeRecovery(504));
    }

    @Test public void annexBRetryUsesOnlyTheCurrentStreamsHeaders() {
        byte[] raw = packet(1, true, 0,0,1,9,16, 0,0,0,1,103,66,1, 0,0,1,104,60, 0,0,1,101,7);
        VideoFormat avc = VideoFormat.parse("avc1", new byte[0]).withInBandConfig(raw);
        assertArrayEquals(new byte[]{0,0,0,1,103,66,1}, avc.csd0);
        assertArrayEquals(new byte[]{0,0,0,1,104,60}, avc.csd1);
        ByteBuffer out = ByteBuffer.allocate(raw.length - VideoFormat.HEADER);
        avc.writeSample(raw, out);
        assertArrayEquals(Arrays.copyOfRange(raw, VideoFormat.HEADER, raw.length), out.array());

        byte[] sets = b64(HEVC_CSD);
        byte[] hevcKey = ByteBuffer.allocate(VideoFormat.HEADER + sets.length + 6)
                .put(packet(1, true)).put(sets).put(new byte[]{0,0,1,38,1,8}).array();
        VideoFormat hevc = VideoFormat.parse("hvc1", new byte[0]).withInBandConfig(hevcKey);
        assertArrayEquals(sets, hevc.csd0);
        assertNull(hevc.csd1);
        assertSame(hevc, hevc.withInBandConfig(raw));
    }

    @Test public void missingOrOversizedInBandHeadersNeverBecomeDecoderConfig() {
        VideoFormat fmt = VideoFormat.parse("avc1", new byte[0]);
        assertSame(fmt, fmt.withInBandConfig(packet(1, false, 0,0,1,103,1, 0,0,1,104,2, 0,0,1,101)));
        assertSame(fmt, fmt.withInBandConfig(packet(1, true, 0,0,1,103,66,1, 0,0,1,101,7)));
        byte[] big = Arrays.copyOf(packet(1, true, 0,0,1,103,66), VideoFormat.MAX_DESCRIPTION + 100);
        ByteBuffer.wrap(big, big.length - 9, 9).put(new byte[]{0,0,1,104,2, 0,0,1,101});
        assertSame(fmt, fmt.withInBandConfig(big));
        VideoFormat mp4 = VideoFormat.parse("avc1", b64(AVC));
        assertSame(mp4, mp4.withInBandConfig(packet(1, true, 0,0,1,103,1, 0,0,1,104,2, 0,0,1,101)));
    }

    @Test public void restartingCodecReusesOnlyFreshUnconsumedKeys() {
        VideoFormat.Frames frames = new VideoFormat.Frames();
        byte[] fresh = packet(2, true, 101);
        assertTrue(frames.offer(fresh, 0));
        assertTrue(frames.offer(packet(3, false, 65), 10));
        frames.forRestart(50);
        assertFalse(frames.takeRecovery(50));
        assertSame(fresh, frames.poll(100).packet);
        frames.forRestart(110);
        assertNull(frames.poll(110));
        assertTrue(frames.takeRecovery(111));
        assertFalse(frames.takeRecovery(120));
        assertTrue(frames.offer(fresh, 130));
        frames.forRestart(311);
        assertNull(frames.poll(312));
        assertTrue(frames.takeRecovery(312));
    }
}
