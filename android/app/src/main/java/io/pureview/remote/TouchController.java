package io.pureview.remote;

import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.widget.FrameLayout;

import org.json.JSONObject;

import java.util.function.Consumer;

/** Only attach to the authenticated video surface. Coordinates exclude letterboxing. */
public final class TouchController implements View.OnTouchListener {
    public static final int FILL = TouchZoom.FILL, FIT = TouchZoom.FIT,
            STRETCH = TouchZoom.STRETCH, AUTO = TouchZoom.AUTO;

    public interface Listener {
        void send(byte[] packet);
        void sendJson(JSONObject message);
        default void onViewport(String viewport) {}
    }

    private final Listener listener;
    private final TouchGesture gesture;
    private final Pad pad;
    private final TouchZoom zoom = new TouchZoom();
    private final CursorState cursor = new CursorState();
    private int cursorSize = CursorSize.DEFAULT;
    private boolean zoomMode, playing, trackpad, touching, viewportChanged;
    private int mode = AUTO, sourceWidth, sourceHeight, desktopWidth, desktopHeight;
    private FrameLayout stage;
    private CursorOverlay pointer;
    private View video;
    private final View.OnLayoutChangeListener layout = (view, l, t, r, b, ol, ot, or, ob) -> resize(view);
    private final Runnable hold;

    public TouchController(Listener listener) {
        this.listener = listener;
        gesture = new TouchGesture(this::sendInput);
        pad = new Pad(this::sendInput);
        hold = gesture::hold;
    }

    public void attach(FrameLayout stage, View screen) {
        this.stage = stage;
        video = screen;
        video.addOnLayoutChangeListener(layout);
        pointer = new CursorOverlay(stage.getContext());
        stage.addView(pointer);
    }

    void prepareMeasurement(int sw, int sh) {
        if (video == null || sw < 1 || sh < 1 || sourceWidth < 1 || sourceHeight < 1) return;
        TouchZoom.Layout fit = new TouchZoom.Layout(sourceWidth, sourceHeight, sw, sh, mode);
        // The parent is measuring now. No second requestLayout is necessary.
        video.getLayoutParams().width = fit.width;
        video.getLayoutParams().height = fit.height;
    }

    public void fitVideo(int width, int height) {
        if (width < 1 || height < 1) return;
        sourceWidth = width;
        sourceHeight = height;
        if (stage == null || stage.getWidth() < 1 || stage.getHeight() < 1) return;
        int sw = stage.getWidth(), sh = stage.getHeight();
        TouchZoom.Layout fit = new TouchZoom.Layout(width, height, sw, sh, mode);
        if (fit.width != video.getLayoutParams().width || fit.height != video.getLayoutParams().height)
            video.setLayoutParams(new FrameLayout.LayoutParams(fit.width, fit.height, Gravity.CENTER));
        pointer.resize(cursorSize, width, height, fit.width, fit.height);
        if (zoom.resize(fit.width, fit.height, sw, sh, fit.base)) {
            cancelGesture();
            if (!zoomMode) zoom.follow(cursor.x(), cursor.y(), 0);
        }
        applyZoom();
    }

    public int fitMode() { return mode; }

    void restoreViewport(String saved) {
        if (zoom.restore(saved, mode)) applyZoom();
    }

    private void finishViewport() {
        if (viewportChanged) listener.onViewport(zoom.viewport(mode));
        viewportChanged = false;
    }

    void setCursorSize(int size) {
        cursorSize = CursorSize.valid(size) ? size : CursorSize.DEFAULT;
        fitVideo(sourceWidth, sourceHeight);
    }

    void setSensitivity(int percent) {
        gesture.setSensitivity(percent);
        pad.setSensitivity(percent);
    }

    public void setFitMode(int value) {
        if (value < FILL || value > AUTO) throw new IllegalArgumentException();
        mode = value;
        resetZoom();
        fitVideo(sourceWidth, sourceHeight);
    }

    public void setDesktopSize(int width, int height) {
        if (width > 1 && height > 1) {
            desktopWidth = width;
            desktopHeight = height;
        }
    }

    public void setPlaying(boolean on) {
        playing = on;
        if (!on) cancelGesture();
        updatePointer(on);
    }

    boolean cursorEmbedded() { return cursor.embedded(); }

    public void setEmbedded(boolean embedded) {
        cursor.legacyEmbedded(embedded);
        updatePointer(false);
    }

