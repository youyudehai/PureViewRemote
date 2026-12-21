package io.pureview.remote;

/** Position relative to the usable area; rotate or resize without losing the chosen side. */
final class DockAnchor {
    private boolean right = true;
    private float heightFraction = .35f;
    private int left, top, rightmost, bottom;

    void bounds(int w, int h, int size, int insetLeft, int insetTop, int insetRight, int insetBottom) {
        int x = Math.max(0, w - size), y = Math.max(0, h - size);
        left = Math.min(x, insetLeft);
        top = Math.min(y, insetTop);
        rightmost = Math.max(left, x - insetRight);
        bottom = Math.max(top, y - insetBottom);
    }

    float clampX(float x) { return Math.max(left, Math.min(x, rightmost)); }
    float clampY(float y) { return Math.max(top, Math.min(y, bottom)); }

    void drop(float x, float y) {
        if (rightmost > left) right = x >= (left + rightmost) * .5f;
        if (bottom > top) heightFraction = (clampY(y) - top) / (bottom - top);
    }

    void restore(boolean right, float fraction) {
        this.right = right;
        this.heightFraction = Float.isFinite(fraction) ? Math.max(0f, Math.min(1f, fraction)) : .35f;
    }

    float fraction() { return heightFraction; }
    boolean right() { return right; }
    int x() { return right ? rightmost : left; }
    int y() { return top + Math.round(heightFraction * (bottom - top)); }
}
