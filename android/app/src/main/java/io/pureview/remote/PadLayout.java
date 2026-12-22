package io.pureview.remote;

/** Shared normalized centers, independent sizes and opacity. All geometry uses safe-area pixels. */
final class PadLayout {
    static final int COUNT = 3, MIN_SIZE = 75, MAX_SIZE = 160, MIN_ALPHA = 25;
    final float[] x = {-1, -1, -1}, y = {-1, -1, -1};
    final int[] size = {100, 100, 100}, opacity = {100, 100, 100};

    static final class Box {
        final int x, y, w, h;
        Box(int x, int y, int w, int h) { this.x = x; this.y = y; this.w = w; this.h = h; }
        boolean overlaps(Box other, int gap) {
            return x < other.x + other.w + gap && other.x < x + w + gap
                    && y < other.y + other.h + gap && other.y < y + h + gap;
        }
    }

    /** Safe-area defaults. A custom layout always wins in place(). */
    static Box[] defaults(int width, int height, Box rail, float density) {
        int gap = Math.min(Math.round(12 * density), width / 12);
        int buttonW = Math.min(Math.round(64 * density), width / 4);
        int buttonH = Math.min(Math.round(60 * density), height / 3);
        int x = (width - 2 * buttonW - gap) / 2;
        int y = height - buttonH - Math.min(height / 12, Math.round(24 * density));
        int wheelW = Math.min(Math.round(48 * density), width / 5);
        int wheelH = Math.min(Math.round(108 * density), height / 3);
        // The wheel stays on the right when the settings handle moves left.
        int right = rail.x > 0 ? rail.x : width;
        int wx = Math.max(0, right - gap - wheelW);
        return new Box[]{new Box(x, y, buttonW, buttonH),
                new Box(wx, (height - wheelH) / 2, wheelW, wheelH),
                new Box(x + buttonW + gap, y, buttonW, buttonH)};
    }

    void copy(PadLayout other) {
        for (int i = 0; i < COUNT; i++) {
            x[i] = other.x[i];
            y[i] = other.y[i];
            size[i] = other.size[i];
            opacity[i] = other.opacity[i];
        }
    }

    void remember(Box[] visible, int width, int height) {
        if (visible == null || width <= 0 || height <= 0) return;
        for (int i = 0; i < COUNT; i++) {
            Box b = visible[i];
            move(i, b.x + b.w / 2f, b.y + b.h / 2f, width, height);
        }
    }

    void move(int i, float cx, float cy, int width, int height) {
        x[i] = Math.max(0, Math.min(1, cx / Math.max(1, width)));
        y[i] = Math.max(0, Math.min(1, cy / Math.max(1, height)));
    }

    /** Place the moving control last, so dragging one never pushes its neighbours away. */
    Box[] place(int width, int height, Box rail, Box[] defaults, int gap, int moving) {
        Box[] result = new Box[COUNT], obstacles = new Box[COUNT + 1];
        obstacles[0] = rail;
        int n = 1;
        for (int step = 0; step <= COUNT; step++) {
            int i = step == COUNT ? moving : step;
            if (i < 0 || (step < COUNT && i == moving)) continue;
            Box d = defaults[i];
            int w = Math.max(1, Math.min(width, Math.round(d.w * size[i] / 100f)));
            int h = Math.max(1, Math.min(height, Math.round(d.h * size[i] / 100f)));
            float cx = x[i] >= 0 ? x[i] * width : d.x + d.w / 2f;
            float cy = y[i] >= 0 ? y[i] * height : d.y + d.h / 2f;
            Box best;
            // Only shrink the effective size when a tiny window has no feasible placement.
            while ((best = nearest(width, height, cx, cy, w, h, obstacles, n, gap)) == null) {
                if (w == 1 && h == 1) {
                    best = nearest(width, height, cx, cy, w, h, obstacles, n, 0);
                    if (best == null) best = new Box(0, 0, 0, 0);
                    break;
                }
                w = Math.max(1, w * 9 / 10);
                h = Math.max(1, h * 9 / 10);
            }
            result[i] = obstacles[n++] = best;
        }
        return result;
    }

    // The nearest feasible top-left lies at the preferred point or on an obstacle edge.
    private static Box nearest(int width, int height, float cx, float cy, int w, int h,
                               Box[] obstacles, int n, int gap) {
        int dx = Math.round(cx - w / 2f), dy = Math.round(cy - h / 2f);
        int[] xs = new int[1 + 2 * n], ys = new int[xs.length];
        xs[0] = dx;
        ys[0] = dy;
        for (int j = 0; j < n; j++) {
            Box b = obstacles[j];
            xs[1 + j * 2] = b.x - w - gap;
            xs[2 + j * 2] = b.x + b.w + gap;
            ys[1 + j * 2] = b.y - h - gap;
            ys[2 + j * 2] = b.y + b.h + gap;
        }
        Box best = null;
        long distance = Long.MAX_VALUE;
        for (int xx : xs) {
            int x = Math.max(0, Math.min(width - w, xx));
            candidate: for (int yy : ys) {
                int y = Math.max(0, Math.min(height - h, yy));
                long d = (long)(x - dx)*(x - dx) + (long)(y - dy)*(y - dy);
                if (d >= distance) continue;
                Box test = new Box(x, y, w, h);
                for (int j = 0; j < n; j++) if (test.overlaps(obstacles[j], gap)) continue candidate;
                if (d == 0) return test;
                best = test;
                distance = d;
            }
        }
        return best;
    }
}
