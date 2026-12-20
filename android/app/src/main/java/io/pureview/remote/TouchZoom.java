package io.pureview.remote;

/**
 * Centre-pivot scale and pan for the fitted video inside its (possibly letterboxed) stage.
 * Inputs are local video coordinates, already mapped by Android through the inverse View
 * transform. Track fingers in stage pixels so moving the View never feeds back into a pan.
 */
final class TouchZoom {
    private static final float MAX_SCALE = 5f;
    private static final float MIN_SPAN = 16f;

    private int width, height, stageWidth, stageHeight;
    private float scale = 1f, tx, ty;
    private int fingers;
    private float lastX, lastY, lastSpan;

    float scale() { return scale; }
    float translationX() { return tx; }
    float translationY() { return ty; }

    void reset() {
        cancel();
        scale = 1f;
        tx = ty = 0f;
    }

    void cancel() {
        fingers = 0;
    }

    /** Keep the same part of the desktop centred when the phone rotates. */
    boolean resize(int w, int h, int stageW, int stageH) {
        if (w == width && h == height && stageW == stageWidth && stageH == stageHeight) return false;
        cancel();
        if (width > 0 && height > 0) {
            tx *= w / (float) width;
            ty *= h / (float) height;
        }
        width = w;
        height = h;
        stageWidth = stageW;
        stageHeight = stageH;
        clamp();
        return true;
    }

    private void clamp() {
        // A dimension that still fits must stay centred. Do not pan into empty space.
        float boundX = Math.max(0f, (width * scale - stageWidth) / 2f);
        float boundY = Math.max(0f, (height * scale - stageHeight) / 2f);
        tx = Math.max(-boundX, Math.min(tx, boundX));
        ty = Math.max(-boundY, Math.min(ty, boundY));
    }

    void begin(float x, float y) {
        fingers = 1;
        update(x, y, 0f, false);
    }

    void addFinger(float x1, float y1, float x2, float y2) {
        if (fingers != 1) return;
        fingers = 2;
        pair(x1, y1, x2, y2, false);
    }

    void liftFinger(float remainingX, float remainingY) {
        if (fingers == 2) begin(remainingX, remainingY);
    }

    void pan(float x, float y) {
        if (fingers == 1) update(x, y, 0f, true);
    }

    void pinch(float x1, float y1, float x2, float y2) {
        if (fingers == 2) pair(x1, y1, x2, y2, true);
    }

    private void pair(float x1, float y1, float x2, float y2, boolean moving) {
        float span = scale * (float) Math.hypot(x2 - x1, y2 - y1);
        update((x1 + x2) / 2f, (y1 + y2) / 2f, span, moving);
    }

    private void update(float localX, float localY, float span, boolean moving) {
        float x = (localX - width / 2f) * scale + tx;
        float y = (localY - height / 2f) * scale + ty;
        if (!Float.isFinite(x) || !Float.isFinite(y) || !Float.isFinite(span)) {
            cancel();
            return;
        }
        if (moving) {
            float next = scale;
            if (lastSpan >= MIN_SPAN && span >= MIN_SPAN) {
                next = Math.max(1f, Math.min(MAX_SCALE, scale * span / lastSpan));
            }
            // Keep the desktop pixel under the previous midpoint at the new midpoint.
            tx = x - (lastX - tx) * (next / scale);
            ty = y - (lastY - ty) * (next / scale);
            scale = next;
            clamp();
        }
        lastX = x;
        lastY = y;
        lastSpan = span;
    }
}
