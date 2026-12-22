package io.pureview.remote;

import org.junit.Test;
import static org.junit.Assert.*;

public class MobileBitrateTest {
    private final MobileBitrate controller = new MobileBitrate();

    private int sample(int tick, int rate, int lost, long repaired, boolean allowed) {
        return controller.sample(tick * 1000L, 1000, 60 - lost, lost, 60 - lost, 20,
                10, rate, allowed, repaired);
    }

    @Test public void alternatingBurstsReduceAfterCooldownAndRecoverGradually() {
        controller.reset(0, 20);
        for (int i = 1; i < 5; i++)
            assertEquals(0, sample(i, 20, i % 2 == 1 ? 3 : 0, 0, true));
        assertEquals(16, sample(5, 20, 3, 0, true));
        for (int i = 6; i < 13; i++) assertEquals(0, sample(i, 16, 0, 0, true));
        assertEquals(18, sample(13, 16, 0, 0, true));
    }

    @Test public void isolatedDropsAndRepairedPacketsNeverCountAsRepeatedLoss() {
        controller.reset(0, 20);
        for (int i = 1; i < 20; i++)
            assertEquals(0, sample(i, 20, i % 4 == 0 ? 3 : i % 2 == 0 ? 1 : 0, i * 5L, true));
    }

    @Test public void ignoreLossFromPreviousProfileOrSharedStream() {
        controller.reset(0, 20);
        assertEquals(0, sample(5, 20, 4, 0, true));
        assertEquals(0, sample(6, 20, 0, 0, false));
        assertEquals(0, sample(7, 20, 4, 0, true));
        controller.reset(7000, 30);
        assertEquals(0, sample(12, 30, 0, 0, true));
        assertEquals(0, sample(13, 30, 4, 0, true));
    }
}
