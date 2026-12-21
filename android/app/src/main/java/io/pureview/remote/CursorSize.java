package io.pureview.remote;

/** Height of the complete arrow, including its contrasting outline, in screen pixels. */
final class CursorSize {
    static final int SMALL = 0, MEDIUM = 1, LARGE = 2, DEFAULT = MEDIUM;

    private CursorSize() {}

    static boolean valid(int size) {
        return size >= SMALL && size <= LARGE;
    }

    static int height(int size, float density, int sourceW, int sourceH, int fitW, int fitH) {
        // Project a 20 px desktop pointer onto the fitted video. Use the
        // smaller axis for stretched video and never magnify it with a pinch.
        float projected = sourceW > 0 && sourceH > 0 && fitW > 0 && fitH > 0
                ? 20f * Math.min((float) fitW / sourceW, (float) fitH / sourceH)
                : 7f * density;
        // Preserve a readable silhouette on very small previews. On a dense
        // phone, low resolution video must not turn into a huge pointer.
        float medium = Math.max(11f, Math.max(5.5f * density, Math.min(8f * density, projected)));
        float factor = size == SMALL ? .7f : size == LARGE ? 1.6f : 1f;
        return Math.round(medium * factor);
    }
}
