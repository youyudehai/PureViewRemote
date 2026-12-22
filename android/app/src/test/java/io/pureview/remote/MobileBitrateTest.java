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

    @Test public void startupIsOneShotAndNeedsPromptConfirmationOfTheAdaptiveProfile() {
        controller.reset(0, 30);
        assertEquals(0, controller.initialRate(100, 30, true)); // LAN or manual
        controller.reset(0, 8, true);
        assertEquals(0, controller.initialRate(100, 8, true));
        controller.reset(0, 30, true);
        assertEquals(0, controller.initialRate(100, 30, false)); // shared or unsupported
        assertEquals(0, controller.initialRate(300, 20, true)); // preset not confirmed
        assertEquals(0, controller.initialRate(4_000, 30, true));
        controller.reset(0, 30, true);
        assertEquals(12, controller.initialRate(0, 30, true));
        assertEquals(0, controller.initialRate(500, 12, true));
        for (int i = 1; i <= 10; i++) assertEquals(0, sample(i, 30, 20, 0, true));
    }

    @Test public void cleanStartupRecoversOriginalCeilingAndNeverExceedsIt() {
        controller.reset(0, 30, true);
        int rate = controller.initialRate(0, 30, true);
        int[] expected = {12, 16, 16, 21, 21, 28, 28, 30, 30, 30};
        for (int i = 1; i <= expected.length; i++) {
            if (i == 5) {
                controller.newTransport();
                assertEquals(0, controller.initialRate(5_000, rate, true));
            }
            int next = sample(i, rate, 0, 0, true);
            if (next != 0) rate = next;
            assertEquals(expected[i - 1], rate);
        }
    }

    @Test public void failedRampReturnsToStableRateAndWaitsToProbeAgain() {
        controller.reset(0, 30, true);
        assertEquals(12, controller.initialRate(0, 30, true));
        assertEquals(0, sample(1, 12, 0, 0, true));
        assertEquals(16, sample(2, 12, 0, 0, true));
        assertEquals(0, sample(3, 16, 3, 0, true));
        assertEquals(12, sample(4, 16, 3, 0, true));
        for (int i = 5; i < 28; i++) assertEquals(0, sample(i, 12, 0, 0, true));
        assertEquals(14, sample(28, 12, 0, 0, true));
    }

    @Test public void severeCongestionBeforeFirstFrameEscapesHighDesktopFloor() {
        controller.reset(0, 120, true);
        int rate = controller.initialRate(0, 120, true);
        for (int i = 1; i <= 10; i++) {
            int next = controller.sample(i * 1000L, 1000, 0, 10, 0, 200, -1, rate, true, 0);
            if (next != 0) rate = next;
            assertTrue(rate >= 5);
        }
        assertEquals(5, rate);
        for (int i = 11; i < 18; i++) assertEquals(0, sample(i, rate, 0, 0, true));
        assertEquals(6, sample(18, rate, 0, 0, true));
    }

    @Test public void sparseNeedsRealLossOrRttGrowthAndHandoverForgetsOldCounters() {
        controller.reset(0, 30);
        for (int i = 1; i <= 5; i++)
            assertEquals(0, controller.sample(i * 1000L, 1000, 2, 0, 2, 80, 9, 30, true, 0));
        assertEquals(0, controller.sample(6000, 1000, 2, 0, 2, 200, 9, 30, true, 0));
        controller.newTransport();
        assertEquals(0, controller.sample(7000, 1000, 2, 0, 2, 200, 9, 30, true, 0));
        assertEquals(0, controller.sample(8000, 1000, 2, 0, 2, 400, 9, 30, true, 0));
        assertEquals(24, controller.sample(9000, 1000, 2, 0, 2, 420, 9, 30, true, 0));
        assertEquals(0, controller.sample(10000, 1000, 2, 1, 2, 80, 9, 24, true, 0));
        assertEquals(16, controller.sample(11000, 1000, 2, 1, 2, 80, 9, 24, true, 0));
    }
}
