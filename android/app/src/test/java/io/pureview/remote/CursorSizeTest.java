package io.pureview.remote;

import org.junit.Test;

import static io.pureview.remote.CursorSize.*;
import static org.junit.Assert.*;

public final class CursorSizeTest {
    @Test public void defaultIsCompactAndUnknownSettingsFallBackToMedium() {
        assertEquals(MEDIUM, DEFAULT);
        assertFalse(valid(-1));
        assertFalse(valid(3));
        assertTrue(valid(SMALL));
        assertTrue(valid(MEDIUM));
        assertTrue(valid(LARGE));
        for (int size : new int[]{DEFAULT, -1, 3}) {
            assertEquals(20, height(size, 3, 1920, 1080, 1920, 1080));
        }
        assertEquals(14, height(SMALL, 3, 1920, 1080, 1920, 1080));
        assertEquals(32, height(LARGE, 3, 1920, 1080, 1920, 1080));
    }

    @Test public void useFittedVideoPixelsAndConstrainBothDownsamplingAndUpsampling() {
        assertEquals(17, height(MEDIUM, 3, 3840, 2160, 1920, 1080));
        assertEquals(17, height(MEDIUM, 3, 1920, 1080, 1080, 608));
        assertEquals(20, height(MEDIUM, 3, 1920, 1080, 2400, 1080));
        assertEquals(20, height(MEDIUM, 3, 1080, 1920, 1080, 2400));
        assertEquals(24, height(MEDIUM, 3, 640, 360, 1920, 1080));
        assertEquals(21, height(MEDIUM, 3, 0, 0, 0, 0));
    }

    @Test public void everyPresetRemainsDistinctAndReadableEvenAtLowDensity() {
        for (float density : new float[]{.75f, 1, 1.5f, 2, 2.75f, 3, 4}) {
            for (int w : new int[]{240, 960, 1920, 3840}) {
                int small = height(SMALL, density, 1920, 1080, w, w * 9 / 16);
                int medium = height(MEDIUM, density, 1920, 1080, w, w * 9 / 16);
                int large = height(LARGE, density, 1920, 1080, w, w * 9 / 16);
                assertTrue(small >= 8 && small < medium && medium < large);
                assertTrue(medium <= Math.max(11, Math.round(8 * density)));
            }
        }
    }
}
