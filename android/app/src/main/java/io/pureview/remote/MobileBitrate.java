package io.pureview.remote;

/** One observation per UI statistics tick. Never change resolution, FPS or the host profile. */
final class MobileBitrate {
    private int ceiling, bad, clean;
    private long minRtt, changedAt;

    void reset(long now, int rate) {
        ceiling = rate;
        minRtt = Long.MAX_VALUE;
        changedAt = now;
        bad = clean = 0;
    }

    static boolean eligible(boolean udp, boolean hot, int viewers) {
        return udp && hot && viewers == 1;
    }

    int sample(long now, long elapsed, long received, long lost, int shown, long rtt,
               int decodeMs, int rate, boolean allowed) {
        // Long UI pauses, idle desktops and mode switches are not evidence of congestion.
        if (!allowed || ceiling < 2 || rate < 2 || rate > ceiling || elapsed < 700 || elapsed > 2000
                || (received + lost) * 1000 < 8 * elapsed) {
            bad = clean = 0;
            return 0;
        }
        // A route change can permanently increase the RTT floor. Forget an old
        // baseline gradually instead of forcing the minimum rate indefinitely.
        if (rtt > 0) minRtt = rtt <= minRtt ? rtt : minRtt + (rtt - minRtt + 19) / 20;
        double loss = (double) lost / Math.max(1L, received + lost);
        boolean behind = shown < 0.75 * received;
        boolean inflated = rtt > 0 && rtt - minRtt > Math.max(45, minRtt / 2);
        boolean pressure = loss >= .025 || inflated || (behind && (decodeMs > 45 || shown == 0));
        boolean healthy = !behind && loss < .005 && !inflated && rtt > 0
                && decodeMs >= 0 && decodeMs < 40;
        bad = pressure ? bad + 1 : 0;
        clean = healthy ? clean + 1 : 0;
        int next = rate;
        if (bad >= 2 && now - changedAt >= 5_000) {
            int floor = Math.min(ceiling, Math.max(3, ceiling / 3));
            next = Math.min(rate, Math.max(floor, rate * (loss >= .10 ? 70 : 82) / 100));
        } else if (clean >= 8 && now - changedAt >= 12_000) {
            next = Math.min(ceiling, rate + Math.max(1, ceiling / 10));
        }
        if (next == rate) return 0;
        changedAt = now;
        bad = clean = 0;
        return next;
    }
}
