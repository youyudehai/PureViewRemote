package io.pureview.remote;

/**
 * Centre-pivot scale and pan for the fitted video inside its (possibly letterboxed) stage.
 * Inputs are local video coordinates, already mapped by Android through the inverse View
 * transform. Track fingers in stage pixels so moving the View never feeds back into a pan.
 */
final class TouchZoom {
    static final int FILL = 0, FIT = 1, STRETCH = 2, AUTO = 3;
    private static final double MAX_AUTO_CROP = 1.4;
    private static final float MAX_SCALE = 5f;
    private static final float MIN_SPAN = 16f;

    private int width, height, stageWidth, stageHeight;
    private float base = 1f, scale = 1f, tx, ty;
    private int fingers;
    private float lastX, lastY, lastSpan;

    float scale() { return scale; }
    float translationX() { return tx; }
    float translationY() { return ty; }

    // Keep a relative scale and centre. Pixel offsets would drift when the
    // controller changes its window size or the host renegotiates resolution.
    String viewport(int mode) {
        if (width <= 0 || height <= 0) return null;
        return mode + "," + (scale / base) + "," + tx / (width * scale) + "," + ty / (height * scale);
    }

    boolean restore(String saved, int mode) {
        if (saved == null || saved.length() > 96 || width <= 0 || height <= 0) return false;
        String[] parts = saved.split(",", -1);
        if (parts.length != 4) return false;
        try {
            if (Integer.parseInt(parts[0]) != mode) return false;
            float factor = Float.parseFloat(parts[1]);
            float x = Float.parseFloat(parts[2]), y = Float.parseFloat(parts[3]);
            if (!(factor > 0 && factor <= MAX_SCALE + .0001f && Math.abs(x) <= .5f && Math.abs(y) <= .5f))
                return false;
            cancel();
            scale = Math.max(1f, base * Math.min(factor, MAX_SCALE));
            tx = x * width * scale;
            ty = y * height * scale;
            clamp();
            return true;
        } catch (NumberFormatException invalid) {
            return false;
        }
    }

    // Keep the TextureView itself no larger than the stage. Its uniform view
    // transform crops the fitted image, even on an unusually wide desktop.
    static final class Layout {
        final int width, height;
        final float base;

        Layout(int videoWidth, int videoHeight, int stageWidth, int stageHeight, int mode) {
            if (videoWidth < 1 || videoHeight < 1 || stageWidth < 1 || stageHeight < 1
                    || mode < FILL || mode > AUTO) throw new IllegalArgumentException();
            double sx = (double) stageWidth / videoWidth, sy = (double) stageHeight / videoHeight;
            double fit = Math.min(sx, sy);
            width = mode == STRETCH ? stageWidth : Math.max(1, (int) Math.round(videoWidth * fit));
            height = mode == STRETCH ? stageHeight : Math.max(1, (int) Math.round(videoHeight * fit));
            boolean cover = mode == FILL || (mode == AUTO && Math.max(sx, sy) <= MAX_AUTO_CROP * fit);
            base = cover ? Math.max((float) stageWidth / width, (float) stageHeight / height) : 1f;
        }
    }

    void reset() {
        cancel();
        scale = base;
        tx = ty = 0f;
    }

    void cancel() {
        fingers = 0;
    }

    /** Keep the same part of the desktop centred when the phone rotates. */
    boolean resize(int w, int h, int stageW, int stageH) {
        return resize(w, h, stageW, stageH, 1f);
    }

    boolean resize(int w, int h, int stageW, int stageH, float newBase) {
        if (w == width && h == height && stageW == stageWidth && stageH == stageHeight
                && base == newBase) return false;
        cancel();
        float next = Math.max(1f, newBase * (scale / base));
        if (width > 0 && height > 0) {
            tx *= (w * next) / (width * scale);
            ty *= (h * next) / (height * scale);
        }
        base = newBase;
        scale = next;
        width = w;
        height = h;
        stageWidth = stageW;
        stageHeight = stageH;
        clamp();
        return true;
    }

    // Match FrameLayout's integer centring and View's default centre pivot.
    float cursorX(float x) {
        return (stageWidth - width) / 2 + width / 2f + (x * (width - 1) - width / 2f) * scale + tx;
    }

    float cursorY(float y) {
        return (stageHeight - height) / 2 + height / 2f + (y * (height - 1) - height / 2f) * scale + ty;
    }

    /** Scroll just enough to follow a moving pointer without fighting manual panning. */
    boolean follow(float x, float y, float margin) {
        if (fingers != 0 || width < 1 || height < 1 || !Float.isFinite(x) || !Float.isFinite(y)) return false;
        float oldX = tx, oldY = ty;
        tx += correction(cursorX(x), stageWidth, margin);
        ty += correction(cursorY(y), stageHeight, margin);
        clamp();
        return oldX != tx || oldY != ty;
    }

    private static float correction(float p, int size, float margin) {
        float edge = Math.min(size * 0.15f, margin);
        return Math.max(edge, Math.min(size - 1f - edge, p)) - p;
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

    float span(float x1, float y1, float x2, float y2) {
        return scale * (float) Math.hypot(x2 - x1, y2 - y1);
    }

    private void pair(float x1, float y1, float x2, float y2, boolean moving) {
        update((x1 + x2) / 2f, (y1 + y2) / 2f, span(x1, y1, x2, y2), moving);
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
                // Fill is a starting crop, not a limit. Pinching in reveals the full desktop.
                next = Math.max(1f, Math.min(base * MAX_SCALE, scale * span / lastSpan));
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
