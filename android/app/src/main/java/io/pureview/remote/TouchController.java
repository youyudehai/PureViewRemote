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
        if (action != MotionEvent.ACTION_MOVE) timer.removeCallbacks(hold);
        switch (action) {
            case MotionEvent.ACTION_DOWN:
                if (view.getWidth() < 1 || view.getHeight() < 1) return false;
                gesture.begin(event.getX(), event.getY(), view.getWidth(), view.getHeight(),
                        ViewConfiguration.get(view.getContext()).getScaledTouchSlop(),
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

    private static float midpointY(MotionEvent e) {
        return (e.getY(0) + e.getY(1)) / 2f;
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
        timer.removeCallbacks(hold);
        gesture.cancel();
        listener.sendJson(InputPackets.releaseAll());
    }
}
