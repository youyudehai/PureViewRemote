package io.pureview.remote;

/** A pull must start at the top and cross the threshold in a single vertical gesture. */
final class RefreshGesture {
    private final int slop, threshold;
    private float originX, originY;
    private boolean tracking, pulling;
    private float distance;

    RefreshGesture(int slop, int threshold) {
        this.slop = slop;
        this.threshold = Math.max(slop + 1, threshold);
    }

    void begin(float x, float y, boolean enabledAtTop) {
        cancel();
        tracking = enabledAtTop;
        originX = x;
        originY = y;
    }

    boolean move(float x, float y) {
        if (!tracking) return false;
        float dx = Math.abs(x - originX), dy = y - originY;
        if (!pulling && Math.max(dx, Math.abs(dy)) <= slop) return false;
        if (dy <= 0 || dx >= dy) {
            cancel();
            return false;
        }
        pulling = true;
        distance = dy;
        return true;
    }

    boolean finish(float x, float y) {
        boolean refresh = ready() && move(x, y) && ready();
        cancel();
        return refresh;
    }

    boolean ready() { return pulling && distance >= threshold; }
    float progress() { return distance / threshold; }

    void cancel() {
        tracking = pulling = false;
        distance = 0;
    }
}
