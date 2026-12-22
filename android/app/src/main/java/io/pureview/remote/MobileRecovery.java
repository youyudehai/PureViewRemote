package io.pureview.remote;

import java.nio.ByteBuffer;

/** Owned by the authenticated session, under its lock. Never stores video or credentials. */
final class MobileRecovery {
    private int generation = -1, codec = -1;
    private long next, waitUntil, delay = 4000, restoredAt;
    private boolean restored;
    private long keyPts, lastPts;
    private int keyCapture, keySeq, lastSeq, skipThrough, offset;
    private boolean seenKey;

    void disable() {
        generation = -1;
        waitUntil = 0;
        seenKey = false;
        offset = skipThrough = 0;
    }

    void arm(int gen, int codecId, long now) {
        disable();
        if (restored && now - restoredAt >= 20_000) delay = 4000;
        restored = false;
        if (gen < 0 || gen > 255 || codecId < 0 || codecId > 1) return;
        generation = gen;
        codec = codecId;
        next = now + delay;
    }

    void aborted(long now) {
        arm(generation, codec, now);
    }

    boolean request(long now) {
        if (generation < 0 || restored || now < next) return false;
        waitUntil = now + 3000;
        delay = Math.min(60_000, delay * 2);
        next = now + delay;
        return true;
    }

    boolean accept(int gen, int codecId, long now) {
        if (generation < 0 || gen != generation || codec != codecId || restored
                || waitUntil == 0 || now >= waitUntil) return false;
        waitUntil = 0;
        return true;
    }

    String status(long now, boolean probing) {
        if (generation < 0) return "";
        if (restored) return "已自动恢复 UDP";
        if (probing || waitUntil > now) return "WSS 播放中 · 正在检测 UDP";
        return "WSS 播放中 · " + Math.max(1, (next - now + 999) / 1000) + " 秒后重试 UDP";
    }

    void wss(byte[] frame) {
        if (generation < 0) return;
        ByteBuffer header = ByteBuffer.wrap(frame);
        lastSeq = header.getInt(2);
        lastPts = header.getLong(10);
        if ((frame[1] & 1) != 0) {
            keySeq = lastSeq;
            keyCapture = header.getInt(6);
            keyPts = lastPts;
            seenKey = true;
        }
    }

    // Only called on authenticated, reassembled Annex B frames. Never
    // replace a newer WSS reference with an older one from the trial.
    boolean promote(byte[] frame, int gen, long now) {
        if (generation < 0 || generation != gen || restored || (frame[1] & 1) == 0) return false;
        ByteBuffer header = ByteBuffer.wrap(frame);
        long pts = header.getLong(10);
        if (seenKey && pts == keyPts && keyCapture == header.getInt(6)) {
            // Both transports used the same encoder. WSS emits only contiguous
            // deltas after this IDR. Continue the decoder's local sequence and
            // skip the overlap. UDP repair and ACKs retain their wire IDs.
            offset = keySeq - header.getInt(2);
            skipThrough = lastSeq - offset;
        } else if (seenKey && pts < lastPts) {
            return false;
        }
        restoredAt = now;
        restored = true;
        return true;
    }

    boolean deliver(byte[] frame) {
        if (skipThrough == 0) return true;
        ByteBuffer header = ByteBuffer.wrap(frame);
        int seq = header.getInt(2);
        if (Integer.compareUnsigned(seq, skipThrough) <= 0) return false;
        if ((frame[1] & 1) != 0) {
            offset = skipThrough = 0;
        } else {
            header.putInt(2, seq + offset);
        }
        return true;
    }
}
