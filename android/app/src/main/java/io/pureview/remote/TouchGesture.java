package io.pureview.remote;

import java.util.function.Consumer;

/** Gesture state is confined to the UI thread. Delay single-finger clicks until release. */
final class TouchGesture {
    static final int MIN_SPEED = 25, DEFAULT_SPEED = 100, MAX_SPEED = 200, SPEED_STEP = 5;
    private static final float ORIGINAL_GAIN = 1.4f;
    private enum State { IDLE, PRESS, DRAG, MOVE, HOLD, PAIR, PINCH, SCROLL, REMAINING }

    private final Consumer<byte[]> send;
    private State state = State.IDLE;
    private boolean trackpad;
    private float gain = ORIGINAL_GAIN;
    private int width, height, slop;
    private float x0, y0, lastX, lastY, remainderX, remainderY, scrollStep;
    private TouchZoom pairZoom;
    private float initialSpan, initialHalfGapY;

    TouchGesture(Consumer<byte[]> send) {
        this.send = send;
    }

    static boolean validSpeed(int percent) {
        return percent >= MIN_SPEED && percent <= MAX_SPEED && percent % SPEED_STEP == 0;
    }

    void setSensitivity(int percent) {
        gain = validSpeed(percent) ? ORIGINAL_GAIN * (percent / 100f) : ORIGINAL_GAIN;
    }

    void setTrackpad(boolean on) {
        if (trackpad != on) {
            cancel();
            trackpad = on;
        }
    }

    void begin(float x, float y, int width, int height, int slop, float density) {
        cancel();
        state = State.PRESS;
        this.width = width;
        this.height = height;
        this.slop = slop;
        this.scrollStep = 32f * Math.max(1f, density);
        x0 = lastX = x;
        y0 = lastY = y;
        remainderX = remainderY = 0f;
    }

    void hold() {
        if (state != State.PRESS) return;
        state = State.HOLD;
        if (!trackpad) send.accept(InputPackets.absolute(x0, y0, width, height));
        rightClick();
    }

    void rightClick() {
        send.accept(InputPackets.button(2, true));
        send.accept(InputPackets.button(2, false));
    }

    void move(float x, float y) {
        if (state == State.PRESS) {
            if (Math.hypot(x - x0, y - y0) <= slop) return;
            if (trackpad) {
                state = State.MOVE;
            } else {
                state = State.DRAG;
                send.accept(InputPackets.absolute(x0, y0, width, height));
                send.accept(InputPackets.button(0, true));
            }
        }
        if (state == State.DRAG) {
            send.accept(InputPackets.absolute(x, y, width, height));
        } else if (state == State.MOVE) {
            // Scale only relative travel. Carry sub-pixel movement between samples.
            remainderX += gain * (x - lastX);
            remainderY += gain * (y - lastY);
            int dx = Math.round(remainderX);
            int dy = Math.round(remainderY);
            remainderX -= dx;
            remainderY -= dy;
            if (dx != 0 || dy != 0) send.accept(InputPackets.relative(dx, dy));
        }
        lastX = x;
        lastY = y;
    }

    void beginPair(TouchZoom zoom, float x1, float y1, float x2, float y2, int physicalSlop) {
        if (state == State.IDLE) return;
        // Release an existing drag immediately. Never send a pending tap or hold.
        cancel();
        state = State.PAIR;
        pairZoom = zoom;
        zoom.begin(x1, y1);
        zoom.addFinger(x1, y1, x2, y2);
        initialSpan = zoom.span(x1, y1, x2, y2);
        initialHalfGapY = Math.abs(y1 - y2) * .5f * zoom.scale();
        slop = Math.max(1, physicalSlop);
        lastY = (y1 + y2) * .5f * zoom.scale();
    }

    /** Returns true only for a local viewport transform. Intent locks until a finger lifts. */
    boolean movePair(float x1, float y1, float x2, float y2) {
        if (pairZoom == null) return false;
        // Follow is suspended while paired. Compare physical travel, independent of zoom.
        float midpointY = (y1 + y2) * .5f * pairZoom.scale();
        if (state == State.PAIR) {
            float spread = Math.abs(pairZoom.span(x1, y1, x2, y2) - initialSpan);
            float travel = Math.abs(midpointY - lastY);
            // Only scroll if both fingers travelled vertically in the same direction.
            // Using their separation handles swapped indices and a stationary pivot.
            float halfGapY = Math.abs(y1 - y2) * .5f * pairZoom.scale();
            boolean parallel = travel - Math.abs(halfGapY - initialHalfGapY) >= slop;
            if (spread >= slop && (!parallel || spread > travel)) state = State.PINCH;
            else if (parallel && travel >= scrollStep) state = State.SCROLL;
            else return false;
        }
        if (state == State.PINCH) {
            pairZoom.pinch(x1, y1, x2, y2);
            return true;
        }
        // Finger up means content moves up. Host expects browser deltaY, not native Win32 sign.
        int steps = (int) ((lastY - midpointY) / scrollStep);
        if (steps != 0) {
            send.accept(InputPackets.wheel(steps * 120));
            lastY -= steps * scrollStep;
        }
        return false;
    }

    void endPair() {
        if (pairZoom == null) return;
        cancel();
        // A second finger may land again. The remaining finger alone cannot click or drag.
        state = State.REMAINING;
    }

    void end(float x, float y) {
        // Android can coalesce a short swipe into DOWN + UP. Process the final
        // relative delta before deciding whether this was a stationary tap.
        if (trackpad && (state == State.PRESS || state == State.MOVE) && (x != lastX || y != lastY)) {
            move(x, y);
        }
        if (state == State.PRESS) {
            if (!trackpad) send.accept(InputPackets.absolute(x0, y0, width, height));
            send.accept(InputPackets.button(0, true));
            send.accept(InputPackets.button(0, false));
        } else if (state == State.DRAG && (x != lastX || y != lastY)) {
            send.accept(InputPackets.absolute(x, y, width, height));
        }
        cancel();
    }

    void cancel() {
        if (state == State.DRAG) send.accept(InputPackets.button(0, false));
        if (pairZoom != null) {
            pairZoom.cancel();
            pairZoom = null;
        }
        state = State.IDLE;
    }
}
