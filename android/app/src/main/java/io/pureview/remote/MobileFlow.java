package io.pureview.remote;

/** Session-local playback health. Only real transport failures bypass dwell time. */
final class MobileFlow {
    private long lastArrival = -1, lastCapture, late, lastSample = -1;
    private long holdUntil, nextCompare, lastSwitch = -1, distressUntil;
    private int history, severe, penalty, attempts;
    private boolean preferWss;
    private int recentFps, recentGap;

    void resetSamples() {
        lastArrival = lastSample = -1;
        late = distressUntil = history = severe = 0;
        recentFps = recentGap = 0;
    }

    void arrival(long now, long capture) {
        if (lastArrival >= 0) {
            // Compare intervals on the two clocks. No clock synchronization
            // needed. A static desktop has the same long gap on both sides.
            long sourceGap = (capture - lastCapture) & 0xffffffffL;
            late = Math.max(late, now - lastArrival - sourceGap);
        }
        lastArrival = now;
        lastCapture = capture;
    }

    boolean sample(long now, long elapsed, long received, long lost, int shown,
                   int maxGap, int decodeMs, int targetFps) {
        long jitter = late;
        late = 0;
        if (elapsed < 700 || elapsed > 2000 || lastSample >= 0 && now - lastSample > 2400) {
            resetSamples();
            return false;
        }
        lastSample = now;
        double loss = (double) lost / Math.max(1L, received + lost);
        int fps = (int)Math.round(shown * 1000.0 / elapsed);
        int target = Math.max(10, Math.min(120, targetFps));
        boolean moving = (received + lost) * 1000 >= 8 * elapsed || lost >= 4;
        boolean low = fps < target * .78;
        boolean frozen = maxGap >= 180 || shown == 0 && received >= 4;
        boolean missing = lost >= 2 && loss >= .06;
        // Late texture callbacks alone can be a slow GPU, an app pause,
        // or an idle host. Require evidence on the network too.
        boolean uneven = jitter >= 100 && frozen && (decodeMs < 0 || decodeMs < 75);
        boolean bad = moving && (missing && (low || frozen) || uneven);
        boolean acute = bad && (loss >= .25 && lost >= 4 || jitter >= 300 && maxGap >= 350);
        history = ((history << 1) | (bad ? 1 : 0)) & 15;
        severe = acute ? severe + 1 : 0;
        if (!bad) {
            if ((history & 3) == 0) distressUntil = 0;
            return false;
        }
        recentFps = fps;
        recentGap = maxGap;
        if (severe < 2 && Integer.bitCount(history) < 3) return false;
        distressUntil = now + 3500;
        return now >= holdUntil;
    }

    boolean compareWss(long now) {
        if (!distressed(now) || now < nextCompare) return false;
        // Avoid spending video bandwidth on a persistently inferior route.
        nextCompare = now + (8_000L << Math.min(3, attempts++));
        return true;
    }

    boolean enableUdpProbe(long now) {
        return now >= holdUntil && (!preferWss || distressed(now));
    }

    boolean distressed(long now) {
        return distressUntil != 0 && now < distressUntil;
    }

    boolean better(long now, int candidateFps, int candidateGap) {
        if (!distressed(now)) return false;
        // Require a useful margin, not just one more arriving frame.
        return candidateFps >= recentFps * 1.15 + 2
                || recentGap >= 180 && candidateGap * 2 < recentGap && candidateFps >= recentFps * .85;
    }

    void switched(long now, boolean udp, boolean soft) {
        boolean quickReturn = lastSwitch >= 0 && now - lastSwitch < 60_000;
        penalty = quickReturn ? Math.min(2, penalty + 1) : 0;
        // A first hard UDP outage keeps the fast v2.8.4 recovery schedule.
        // After a quality switch, stick to WSS while it actually plays well.
        preferWss = !udp && (soft || quickReturn);
        holdUntil = now + (soft || quickReturn ? 20_000L << penalty : 0);
        lastSwitch = now;
        nextCompare = 0;
        attempts = 0;
        resetSamples();
    }

    long quietSeconds(long now) { return Math.max(0, (holdUntil - now + 999) / 1000); }
    boolean prefersWss() { return preferWss; }
}
