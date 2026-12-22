package io.pureview.remote;

import java.util.concurrent.TimeUnit;

/** Per-upload pacing. The only shared input is a read-only snapshot of the live video path. */
final class FilePacing {
    static final class Media {
        private long baseline;
        private String status = "good";
        private long updated;

        // Called by the existing video statistics tick. A still desktop with few
        // incoming frames is normal. Missing or late display of incoming frames isn't.
        synchronized void sample(long now, long rtt, long received, long lost, long displayed, int decodeMs) {
            if (rtt > 0) baseline = baseline == 0 ? rtt : Math.min(rtt, baseline + 1);
            long extra = rtt - baseline;
            if ((rtt == 0 && baseline > 0) || rtt > 180 || extra > baseline * .45 + 22 || decodeMs >= 120
                    || (lost >= 2 || (lost > 0 && received < 8)) || (received >= 6 && displayed * 2 < received)) {
                status = "bad";
            } else if (lost > 0 || extra > baseline * .2 + 9 || decodeMs >= 55 || (received >= 10 && displayed * 4 < received * 3)) {
                status = "busy";
            } else {
                status = "good";
            }
            updated = now;
        }

        synchronized String read(long now) {
            return updated != 0 && now - updated > 3000 ? "bad" : status;
        }
    }

    private static final long MIB = 1L << 20;
    private long bytesPerSecond;
    private long ackFloor = Long.MAX_VALUE;
    private double previous;
    private long cooldown;

    FilePacing(String initial) {
        bytesPerSecond = "bad".equals(initial) ? MIB / 4 : "busy".equals(initial) ? MIB / 2 : 3 * MIB / 2;
    }

    long intervalNs(int bytes) {
        return TimeUnit.SECONDS.toNanos(1) * bytes / bytesPerSecond;
    }

    // Acknowledge a bounded window. Discount baseline RTT when measuring
    // available delivery capacity, but cut back on queue growth or media harm.
    void ack(long windowNs, int bytes, long delayNs, String local, String remote) {
        ackFloor = Math.min(ackFloor, delayNs);
        long excess = TimeUnit.NANOSECONDS.toMillis(delayNs - ackFloor);
        double actual = bytes * 1e9 / Math.max(1_000_000, windowNs);
        cooldown = Math.max(0, cooldown - windowNs);
        boolean warning = !"good".equals(local) || !"good".equals(remote);
        if (warning && cooldown > 0 && excess <= 18) {
            previous = actual;
            return;
        }
        if (warning) cooldown = TimeUnit.MILLISECONDS.toNanos(200);
        double target;
        if ("bad".equals(local) || "bad".equals(remote) || excess > 50) {
            target = Math.min(bytesPerSecond * .54, actual * .9);
        } else if (!"good".equals(local) || !"good".equals(remote) || excess > 18) {
            target = Math.min(bytesPerSecond * .86, actual * 1.12);
        } else if (actual < previous * .72) {
            target = Math.min(bytesPerSecond, actual * 1.2);
        } else {
            double delivered = bytes * 1e9 / Math.max(1_000_000, windowNs - ackFloor);
            target = Math.min(bytesPerSecond * 1.28, delivered * 1.5);
        }
        bytesPerSecond = Math.max(MIB / 8, Math.min(256 * MIB, (long)target));
        previous = actual;
    }
}
