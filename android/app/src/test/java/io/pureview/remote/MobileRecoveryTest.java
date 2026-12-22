package io.pureview.remote;

import java.nio.ByteBuffer;
import org.junit.Test;
import static org.junit.Assert.*;

public class MobileRecoveryTest {
    private final MobileRecovery recovery = new MobileRecovery();
    private final VideoOverlap overlap = new VideoOverlap();

    private static byte[] sample(boolean key, int seq, int capture) {
        return ByteBuffer.allocate(24).put((byte)1).put((byte)(key ? 1 : 0))
                .putInt(seq).putInt(capture).putLong((long)capture * 1000)
                .putInt(1).put((byte)(key ? 0x65 : 0x41)).put((byte)1).array();
    }

    @Test public void negotiatedOnlyWithBackoffAndOneUseOffers() {
        assertFalse(recovery.request(10_000));
        recovery.arm(7, 1, 0);
        assertFalse(recovery.accept(7, 1, 1));
        assertFalse(recovery.request(3999));
        assertTrue(recovery.request(4000));
        assertFalse(recovery.accept(6, 1, 4001));
        assertFalse(recovery.accept(7, 0, 4001));
        assertTrue(recovery.accept(7, 1, 4001));
        assertFalse(recovery.accept(7, 1, 4002));
        long now = 4000;
        for (int seconds : new int[]{8,16,32,60,60}) {
            now += seconds * 1000;
            assertFalse(recovery.request(now - 1));
            assertTrue(recovery.request(now));
            assertFalse(recovery.accept(7, 1, now + 3000));
        }
        recovery.disable();
        assertFalse(recovery.request(now + 90_000));
        assertFalse(recovery.accept(7, 1, now + 1));
    }

    @Test public void wssAheadHasNoDuplicateKeyOrSequenceGap() {
        recovery.arm(4, 0, 1);
        overlap.deliver(sample(true, 102, 70));
        overlap.deliver(sample(false, 103, 71));
        assertFalse(overlap.join(sample(false, 2, 71)));
        assertFalse(overlap.join(sample(true, 1, 69)));
        assertFalse(recovery.promote(3, 2));
        assertTrue(recovery.promote(4, 2) && overlap.join(sample(true, 1, 70)));
        assertFalse(overlap.deliver(sample(true, 1, 70)));
        assertFalse(overlap.deliver(sample(false, 2, 71)));
        byte[] next = sample(false, 3, 72);
        assertTrue(overlap.deliver(next));
        assertArrayEquals(sample(false, 104, 72), next);
        byte[] key = sample(true, 4, 73);
        assertTrue(overlap.deliver(key));
        assertArrayEquals(sample(true, 4, 73), key);
        assertFalse(recovery.request(120_000));
    }

    @Test public void udpAheadFirstKeyGoesStraightToDecoderAndLateAbortRearms() {
        recovery.arm(1, 1, 1);
        overlap.deliver(sample(true, 100, 40));
        assertTrue(recovery.request(4001));
        assertTrue(recovery.accept(1, 1, 4010));
        byte[] key = sample(true, 1, 41);
        assertTrue(recovery.promote(1, 5000) && overlap.join(key));
        assertTrue(overlap.deliver(key));
        recovery.aborted(5400);
        assertFalse(recovery.request(13_399));
        assertTrue(recovery.request(13_400));
        assertTrue(recovery.accept(1, 1, 13_500));
        assertTrue(recovery.promote(1, 14_500) && overlap.join(sample(true, 1, 45)));
        recovery.disable();
        recovery.arm(1, 1, 40_000);
        assertTrue(recovery.request(44_000));
    }

    @Test public void trialNeedsContiguousFramesAndElapsedTime() {
        VideoOverlap.Trial trial = new VideoOverlap.Trial();
        for (int i = 0; i < 6; i++) trial.add(sample(i == 0, i + 1, i), i * 20);
        assertFalse(trial.ready());
        trial.add(sample(false, 7, 6), 120);
        assertTrue(trial.ready());
        assertEquals(50, trial.fps());
        assertEquals(20, trial.gap());
        trial.add(sample(false, 9, 8), 130);
        assertTrue(trial.failed);
        assertFalse(trial.ready());
    }

    @Test public void stallAndMissingKeyCannotWinEvenWithFastLaterFrames() {
        VideoOverlap.Trial trial = new VideoOverlap.Trial();
        trial.add(sample(false, 1, 0), 0);
        assertTrue(trial.failed);
        trial = new VideoOverlap.Trial();
        trial.add(sample(true, 1, 0), 0);
        trial.add(sample(false, 2, 1), 170);
        assertTrue(trial.failed);
    }

    @Test public void twoWayJoinCanUseSameGopWithDifferentWireSequences() {
        overlap.deliver(sample(true, 4, 10));
        overlap.deliver(sample(false, 5, 11));
        assertTrue(overlap.join(sample(true, 100, 10)));
        assertFalse(overlap.deliver(sample(false, 101, 11)));
        byte[] wss = sample(false, 102, 12);
        assertTrue(overlap.deliver(wss));
        assertEquals(6, ByteBuffer.wrap(wss).getInt(2));
        assertTrue(overlap.join(sample(true, 1, 10)));
        assertFalse(overlap.deliver(sample(false, 3, 12)));
        byte[] udp = sample(false, 4, 13);
        assertTrue(overlap.deliver(udp));
        assertEquals(7, ByteBuffer.wrap(udp).getInt(2));
    }
}
