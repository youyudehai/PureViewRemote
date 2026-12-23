package io.pureview.remote;

import static org.junit.Assert.*;

import java.nio.ByteBuffer;
import java.security.GeneralSecurityException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;

import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

import org.junit.Test;

public final class VideoDatagramsTest {
    private static final int CHUNK = 1180;
    private final byte[] key = new byte[32];
    private final VideoDatagrams receiver = new VideoDatagrams(key);

    // Also used by the local UDP link test.
    static byte[] keyPacket(byte[] key, int generation, int id) throws GeneralSecurityException {
        return packets(key, generation, 1, id, sample(id, 1, 12)).get(0);
    }

    static List<byte[]> hevcKeyPackets(byte[] key, int generation, int id) throws GeneralSecurityException {
        return packets(key, generation, 3, id, sample(id, 3, 2600));
    }

    static byte[] deltaPacket(byte[] key, int generation, int id) throws GeneralSecurityException {
        return packets(key, generation, 0, id, sample(id, 0, 12)).get(0);
    }

    private static byte[] sample(int id, int flags, int size) {
        ByteBuffer data = ByteBuffer.allocate(18 + size);
        data.put((byte) 1).put((byte) (flags & 1)).putInt(id).putInt(1000 + id)
                .putLong(Integer.toUnsignedLong(id) * 16667).putInt(1);
        data.put((byte) (flags == 1 ? 0x65 : flags == 0 ? 0x41 : 0x26));
        while (data.hasRemaining()) data.put((byte) data.position());
        return data.array();
    }

