package io.pureview.remote;

/** Owned by the authenticated session, under its lock. Never stores video or credentials. */
final class MobileRecovery {
    private int generation = -1, codec = -1;
    private long next, waitUntil, delay = 4000, restoredAt;
    private boolean restored;

    void disable() {
        generation = -1;
        waitUntil = 0;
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

    boolean promote(int gen, long now) {
        if (generation < 0 || generation != gen || restored) return false;
        restoredAt = now;
        restored = true;
        return true;
    }
}
