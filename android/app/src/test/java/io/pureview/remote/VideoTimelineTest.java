package io.pureview.remote;

import org.junit.Test;
import static io.pureview.remote.VideoTimeline.Recovery.*;
import static org.junit.Assert.*;

public class VideoTimelineTest {
    private final VideoTimeline video = new VideoTimeline();

    @Test public void delayIncludesLocalQueueWithoutAssumingSynchronizedClocks() {
        long pts = 8_000_000_000L;
        video.submit(pts, 10, 15);
        assertTrue(video.render(pts, 22));
        assertEquals(12, video.delayMs());
        video.submit(1, 25, 26);
        assertTrue(video.render(1, 28));
        assertEquals(3, video.delayMs());
        video.submit(2, 30, 31);
        assertTrue(video.render(999, 37));
        assertEquals(-1, video.delayMs());
    }

    @Test public void renderFirstAndLatestWhileCatchingUpWithoutStarvingTheUser() {
        for (int i = 1; i <= 5; i++) video.submit(i, i, i + 1);
        assertTrue(video.render(1, 100));
        assertFalse(video.render(2, 103));
        assertTrue(video.render(3, 180));
        assertFalse(video.render(4, 182));
        assertTrue(video.render(5, 183));
        assertEquals(178, video.delayMs());
    }

    @Test public void repairedBurstSkipsIntermediatePicturesEvenWithShortLocalDecodeTime() {
        for (int i = 1; i <= 5; i++) video.submit(i, 1_000, 1_000 + i);
        assertTrue(video.render(1, 1_007));
        assertFalse(video.render(2, 1_009));
        assertFalse(video.render(3, 1_011));
        assertFalse(video.render(4, 1_014));
        assertTrue(video.render(5, 1_015));
        assertEquals(15, video.delayMs());
        // Subsequent live traffic has no artificial hold-off.
        video.submit(6, 1_016, 1_016);
        assertTrue(video.render(6, 1_018));
    }

    @Test public void freshPacedFramesSurviveOneSidedJitter() {
        for (int i = 0; i < 4; i++) video.submit(i, i * 8, i * 8);
        // Normal 120 Hz input with codec callbacks batched together.
        for (int i = 0; i < 4; i++) assertTrue(video.render(i, 30 + i));
        // Bunched input but output paced for a high-refresh panel.
        for (int i = 4; i < 8; i++) video.submit(i, 100, 100);
        for (int i = 4; i < 8; i++) assertTrue(video.render(i, 101 + (i - 4) * 7));
    }

    @Test public void steadyPipelineDelayDoesNotThrottleFrameRate() {
        for (int i = 0; i < 20; i++) {
            video.submit(i, i * 16, i * 16 + 2);
            if (i >= 5) {
                assertTrue(video.render(i - 5, i * 16 + 3));
                assertEquals(83, video.delayMs());
            }
        }
    }

    @Test public void responsiveAndIdleSourcesDoNotRestartDecoder() {
        video.submit(1, 1, 2);
        assertEquals(NONE, video.check(2_000, 2_000, 0)); // First-frame timeout is separate.
        assertTrue(video.render(1, 2_001));
        assertEquals(NONE, video.check(4_000, 4_000, 0));
        video.submit(2, 4_000, 4_010);
        video.submit(3, 4_015, 4_016);
        assertTrue(video.render(2, 4_020));
        assertEquals(NONE, video.check(4_100, 4_100, 0));
        assertEquals(NONE, video.check(7_000, 4_100, 0));
        assertEquals(NONE, video.check(8_000, 8_000, 7_500));
    }

    @Test public void genuineStallResetsOnceThenOffersManualCompatibility() {
        video.submit(1, 0, 0);
        assertTrue(video.render(1, 10));
        for (int i = 2; i <= 100; i++) video.submit(i, i * 10, i * 10);
        assertEquals(NONE, video.check(1_219, 1_210, 0));
        assertEquals(RESET, video.check(1_220, 1_210, 0));
        video.clear();
        assertEquals(-1, video.delayMs());
        video.submit(101, 1_400, 1_400);
        assertTrue(video.render(101, 1_410));
        video.submit(102, 1_420, 1_420);
        assertEquals(INCOMPATIBLE, video.check(3_000, 2_950, 0));
        assertEquals(RESET, video.check(12_000, 12_000, 0));
    }
}