    private static List<byte[]> packets(byte[] key, int generation, int flags, int id, byte[] plain)
            throws GeneralSecurityException {
        byte[] aad = ByteBuffer.allocate(10).put((byte) flags).put((byte) generation)
                .putInt(id).putInt(1000 + id).array();
        byte[] iv = ByteBuffer.allocate(12).putLong(0).putInt(id).array();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(key, "AES"), new GCMParameterSpec(128, iv));
        cipher.updateAAD(aad);
        byte[] sealed = cipher.doFinal(plain);
        int total = (sealed.length + CHUNK - 1) / CHUNK;
        List<byte[]> out = new ArrayList<>();
        for (int i = 0; i < total; i++) {
            int size = Math.min(CHUNK, sealed.length - CHUNK * i);
            out.add(ByteBuffer.allocate(17 + size).putShort((short) 0x5056).put((byte) 0x91)
                    .put(aad, 0, 6).putShort((short) i).putShort((short) total)
                    .put(aad, 6, 4).put(sealed, i * CHUNK, size).array());
        }
        for (int group = 0; total > 1 && group < total; group += 8) {
            int start = Math.min(group, total - 2);
            int end = Math.min(group + 8, total);
            int xorSize = 0;
            byte[] parity = new byte[CHUNK];
            for (int i = start; i < end; i++) {
                byte[] data = out.get(i);
                xorSize ^= data.length - 17;
                for (int j = 17; j < data.length; j++) parity[j - 17] ^= data[j];
            }
            out.add(ByteBuffer.allocate(1200).putShort((short) 0x5056).put((byte) 0x93)
                    .put(aad, 0, 6).putShort((short) start).put((byte) (end - start))
                    .putShort((short) total).put(aad, 6, 4).putShort((short) xorSize).put(parity).array());
        }
        return out;
    }

    private void accept(byte[] packet, long now) {
        receiver.accept(packet, packet.length, now);
    }

    private void send(int id, int flags, long now) throws Exception {
        accept(packets(key, 1, flags, id, sample(id, flags, 12)).get(0), now);
    }

    private static byte[] hex(String text) {
        byte[] result = new byte[text.length() / 2];
        for (int i = 0; i < result.length; i++) result[i] = (byte) Integer.parseInt(text.substring(2*i, 2*i+2), 16);
        return result;
    }

    @Test public void pythonAesGcmAndPackVideoChunksVector() {
        // Produced offline with cryptography.AESGCM and udp_proto.pack_video_chunks.
        for (int i = 0; i < key.length; i++) key[i] = (byte) i;
        VideoDatagrams link = new VideoDatagrams(key);
        Arrays.fill(key, (byte) 0);
        byte[] packet = hex("50569101fd0000000100000001fedcba9814d7bffc44f5cec2b4b65139eca63ae5c3181c5464b3310cea9eb77b4800e8d971abd8dbeec2810691");
        link.configure(253, 0);
        link.accept(packet, packet.length, 12);
        assertArrayEquals(hex("010100000001fedcba98000000000012d68700000001658899"), link.poll(12));
        assertFalse(link.needsKeyframe());
        assertEquals(1, link.receivedFrames());
    }

    @Test public void overlappingFecCanUnlockBothGroupsInEitherDirection() throws Exception {
        receiver.configure(1, 0);
        int id = 0;
        for (int[] missing : new int[][] {{0, 7}, {7, 8}, {0, 8}}) {
            byte[] plain = sample(++id, 1, CHUNK * 8 + 2);
            List<byte[]> packets = packets(key, 1, 1, id, plain);
            assertEquals(11, packets.size());
            packets.remove(missing[1]);
            packets.remove(missing[0]);
            Collections.reverse(packets);
            byte[] buffer = new byte[1234];
            for (byte[] packet : packets) {
                System.arraycopy(packet, 0, buffer, 0, packet.length);
                receiver.accept(buffer, packet.length, id);
                receiver.accept(buffer, packet.length, id);
                Arrays.fill(buffer, (byte) 0);
            }
            assertArrayEquals(plain, receiver.poll(id));
            assertNull(receiver.poll(id));
        }
        assertEquals(3, receiver.receivedFrames());
        assertEquals(3, receiver.repairedFrames());
        assertEquals(0, receiver.lostFrames());
    }

    @Test public void largeKeyWithOneErasurePerGroup() throws Exception {
        receiver.configure(1, 0);
        byte[] plain = sample(1, 1, 1024 * 1024);
        List<byte[]> chunks = packets(key, 1, 1, 1, plain);
        Collections.reverse(chunks);
        for (byte[] packet : chunks) {
            if ((packet[2] & 255) == 0x91 && (packet[10] & 7) == 1) continue;
            accept(packet, 1);
        }
        assertArrayEquals(plain, receiver.poll(2));
        assertEquals(1, receiver.repairedFrames());
        assertEquals(0, receiver.lostFrames());
    }

    @Test public void forgedCiphertextMetadataOrParityNeverAdvanceTheWindow() throws Exception {
        receiver.configure(1, 0);
        byte[] candidate = keyPacket(key, 1, 100);
        for (int offset : new int[] {3, 4, 5, 13, 17, candidate.length - 1}) {
            byte[] changed = candidate.clone();
            changed[offset] ^= 1;
            accept(changed, 1);
            assertNull(receiver.poll(1));
        }
        List<byte[]> packets = packets(key, 1, 1, 101, sample(101, 1, 1300));
        packets.get(2)[85] ^= 1;
        accept(packets.get(0), 2);
        accept(packets.get(2), 2);
        assertNull(receiver.poll(2));
        assertEquals(0, receiver.lostFrames());
        assertTrue(receiver.needsKeyframe());
        send(1, 1, 3);
        assertNotNull(receiver.poll(3));
        assertEquals(1, receiver.receivedFrames());
    }

    @Test public void rejectAuthenticatedButInconsistentInnerHeaders() throws Exception {
        receiver.configure(1, 0);
        int id = 1;
        for (int offset : new int[]{0, 1, 2, 6, 10, 18}) {
            byte[] plain = sample(id, 1, 12);
            plain[offset] ^= (byte) 128;
            accept(packets(key, 1, 1, id, plain).get(0), 1);
            assertNull(receiver.poll(1));
            id++;
        }
        assertEquals(0, receiver.receivedFrames());
    }

    @Test public void orderedRecoveryAndNewerKeySupersedeStaleReferences() throws Exception {
        receiver.configure(1, 0);
        send(2, 0, 1);
        assertNull(receiver.poll(1));
        send(1, 1, 2);
        receiver.configure(1, 0);
        assertArrayEquals(sample(1, 1, 12), receiver.poll(2));
        assertArrayEquals(sample(2, 0, 12), receiver.poll(2));
        send(4, 0, 3);
        assertNull(receiver.poll(4));
        assertFalse(receiver.needsKeyframe());
        send(3, 0, 6);
        assertArrayEquals(sample(3, 0, 12), receiver.poll(6));
        assertArrayEquals(sample(4, 0, 12), receiver.poll(6));
        send(5, 0, 7);
        send(6, 1, 7);
        assertArrayEquals(sample(6, 1, 12), receiver.poll(7));
        assertNull(receiver.poll(7));
        assertEquals(1, receiver.lostFrames());
    }

    @Test public void timedOutGapDropsOrphansUntilFreshIdr() throws Exception {
        receiver.configure(1, 0);
        send(1, 1, 1);
        assertNotNull(receiver.poll(1));
        send(3, 0, 3);
        assertNull(receiver.poll(73));
        assertTrue(receiver.needsKeyframe());
        assertEquals(2, receiver.lostFrames());
        send(2, 0, 74);
        send(4, 0, 74);
        assertNull(receiver.poll(74));
        send(5, 1, 75);
        assertNotNull(receiver.poll(75));
        assertFalse(receiver.needsKeyframe());
        assertEquals(3, receiver.lostFrames());
        assertEquals(2, receiver.receivedFrames());
    }

    @Test public void burstLossRequestsOnlyHolesAndRecoversBeforeFollowingDeltasExpire() throws Exception {
        receiver.configure(1, 0);
        byte[] first = sample(1, 1, CHUNK * 10);
        List<byte[]> chunks = packets(key, 1, 1, 1, first);
        for (int i = 0; i < chunks.size(); ++i) {
            if (i != 1 && i != 2 && i != 3) accept(chunks.get(i), 5);
        }
        send(2, 0, 12);
        assertNull(receiver.poll(12));
        assertNull(receiver.repair(12));
        VideoDatagrams.Repair request = receiver.repair(18);
        assertEquals(1, request.id);
        assertArrayEquals(new int[]{1, 2, 3}, request.parts);
        assertNull(receiver.repair(60));
        assertNull(receiver.poll(91));
        assertEquals(0, receiver.lostFrames());
        // Two retransmitted data packets plus the original parity recover all three.
        accept(chunks.get(1), 95);
        accept(chunks.get(2), 95);
        assertArrayEquals(first, receiver.poll(95));
        assertNotNull(receiver.poll(95));
        assertEquals(2, receiver.deliveredId());
        assertNull(receiver.repair(100));
        assertFalse(receiver.needsKeyframe());
    }

    @Test public void wholeFrameNackRequiresAuthenticatedSuccessorAndIsBounded() throws Exception {
        receiver.configure(1, 0);
        send(1, 1, 0);
        assertNotNull(receiver.poll(0));
        byte[] forged = deltaPacket(key, 1, 3);
        forged[23] ^= 1;
        accept(forged, 10);
        assertNull(receiver.repair(22));
        send(3, 0, 25);
        assertNull(receiver.poll(25));
        VideoDatagrams.Repair request = receiver.repair(34);
        assertEquals(2, request.id);
        assertEquals(0, request.parts.length);
        assertNull(receiver.repair(56));
        send(2, 0, 62);
        assertNotNull(receiver.poll(62));
        assertNotNull(receiver.poll(62));
        assertEquals(0, receiver.lostFrames());
        send(5, 0, 88);
        assertNull(receiver.poll(159));
        assertNull(receiver.repair(159));
        assertEquals(0, receiver.deliveredId());
    }

    @Test public void slowLargeInProgressIdrSurvivesOriginalThreeHundredMsTimeout() throws Exception {
        receiver.configure(1, 0);
        byte[] first = sample(1, 1, CHUNK * 4);
        List<byte[]> chunks = packets(key, 1, 1, 1, first);
        for (int i = 0; i < 4; ++i) {
            accept(chunks.get(i), i * 100);
            assertNull(receiver.poll(i * 100));
            assertTrue(receiver.keyArriving(i * 100));
        }
        accept(chunks.get(4), 430);
        assertArrayEquals(first, receiver.poll(430));
        assertFalse(receiver.keyArriving(431));
    }

    @Test public void requestedDeltaMayArriveAfterSeventyMsButGraceIsBounded() throws Exception {
        receiver.configure(1, 0);
        send(1, 1, 1);
        assertNotNull(receiver.poll(1));
        send(3, 0, 2);
        assertNull(receiver.poll(2));
        assertEquals(2, receiver.repair(15).id);
        assertNull(receiver.poll(86));
        assertFalse(receiver.needsKeyframe());
        send(2, 0, 103);
        assertNotNull(receiver.poll(103));
        assertNotNull(receiver.poll(103));
        send(5, 0, 120);
        assertNull(receiver.poll(120));
        assertEquals(4, receiver.repair(135).id);
        assertNull(receiver.poll(175));
        assertNull(receiver.poll(261));
        assertTrue(receiver.needsKeyframe());
        assertEquals(2, receiver.lostFrames());
    }

    @Test public void adjacentPartialLossUsesSecondSlotInsteadOfRepeatingInFlightRequest() throws Exception {
        receiver.configure(1, 0);
        send(1, 1, 0);
        assertNotNull(receiver.poll(0));
        List<byte[]> two = packets(key, 1, 0, 2, sample(2, 0, 1500));
        List<byte[]> three = packets(key, 1, 0, 3, sample(3, 0, 1500));
        accept(two.get(1), 1);
        assertEquals(2, receiver.repair(10).id);
        accept(three.get(1), 18);
        for (int i = 4; i <= 5; i++) {
            send(i, 0, 1 + (i - 2) * 17);
            assertNull(receiver.poll(1 + (i - 2) * 17));
        }
        assertNull(receiver.repair(59));
        VideoDatagrams.Repair next = receiver.repair(60);
        assertEquals(3, next.id);
        assertArrayEquals(new int[]{0}, next.parts);
        send(6, 0, 69);
        accept(two.get(0), 80);
        assertArrayEquals(sample(2, 0, 1500), receiver.poll(80));
        for (int i = 7; i <= 9; i++) {
            send(i, 0, 1 + (i - 2) * 17);
            assertNull(receiver.poll(1 + (i - 2) * 17));
        }
        assertFalse(receiver.needsKeyframe());
        accept(three.get(0), 130);
        assertArrayEquals(sample(3, 0, 1500), receiver.poll(130));
        for (int i = 4; i <= 9; i++) assertArrayEquals(sample(i, 0, 12), receiver.poll(130));
        assertNull(receiver.poll(130));
        assertEquals(0, receiver.lostFrames());
    }

    @Test public void largerIdrRepairCoversNewHolesBeforeRepeatingFirstRound() throws Exception {
        receiver.configure(1, 0);
        byte[] keyFrame = sample(1, 1, CHUNK * 24);
        List<byte[]> chunks = packets(key, 1, 1, 1, keyFrame);
        accept(chunks.get(24), 1);
        VideoDatagrams.Repair first = receiver.repair(10);
        VideoDatagrams.Repair second = receiver.repair(60);
        assertEquals(12, first.parts.length);
        assertEquals(12, second.parts.length);
        assertNull(receiver.repair(110));
        for (int part : first.parts) accept(chunks.get(part), 120);
        for (int part : second.parts) accept(chunks.get(part), 170);
        assertArrayEquals(keyFrame, receiver.poll(170));
    }

    @Test public void twoWholeDeltaLossesShareSlotsButNotAttempts() throws Exception {
        receiver.configure(1, 0);
        send(1, 1, 0);
        assertNotNull(receiver.poll(0));
        send(4, 0, 1);
        assertNull(receiver.poll(1));
        VideoDatagrams.Repair first = receiver.repair(10);
        assertEquals(2, first.id);
        assertEquals(0, first.parts.length);
        assertNull(receiver.poll(25));
        VideoDatagrams.Repair second = receiver.repair(60);
        assertEquals(3, second.id);
        assertEquals(0, second.parts.length);
        send(2, 0, 80);
        assertNotNull(receiver.poll(80));
        assertNull(receiver.poll(80));
        assertEquals(3, receiver.repair(110).id);
        assertNull(receiver.repair(160));
        assertNull(receiver.poll(160));
        assertTrue(receiver.needsKeyframe());
    }

    @Test public void delayedFirstKeyAfterGenerationGapAndIdleRecovery() throws Exception {
        receiver.configure(1, 0);
        send(42, 0, 1);
        assertNull(receiver.poll(1));
        send(41, 1, 2);
        assertArrayEquals(sample(41, 1, 12), receiver.poll(2));
        assertArrayEquals(sample(42, 0, 12), receiver.poll(2));
        assertNull(receiver.poll(302));
        assertTrue(receiver.needsKeyframe());
        send(43, 0, 303);
        assertNotNull(receiver.poll(303));
        assertFalse(receiver.needsKeyframe());
    }

    @Test public void generationChangeBeforeDeliveryStillRejectsReplay() throws Exception {
        receiver.configure(1, 0);
        byte[] packet = keyPacket(key, 1, 1);
        accept(packet, 1);
        for (int i = 2; i <= 257; i++) receiver.configure(i & 255, 0);
        accept(packet, 2);
        assertNull(receiver.poll(2));
        send(2, 1, 3);
        assertNotNull(receiver.poll(3));
        assertEquals(1, receiver.lostFrames());
    }

    @Test public void generationSwitchDropsOldPartialAndPreservesGlobalReplayWatermark() throws Exception {
        receiver.configure(255, 0);
        byte[] old = keyPacket(key, 255, 1);
        accept(old, 0);
        assertNotNull(receiver.poll(0));
        accept(old, 1);
        assertNull(receiver.poll(1));
        List<byte[]> partial = packets(key, 255, 1, 2, sample(2, 1, 1500));
        accept(partial.get(0), 1);
        receiver.configure(0, 1);
        accept(partial.get(1), 2);
        accept(old, 2);
        assertNull(receiver.poll(2));
        byte[] hevc = sample(3, 3, 90);
        accept(packets(key, 0, 3, 3, hevc).get(0), 3);
        assertArrayEquals(hevc, receiver.poll(3));
        receiver.configure(255, 0);
        accept(old, 4);
        assertNull(receiver.poll(4));
    }

    @Test public void unsignedFrameIdsNeverWrapAndCloseIsTerminal() throws Exception {
        receiver.configure(1, 0);
        send(-2, 1, 0);
        assertNotNull(receiver.poll(0));
        send(-1, 0, 0);
        assertNotNull(receiver.poll(0));
        send(0, 1, 1);
        send(1, 1, 1);
        assertNull(receiver.poll(1));
        assertEquals(0xfffffffdL, receiver.lostFrames());
        receiver.close();
        receiver.configure(2, 0);
        assertFalse(receiver.needsKeyframe());
        assertThrows(IllegalArgumentException.class, () -> new VideoDatagrams(new byte[16]));
    }

    @Test public void boundedIncompleteFramesEvictOnDeadlineAndMalformedLengthsDoNotThrow() throws Exception {
        receiver.configure(1, 0);
        List<byte[]> packets = packets(key, 1, 1, 1, sample(1, 1, 1500));
        for (byte[] packet : packets) {
            receiver.accept(packet, packet.length + 1, 0);
            receiver.accept(packet, -1, 0);
            for (int i = 0; i < packet.length; i++) receiver.accept(packet, i, 0);
        }
        receiver.accept(null, 0, 0);
        byte[] chunk = packets.get(0);
        ByteBuffer.wrap(chunk).putShort(11, (short) 65535);
        accept(chunk, 1);
        ByteBuffer.wrap(chunk).putShort(11, (short) 7000);
        for (int i = 2; i < 256; i++) {
            ByteBuffer.wrap(chunk).putInt(5, i);
            accept(chunk, 1);
        }
        assertNull(receiver.poll(1));
        assertNull(receiver.poll(302));
        send(256, 1, 302);
        assertNotNull(receiver.poll(302));
        receiver.close();
        send(257, 1, 303);
        assertNull(receiver.poll(303));
    }
}
