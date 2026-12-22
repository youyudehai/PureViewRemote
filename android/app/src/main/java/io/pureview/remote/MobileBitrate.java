package io.pureview.remote;

/** One observation per UI statistics tick. Never change resolution, FPS or the host profile. */
final class MobileBitrate {
    private int ceiling, target, previousStable, framePressure, queuePressure, lossHistory, clean;
    private long minRtt, reducedRtt, changedAt, probeAfter, repairedAtTick;

    private void clearPressure() {
        framePressure = queuePressure = lossHistory = clean = 0;
    }

    void reset(long now, int rate) {
        ceiling = target = rate;
        minRtt = Long.MAX_VALUE;
        reducedRtt = 0;
        changedAt = now;
        probeAfter = now;
        repairedAtTick = -1;
        previousStable = 0;
        clearPressure();
    }

    static boolean eligible(boolean supportedTransport, boolean hot, int viewers) {
        return supportedTransport && hot && viewers == 1;
    }

    int sample(long now, long elapsed, long received, long lost, int shown, long rtt,
               int decodeMs, int rate, boolean allowed, long repairedTotal) {
        long repairs = repairedAtTick < 0 ? 0 : Math.max(0, repairedTotal - repairedAtTick);
        repairedAtTick = repairedTotal;
        // Never stack adjustments on an unconfirmed rate, another viewer's
        // settings, an idle desktop or a long pause of the UI thread.
        boolean sparse = (received + lost) * 1000 < 8 * elapsed;
        boolean severe = lost >= 2 && lost * 4 >= received + lost;
        if (!allowed || ceiling < 2 || rate != target || elapsed < 700 || elapsed > 2000
                || (sparse && !severe)) {
            clearPressure();
            if (!allowed || elapsed > 2000) {
                minRtt = Long.MAX_VALUE;
                reducedRtt = 0;
            }
            return 0;
        }
        // A route change can permanently increase the RTT floor. Forget an old
        // baseline gradually instead of forcing the minimum rate indefinitely.
        if (rtt > 0) minRtt = rtt <= minRtt ? rtt : minRtt + (rtt - minRtt + 19) / 20;
        double loss = (double) lost / Math.max(1L, received + lost);
        boolean behind = shown < 0.75 * received;
        boolean inflated = rtt > 0 && rtt - minRtt > Math.max(45, minRtt / 2);
        // A plateau after switching routes or draining a queue should not
        // trigger successive reductions unless RTT keeps rising or frames fail.
        if (rtt > 0 && !inflated) reducedRtt = 0;
        boolean growing = inflated && (reducedRtt == 0 || rtt >= reducedRtt + 25);
        queuePressure = growing ? queuePressure + 1 : 0;
        boolean struggling = loss >= .025 || (behind && (decodeMs > 45 || shown == 0));
        framePressure = struggling ? framePressure + 1 : 0;
        // A missing reference followed by a clean second can repeat forever
        // without two consecutive bad ticks. Require multiple *lost* frames
        // on both sides of the gap, never just FEC repairs or one slow render.
        lossHistory = ((lossHistory << 1) | (lost >= 2 && loss >= .025 ? 1 : 0)) & 0b111;
        boolean recurringLoss = lossHistory == 0b101;

        // Repaired and authenticated frames are already in received. A burst
        // of repairs defers the next upward probe but never lowers the rate.
        boolean clear = rtt > 0 && rtt - minRtt <= Math.max(15, minRtt / 4);
        boolean healthy = !behind && loss < .005 && repairs <= .05 * received && clear
                && decodeMs >= 0 && decodeMs < 40;
        clean = healthy ? clean + 1 : 0;
        int next = rate;
        if ((framePressure >= 2 || queuePressure >= 2 || recurringLoss)
                && now - changedAt >= (severe ? 2_000 : 5_000)) {
            int floor = Math.min(ceiling, Math.max(3, ceiling / 3));
            next = Math.min(rate, Math.max(floor, rate * (loss >= .10 ? 70 : 82) / 100));
            if (inflated) reducedRtt = rtt;
            // Revoke a failed step first. Repeated probes at the link's limit
            // must not ratchet the bitrate below a previously stable level.
            boolean failedProbe = previousStable > 0 && now - changedAt <= 10_000;
            if (failedProbe) next = previousStable;
            probeAfter = Math.max(probeAfter, now + (failedProbe ? 24_000 : 8_000));
        } else if (clean >= 5 && now >= probeAfter && now - changedAt >= 5_000) {
            next = Math.min(ceiling, rate + Math.max(1, ceiling / 10));
        }
        if (next == rate) return 0;
        target = next;
        previousStable = next > rate ? rate : 0;
        changedAt = now;
        clearPressure();
        return next;
    }
}
