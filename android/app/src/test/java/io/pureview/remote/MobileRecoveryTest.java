package io.pureview.remote;

import java.nio.ByteBuffer;
import org.junit.Test;
import static org.junit.Assert.*;

public class MobileRecoveryTest {
    private final MobileRecovery recovery = new MobileRecovery();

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
        recovery.wss(sample(true, 102, 70));
        recovery.wss(sample(false, 103, 71));
        assertFalse(recovery.promote(sample(false, 2, 71), 4, 2));
        assertFalse(recovery.promote(sample(true, 1, 69), 4, 2));
        assertFalse(recovery.promote(sample(true, 1, 70), 3, 2));
        assertTrue(recovery.promote(sample(true, 1, 70), 4, 2));
        assertFalse(recovery.deliver(sample(true, 1, 70)));
        assertFalse(recovery.deliver(sample(false, 2, 71)));
        byte[] next = sample(false, 3, 72);
        assertTrue(recovery.deliver(next));
        assertArrayEquals(sample(false, 104, 72), next);
        byte[] key = sample(true, 4, 73);
        assertTrue(recovery.deliver(key));
        assertArrayEquals(sample(true, 4, 73), key);
        assertFalse(recovery.request(120_000));
    }

    @Test public void udpAheadFirstKeyGoesStraightToDecoderAndLateAbortRearms() {
        recovery.arm(1, 1, 1);
        recovery.wss(sample(true, 100, 40));
        assertTrue(recovery.request(4001));
        assertTrue(recovery.accept(1, 1, 4010));
        byte[] key = sample(true, 1, 41);
        assertTrue(recovery.promote(key, 1, 5000));
        assertTrue(recovery.deliver(key));
        recovery.aborted(5400);
        assertFalse(recovery.request(13_399));
        assertTrue(recovery.request(13_400));
        assertTrue(recovery.accept(1, 1, 13_500));
        assertTrue(recovery.promote(sample(true, 1, 45), 1, 14_500));
        recovery.disable();
        recovery.arm(1, 1, 40_000);
        assertTrue(recovery.request(44_000));
    }
}
