package io.pureview.remote;

import java.util.ArrayDeque;

/**
 * Decoder-thread accounting. Remote presentation timestamps are opaque frame IDs,
 * never subtracted from the local monotonic clock. Samples do not retain pixels.
 */
final class VideoTimeline {
    private static final int MAX_TIMESTAMPS = 64;
    private static final int LATE_MS = 50;
    private static final int BURST_GAP_MS = 6;
    private static final int MIN_PROGRESS_MS = 16;
    private static final int CODEC_TIMEOUT_MS = 1_200;
    private static final int RESET_COOLDOWN_MS = 10_000;

    private static final class Stamp {
        final long pts, receivedMs;
        Stamp(long pts, long receivedMs) {
            this.pts = pts;
            this.receivedMs = receivedMs;
        }
    }

    private final ArrayDeque<Stamp> submitted = new ArrayDeque<>();
    private long lastOutput = Long.MIN_VALUE, lastRender = Long.MIN_VALUE;
    private long lastReset = Long.MIN_VALUE;
    private long pendingSince;
    private volatile int receiveToDecodeMs = -1;

    void clear() {
        submitted.clear();
        lastRender = lastOutput = Long.MIN_VALUE;
        receiveToDecodeMs = -1;
    }

    void submit(long pts, long receivedMs, long now) {
        if (submitted.isEmpty()) pendingSince = now;
        if (submitted.size() >= MAX_TIMESTAMPS) submitted.removeFirst();
        submitted.addLast(new Stamp(pts, receivedMs));
    }

    /** Decode every reference. When behind, skip only display of an already decoded picture. */
    boolean render(long pts, long now) {
        // Some decoders have a steady multi-frame pipeline. A constant delay
        // alone is not a reason to discard frames paced normally by the codec.
        boolean burst = lastOutput != Long.MIN_VALUE && now - lastOutput < BURST_GAP_MS;
        lastOutput = now;
        Stamp sample = null;
        while (!submitted.isEmpty()) {
            Stamp first = submitted.removeFirst();
            if (first.pts == pts) {
                sample = first;
                break;
            }
        }
        // A codec may rewrite PTS. Display without claiming a measured latency.
        receiveToDecodeMs = sample == null ? -1 : (int) Math.min(Integer.MAX_VALUE,
                Math.max(0, now - sample.receivedMs));
        // UDP repair or a TCP read may release several frames at once. Their
        // local receive-to-decode time is short even after a long network wait.
        // Coalesce only intermediate pictures when both input and output are
        // bunched, or when the decoder is catching up on an aged backlog.
        Stamp next = submitted.peekFirst();
        if (burst && sample != null && next != null && lastRender != Long.MIN_VALUE
                && now - lastRender < MIN_PROGRESS_MS
                && (receiveToDecodeMs > LATE_MS || next.receivedMs - sample.receivedMs < BURST_GAP_MS)) {
            return false;
        }
        lastRender = now;
        return true;
    }

    int delayMs() { return receiveToDecodeMs; }

    enum Recovery { NONE, RESET, INCOMPATIBLE }

    /** A quiet network or idle desktop is not evidence of decoder failure. */
    Recovery check(long now, long lastPacket, long receivingSince) {
        if (lastOutput == Long.MIN_VALUE || submitted.isEmpty()
                || now - Math.max(lastOutput, pendingSince) < CODEC_TIMEOUT_MS
                || now - lastPacket > 400 || now - receivingSince < CODEC_TIMEOUT_MS) return Recovery.NONE;
        if (lastReset != Long.MIN_VALUE && now - lastReset < RESET_COOLDOWN_MS) {
            return Recovery.INCOMPATIBLE;
        }
        lastReset = now;
        return Recovery.RESET;
    }
}