    public void onCursor(float x, float y, boolean embedded) {
        updatePointer(cursor.report(x, y, embedded));
    }

    private void sendInput(byte[] data) {
        listener.send(data);
        if (cursor.local(data, desktopWidth > 1 ? desktopWidth : sourceWidth,
                desktopHeight > 1 ? desktopHeight : sourceHeight)) updatePointer(true);
    }

    private void updatePointer(boolean moved) {
        if (pointer == null) return;
        // Never move the desktop under a finger during a direct drag.
        if (playing && moved && !zoomMode && (trackpad || !touching)) {
            float margin = 18f * stage.getResources().getDisplayMetrics().density;
            if (zoom.follow(cursor.x(), cursor.y(), margin)) {
                applyZoom();
                return;
            }
        }
        placePointer();
    }

    private void placePointer() {
        if (pointer == null) return;
        if (!playing || cursor.embedded() || sourceWidth < 1) pointer.setVisibility(View.INVISIBLE);
        else pointer.place(zoom.cursorX(cursor.x()), zoom.cursorY(cursor.y()), stage.getWidth(), stage.getHeight());
    }

    @Override
    public boolean onTouch(View view, MotionEvent event) {
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_DOWN) {
            viewportChanged = false;
            if (view.getWidth() < 1 || view.getHeight() < 1) return false;
            if (video != view) {
                if (video != null) video.removeOnLayoutChangeListener(layout);
                video = view;
                video.addOnLayoutChangeListener(layout);
            }
            resize(view);
        }
        if (zoomMode) {
            onZoom(event);
            return true; // Local gestures must never reach mouse or long-press handling.
        }
        if (action != MotionEvent.ACTION_MOVE) view.removeCallbacks(hold);
        switch (action) {
            case MotionEvent.ACTION_DOWN:
                // Android already inverted the view matrix for absolute and relative input.
                // Keep the drag threshold in physical pixels even at high magnification.
                touching = true;
                gesture.begin(inputX(event), inputY(event), view.getWidth(), view.getHeight(),
                        dragSlop(view),
                        view.getResources().getDisplayMetrics().density);
                view.postDelayed(hold, ViewConfiguration.getLongPressTimeout());
                break;
            case MotionEvent.ACTION_POINTER_DOWN:
                if (event.getPointerCount() == 2) {
                    gesture.beginPair(zoom, event.getX(0), event.getY(0), event.getX(1), event.getY(1),
                            ViewConfiguration.get(view.getContext()).getScaledTouchSlop());
                } else gesture.cancel();
                break;
            case MotionEvent.ACTION_MOVE:
                if (event.getPointerCount() == 1) gesture.move(inputX(event), inputY(event));
                else if (event.getPointerCount() == 2 && gesture.movePair(
                        event.getX(0), event.getY(0), event.getX(1), event.getY(1))) {
                    viewportChanged = true;
                    applyZoom();
                }
                break;
            case MotionEvent.ACTION_UP:
                gesture.end(inputX(event), inputY(event));
                finishViewport();
                touching = false;
                break;
            case MotionEvent.ACTION_POINTER_UP:
                gesture.endPair();
                finishViewport();
                break;
            case MotionEvent.ACTION_CANCEL:
                gesture.cancel();
                touching = false;
                break;
            default:
                return false;
        }
        return true;
    }

    private int dragSlop(View view) {
        int slop = ViewConfiguration.get(view.getContext()).getScaledTouchSlop();
        return Math.max(1, Math.round(slop / zoom.scale()));
    }

    // A following viewport changes the local coordinates of a stationary
    // finger. Undo that translation only when measuring relative movement.
    private float inputX(MotionEvent e) {
        return e.getX() + (trackpad || pad.held() ? zoom.translationX() / zoom.scale() : 0f);
    }

    private float inputY(MotionEvent e) {
        return e.getY() + (trackpad || pad.held() ? zoom.translationY() / zoom.scale() : 0f);
    }

    private void resize(View view) {
        if (stage != null) {
            fitVideo(sourceWidth, sourceHeight);
            return;
        }
        View stage = view.getParent() instanceof View ? (View) view.getParent() : view;
        if (zoom.resize(view.getWidth(), view.getHeight(), stage.getWidth(), stage.getHeight())) {
            cancelGesture();
            applyZoom();
        }
    }

    private void applyZoom() {
        if (video == null) return;
        video.setScaleX(zoom.scale());
        video.setScaleY(zoom.scale());
        video.setTranslationX(zoom.translationX());
        video.setTranslationY(zoom.translationY());
        placePointer();
    }

    private void onZoom(MotionEvent event) {
        int count = event.getPointerCount();
        if (count > 2) {
            zoom.cancel();
            return;
        }
        switch (event.getActionMasked()) {
            case MotionEvent.ACTION_DOWN:
                zoom.begin(event.getX(), event.getY());
                break;
            case MotionEvent.ACTION_POINTER_DOWN:
                zoom.addFinger(event.getX(0), event.getY(0), event.getX(1), event.getY(1));
                break;
            case MotionEvent.ACTION_MOVE:
                if (count == 1) zoom.pan(event.getX(), event.getY());
                else zoom.pinch(event.getX(0), event.getY(0), event.getX(1), event.getY(1));
                viewportChanged = true;
                applyZoom();
                break;
            case MotionEvent.ACTION_POINTER_UP:
                int remaining = 1 - event.getActionIndex();
                zoom.liftFinger(event.getX(remaining), event.getY(remaining));
                break;
            case MotionEvent.ACTION_UP:
                finishViewport();
                zoom.cancel();
                break;
            case MotionEvent.ACTION_CANCEL:
                zoom.cancel();
                break;
        }
    }

    private void cancelGesture() {
        viewportChanged = false;
        touching = false;
        if (video != null) video.removeCallbacks(hold);
        gesture.cancel();
        pad.release();
        zoom.cancel();
    }

    /** Finish preserves the current viewport so a magnified control can be tapped. */
    public void setZoomMode(boolean on) {
        if (zoomMode == on) return;
        cancelGesture();
        zoomMode = on;
    }

    public void resetZoom() {
        cancelGesture();
        zoomMode = false;
        zoom.reset();
        zoom.follow(cursor.x(), cursor.y(), 0);
        applyZoom();
    }

    public void setTrackpad(boolean on) {
        if (on != trackpad) cancelGesture();
        trackpad = on;
        gesture.setTrackpad(on);
    }

    /** Only the keys themselves may change the pressed state during a pad drag. */
    static final class Pad {
        private final Consumer<byte[]> send;
        private final TouchGesture motion;
        private int held;

        Pad(Consumer<byte[]> send) {
            this.send = send;
            motion = new TouchGesture(send);
            motion.setTrackpad(true);
        }

        boolean held() { return held != 0; }

        void setSensitivity(int percent) { motion.setSensitivity(percent); }

        void button(int id, boolean down) {
            if (id != 0 && id != 2) return;
            int bit = 1 << id;
            if (((held & bit) != 0) == down) return;
            held ^= bit;
            if (!held()) stopMotion();
            send.accept(InputPackets.button(id, down));
        }

        void begin(float x, float y, int width, int height, int slop, float density) {
            if (held()) motion.begin(x, y, width, height, slop, density);
        }

        void move(float x, float y) { motion.move(x, y); }

        // Never use end() here. Releasing the moving finger must not click.
        void stopMotion() { motion.cancel(); }

        void release() {
            button(0, false);
            button(2, false);
        }
    }

    public void padButton(int id, boolean down) {
        if ((id != 0 && id != 2) || (down && (!playing || zoomMode))) return;
        if (down && !pad.held()) cancelGesture();
        pad.button(id, down);
    }

    // Relative deltas from the key's stable local coordinate system. The
    // video may pan under the finger as the pointer approaches an edge.
    void padMotion(boolean begin, float x, float y) {
        if (!pad.held() || !playing || zoomMode || video == null) return;
        x /= zoom.scale();
        y /= zoom.scale();
        if (begin) pad.begin(x, y, video.getWidth(), video.getHeight(), dragSlop(video),
                video.getResources().getDisplayMetrics().density);
        else pad.move(x, y);
    }

    public void padWheel(int delta) {
        if (playing && !zoomMode && delta != 0) sendInput(InputPackets.padWheel(delta));
    }

    public void showDesktop() {
        if (playing && !zoomMode) listener.sendJson(InputPackets.showDesktop());
    }

    public void taskView() {
        if (playing && !zoomMode) listener.sendJson(InputPackets.taskView());
    }

    public void rightClick() {
        if (!pad.held()) gesture.rightClick();
    }

    public void key(String code) {
        InputPackets.key(code, listener::sendJson);
    }

    public void text(String text) {
        InputPackets.text(text, listener::sendJson);
    }

    public void release() {
        cancelGesture();
        listener.sendJson(InputPackets.releaseAll());
    }
}
