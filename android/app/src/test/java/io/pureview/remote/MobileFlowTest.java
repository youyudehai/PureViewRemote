package io.pureview.remote;

import org.junit.Test;
import static org.junit.Assert.*;

public final class MobileFlowTest {
    private final MobileFlow flow = new MobileFlow();

    private boolean bad(long t) { return flow.sample(t, 1000, 15, 25, 11, 380, 12, 60); }
    private boolean ok(long t) { return flow.sample(t, 1000, 60, 0, 60, 18, 6, 60); }

    @Test public void isolatedLossIdleAndSlowDecoderDoNotChangeRoute() {
        for (int i = 0; i < 20; i++) {
            assertFalse(flow.sample(i*1000, 1000, 1, 0, 1, 980, 6, 60));
            assertFalse(flow.sample(i*1000, 1000, 60, 0, 10, 310, 115, 60));
        }
        assertFalse(bad(20_000));
        assertFalse(ok(21_000));
        assertFalse(ok(22_000));
        assertFalse(flow.compareWss(22_000));
    }

    @Test public void severeLossRequiresAPlaybackImpactAndABetterAlternative() {
        assertFalse(bad(1000));
        assertTrue(bad(2000));
        assertTrue(flow.compareWss(2100));
        assertFalse(flow.compareWss(2200));
        assertFalse(flow.better(2200, 7, 99));
        assertTrue(flow.better(2200, 40, 23));
        assertFalse(flow.better(6200, 40, 23));
        for (int i = 7; i < 16; i++)
            assertFalse(flow.sample(i*1000, 1000, 55, 5, 55, 35, 6, 60));
    }

    @Test public void threeBadSecondsOfFourAndOnlyOneFailedProbe() {
        assertFalse(flow.sample(1000,1000,24,4,21,165,15,60));
        assertFalse(ok(2000));
        assertFalse(flow.sample(3000,1000,24,4,21,165,15,60));
        assertTrue(flow.sample(4000,1000,24,4,21,165,15,60));
        assertTrue(flow.compareWss(4000));
        assertFalse(flow.compareWss(5000));
        assertFalse(ok(5000));
        assertFalse(ok(6000));
        assertFalse(flow.better(6000, 60, 15));
    }

    @Test public void networkJitterWithRealStallsButNoLossIsVisible() {
        for (int i = 1; i <= 3; i++) {
            flow.arrival(i*1000L, i*1000L);
            flow.arrival(i*1000L+217, i*1000L+17);
            assertEquals(i == 3, flow.sample(i*1000L,1000,32,0,30,218,7,60));
        }
        flow.resetSamples();
        for (int i = 1; i <= 5; i++) {
            flow.arrival(i*1000L, i*1000L);
            assertFalse(flow.sample(i*1000L,1000,10,0,10,380,10,60));
        }
    }

    @Test public void smoothWssStaysSelectedAndDwellGrowsAfterAReversal() {
        flow.switched(0, false, true);
        for (int i = 1; i < 20; i++) assertFalse(bad(i*1000L));
        assertFalse(flow.enableUdpProbe(19_999));
        for (int i = 20; i < 40; i++) ok(i*1000L);
        assertFalse(flow.enableUdpProbe(40_000));
        assertFalse(bad(40_000));
        assertTrue(bad(41_000));
        assertTrue(flow.enableUdpProbe(41_001));
        flow.switched(42_000, true, true);
        assertEquals(40, flow.quietSeconds(42_000));
        flow.switched(84_000, false, true);
        assertEquals(80, flow.quietSeconds(84_000));
        flow.switched(180_000, true, true);
        assertEquals(20, flow.quietSeconds(180_000));
    }

    @Test public void firstHardOutageStillUsesFastRecovery() {
        flow.switched(500, false, false);
        assertTrue(flow.enableUdpProbe(4500));
        assertFalse(flow.prefersWss());
    }
}
