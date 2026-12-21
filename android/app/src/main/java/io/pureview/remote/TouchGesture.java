package io.pureview.remote;

import java.util.function.Consumer;

/** Gesture state is confined to the UI thread. Delay single-finger clicks until release. */
final class TouchGesture {
    private enum State { IDLE, PRESS, DRAG, MOVE, HOLD, SCROLL }

    private final Consumer<byte[]> send;
    private State state = State.IDLE;
    private boolean trackpad;
    private int width, height, slop;
    private float x0, y0, lastX, lastY, remainderX, remainderY, scrollStep;

    TouchGesture(Consumer<byte[]> send) {
        this.send = send;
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
            remainderX += 1.4f * (x - lastX);
            remainderY += 1.4f * (y - lastY);
            int dx = Math.round(remainderX);
            int dy = Math.round(remainderY);
            remainderX -= dx;
            remainderY -= dy;
            if (dx != 0 || dy != 0) send.accept(InputPackets.relative(dx, dy));
        }
        lastX = x;
        lastY = y;
    }

    void beginScroll(float midpointY) {
        if (state == State.IDLE) return;
        cancel();
        state = State.SCROLL;
        lastY = midpointY;
    }

    void scroll(float midpointY) {
        if (state != State.SCROLL) return;
        // Finger up means content moves up. Host expects browser deltaY, not native Win32 sign.
        int steps = (int) ((lastY - midpointY) / scrollStep);
        if (steps != 0) {
            send.accept(InputPackets.wheel(steps * 120));
            lastY -= steps * scrollStep;
        }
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
        state = State.IDLE;
    }
}
