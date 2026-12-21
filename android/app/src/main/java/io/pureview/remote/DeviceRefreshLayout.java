package io.pureview.remote;

import android.view.Gravity;
import android.view.MotionEvent;
import android.view.ViewConfiguration;
import android.widget.FrameLayout;
import android.widget.ListView;
import android.widget.TextView;

import static io.pureview.remote.MainActivity.FILL;

/** Let the list handle taps and normal scrolling. Only intercept a deliberate downward pull. */
final class DeviceRefreshLayout extends FrameLayout {
    private final ListView list;
    private final TextView hint;
    private final RefreshGesture gesture;
    private final Runnable refresh;
    private final int height;
    private boolean enabled, captured;

    DeviceRefreshLayout(MainActivity ui, ListView list, Runnable refresh) {
        super(ui);
        this.list = list;
        this.refresh = refresh;
        height = ui.dp(48);
        gesture = new RefreshGesture(ViewConfiguration.get(ui).getScaledTouchSlop(), ui.dp(72));
        hint = ui.label("", 14, ui.theme().accent, true);
        hint.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        hint.setGravity(Gravity.CENTER);
        hint.setVisibility(INVISIBLE);
        addView(hint, FILL, height);
        addView(list, FILL, FILL);
    }

    void refreshable(boolean value) {
        enabled = value;
        if (!value) reset();
    }

    private void reset() {
        gesture.cancel();
        captured = false;
        list.setTranslationY(0);
        hint.setVisibility(INVISIBLE);
    }

    private boolean move(MotionEvent event) {
        if (!enabled || event.getPointerCount() != 1 || list.canScrollVertically(-1)) {
            reset();
            return false;
        }
        if (!gesture.move(event.getX(), event.getY())) {
            if (captured) reset();
            return false;
        }
        String text = gesture.ready() ? "松开刷新" : "下拉刷新";
        if (!text.contentEquals(hint.getText())) hint.setText(text);
        float dy = height * Math.min(1.4f, gesture.progress());
        list.setTranslationY(dy);
        hint.setTranslationY(dy - height);
        hint.setVisibility(VISIBLE);
        captured = true;
        return true;
    }

    @Override public boolean onInterceptTouchEvent(MotionEvent event) {
        switch (event.getActionMasked()) {
            case MotionEvent.ACTION_DOWN -> {
                reset();
                gesture.begin(event.getX(), event.getY(), enabled && !list.canScrollVertically(-1));
            }
            case MotionEvent.ACTION_MOVE -> { return move(event); }
            default -> reset();
        }
        return false;
    }

    @Override public boolean onTouchEvent(MotionEvent event) {
        switch (event.getActionMasked()) {
            case MotionEvent.ACTION_DOWN -> { return enabled; }
            case MotionEvent.ACTION_MOVE -> move(event);
            case MotionEvent.ACTION_UP -> {
                boolean fire = captured && enabled && !list.canScrollVertically(-1)
                        && gesture.finish(event.getX(), event.getY());
                reset();
                if (fire) refresh.run();
            }
            default -> reset();
        }
        return true;
    }

    @Override protected void onDetachedFromWindow() {
        reset();
        super.onDetachedFromWindow();
    }
}
