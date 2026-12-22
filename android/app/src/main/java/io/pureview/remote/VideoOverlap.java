package io.pureview.remote;

import java.nio.ByteBuffer;
import java.util.ArrayList;

/** Align two short copies of the same encoder output. Only one is decoded. */
final class VideoOverlap {
    private long keyPts, lastPts;
    private int keyCapture, keySeq, lastSeq, skipThrough, offset;
    private boolean seenKey, translating;

    void reset() {
        seenKey = translating = false;
        offset = skipThrough = 0;
    }

    boolean canJoin(byte[] key) {
        if ((key[1] & 1) == 0) return false;
        ByteBuffer header = ByteBuffer.wrap(key);
        return !seenKey || sameKey(header) || header.getLong(10) > lastPts;
    }

    private boolean sameKey(ByteBuffer header) {
        return header.getLong(10) == keyPts && header.getInt(6) == keyCapture;
    }

    boolean join(byte[] key) {
        if (!canJoin(key)) return false;
        ByteBuffer header = ByteBuffer.wrap(key);
        translating = seenKey && sameKey(header);
        if (translating) {
            // A common key means both streams have the same delta order.
            // Only decoder-local IDs change, never wire ACK or repair IDs.
            offset = keySeq - header.getInt(2);
            skipThrough = lastSeq - offset;
        }
        return true;
    }

    boolean deliver(byte[] frame) {
        ByteBuffer header = ByteBuffer.wrap(frame);
        boolean key = (frame[1] & 1) != 0;
        int seq = header.getInt(2);
        if (translating) {
            if (Integer.compareUnsigned(seq, skipThrough) <= 0) return false;
            if (key) translating = false;
            else header.putInt(2, seq + offset);
        }
        lastSeq = header.getInt(2);
        lastPts = header.getLong(10);
        if (key) {
            seenKey = true;
            keySeq = lastSeq;
            keyPts = lastPts;
            keyCapture = header.getInt(6);
        }
        return true;
    }

    /** Trial packets stay off the decoder until a confirmed handover. */
    static final class Trial {
        final ArrayList<byte[]> packets = new ArrayList<>();
        private int bytes, previous, gapMs;
        private long first, latest;
        boolean failed;

        void add(byte[] packet, long now) {
            if (failed) return;
            boolean key = (packet[1] & 1) != 0;
            int seq = ByteBuffer.wrap(packet).getInt(2);
            if (packets.isEmpty() && !key || !packets.isEmpty() && seq != previous + 1
                    || bytes + packet.length > 2 * 1024 * 1024 || packets.size() >= 48) {
                failed = true;
                return;
            }
            if (packets.isEmpty()) first = now;
            else gapMs = Math.max(gapMs, (int)(now - latest));
            if (gapMs > 100) failed = true;
            latest = now;
            previous = seq;
            bytes += packet.length;
            packets.add(packet);
        }

        boolean ready() { return !failed && packets.size() >= 5 && latest - first >= 115; }
        int fps() { return (int)((packets.size() - 1) * 1000L / Math.max(1, latest - first)); }
        int gap() { return gapMs; }

        int keyIndex() {
            for (int i = packets.size() - 1; i >= 0; --i)
                if ((packets.get(i)[1] & 1) != 0) return i;
            return -1;
        }
    }
}
