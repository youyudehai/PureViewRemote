package io.pureview.remote;

import android.os.Handler;
import android.os.Looper;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;

import org.json.JSONObject;

/** Only attach to the authenticated video surface. Coordinates exclude letterboxing. */
public final class TouchController implements View.OnTouchListener {
    public interface Listener {
        void send(byte[] packet);
        void sendJson(JSONObject message);
    }

    private final Listener listener;
    private final TouchGesture gesture;
    private final TouchZoom zoom = new TouchZoom();
    private boolean zoomMode;
    private View video;
    private final View.OnLayoutChangeListener layout = (view, l, t, r, b, ol, ot, or, ob) -> resize(view);
    private final Handler timer = new Handler(Looper.getMainLooper());
    private final Runnable hold;

    public TouchController(Listener listener) {
        this.listener = listener;
        gesture = new TouchGesture(listener::send);
        hold = gesture::hold;
    }

    @Override
    public boolean onTouch(View view, MotionEvent event) {
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_DOWN) {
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
        if (action != MotionEvent.ACTION_MOVE) timer.removeCallbacks(hold);
        switch (action) {
            case MotionEvent.ACTION_DOWN:
                // Android already inverted the view matrix for absolute and relative input.
                // Keep the drag threshold in physical pixels even at high magnification.
                int slop = ViewConfiguration.get(view.getContext()).getScaledTouchSlop();
                gesture.begin(event.getX(), event.getY(), view.getWidth(), view.getHeight(),
                        Math.max(1, Math.round(slop / zoom.scale())),
                        view.getResources().getDisplayMetrics().density);
                timer.postDelayed(hold, ViewConfiguration.getLongPressTimeout());
                break;
            case MotionEvent.ACTION_POINTER_DOWN:
                if (event.getPointerCount() == 2) gesture.beginScroll(midpointY(event));
                else gesture.cancel();
                break;
            case MotionEvent.ACTION_MOVE:
                if (event.getPointerCount() == 1) gesture.move(event.getX(), event.getY());
                else if (event.getPointerCount() == 2) gesture.scroll(midpointY(event));
                break;
            case MotionEvent.ACTION_UP:
                gesture.end(event.getX(), event.getY());
                break;
            case MotionEvent.ACTION_POINTER_UP:
            case MotionEvent.ACTION_CANCEL:
                // No click from the remaining finger after a scroll.
                gesture.cancel();
                break;
            default:
                return false;
        }
        return true;
    }

    private float midpointY(MotionEvent e) {
        // Wheel scrolling uses physical finger travel, not desktop coordinates.
        return (e.getY(0) + e.getY(1)) * zoom.scale() / 2f;
    }

    private void resize(View view) {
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
                applyZoom();
                break;
            case MotionEvent.ACTION_POINTER_UP:
                int remaining = 1 - event.getActionIndex();
                zoom.liftFinger(event.getX(remaining), event.getY(remaining));
                break;
            case MotionEvent.ACTION_UP:
            case MotionEvent.ACTION_CANCEL:
                zoom.cancel();
                break;
        }
    }

    private void cancelGesture() {
        timer.removeCallbacks(hold);
        gesture.cancel();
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
        applyZoom();
    }

    public void setTrackpad(boolean on) {
        timer.removeCallbacks(hold);
        gesture.setTrackpad(on);
    }

    public void rightClick() {
        gesture.rightClick();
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
