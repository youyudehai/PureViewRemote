package io.pureview.remote;

import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Typeface;
import android.os.Bundle;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.view.accessibility.AccessibilityNodeInfo;
import android.widget.FrameLayout;

/** Optional controls over the movie. Only the seven visible keys own touch targets. */
final class QuickPad extends FrameLayout {
    interface Actions {
        void keyboard();
        void desktop();
        void overview();
        void hide();
        void button(int id, boolean down);
        void wheel(int delta);
        void movePointer(boolean begin, float x, float y);
    }

    private static final int INK = 0xfff1f6ff, MINT = 0xff7df1d3;
    private final MainActivity ui;
    private final Actions actions;
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Key[] shortcuts;
    private final MouseKey primary, secondary;
    private final Wheel wheel;
    private boolean right = true;
    private int leftInset, topInset, rightInset, bottomInset;
    private int railX, railY, itemW, itemH, columns;
    private int keysX, keysY, mouseWidth, wheelWidth, keysH, gap;

    QuickPad(MainActivity ui, Actions actions) {
        super(ui);
        this.ui = ui;
        this.actions = actions;
        setWillNotDraw(false);
        setMotionEventSplittingEnabled(false);
        setClickable(false);
        paint.setStrokeCap(Paint.Cap.ROUND);
        paint.setStrokeJoin(Paint.Join.ROUND);
        paint.setTypeface(Typeface.DEFAULT_BOLD);
        shortcuts = new Key[]{
                new Key("键盘", 0, actions::keyboard),
                new Key("桌面", 1, actions::desktop),
                new Key("任务视图", 2, actions::overview),
                new Key("收起", 3, () -> { releaseButtons(); actions.hide(); })
        };
        for (Key key : shortcuts) addView(key);
        addView(primary = new MouseKey("左键", 0));
        addView(wheel = new Wheel());
        addView(secondary = new MouseKey("右键", 2));
    }

    /** Called by RemoteDeck just before measuring its children. All insets are pixels. */
    void position(boolean right, int left, int top, int end, int bottom) {
        if (this.right == right && leftInset == left && topInset == top
                && rightInset == end && bottomInset == bottom) return;
        this.right = right;
        leftInset = left;
        topInset = top;
        rightInset = end;
        bottomInset = bottom;
        forceLayout();
    }

    private static void measureKey(View key, int width, int height) {
        key.measure(MeasureSpec.makeMeasureSpec(width, MeasureSpec.EXACTLY),
                MeasureSpec.makeMeasureSpec(height, MeasureSpec.EXACTLY));
    }

    @Override protected void onMeasure(int widthSpec, int heightSpec) {
        int width = MeasureSpec.getSize(widthSpec), height = MeasureSpec.getSize(heightSpec);
        setMeasuredDimension(width, height);
        int w = Math.max(0, width - leftInset - rightInset);
        int h = Math.max(0, height - topInset - bottomInset - ui.dp(52));
        gap = Math.min(ui.dp(6), w / 12);
        // Stack the two groups on phones in portrait. In a short landscape window
        // move the mouse keys beside the rail, clear of the reserved settings handle.
        boolean beside = h < ui.dp(282) && w >= ui.dp(268);
        columns = h < ui.dp(174) || (!beside && h < ui.dp(248)) ? 2 : 1;
        if (h < ui.dp(120) && w >= ui.dp(410)) columns = 4;
        int rows = 4 / columns;
        itemW = Math.min(ui.dp(60), w / columns);
        int railW = itemW * columns;
        int available = beside ? w - railW - gap : w;
        int keyW = Math.max(0, Math.min(ui.dp(188), available) - 2 * gap);
        wheelWidth = Math.min(ui.dp(48), keyW / 3);
        mouseWidth = (keyW - wheelWidth) / 2;
        keysH = Math.min(ui.dp(70), beside ? h : h / (rows + 1));
        itemH = Math.max(0, Math.min(ui.dp(54), (beside ? h : h - keysH - gap) / rows));
        railX = right ? width - rightInset - railW : leftInset;
        railY = topInset + ui.dp(52);
        int recess = beside ? railW + gap : 0;
        int rowW = 2 * (mouseWidth + gap) + wheelWidth;
        keysX = right ? width - rightInset - rowW - recess : leftInset + recess;
        keysY = height - bottomInset - keysH;
        for (Key key : shortcuts) measureKey(key, itemW, itemH);
        measureKey(primary, mouseWidth, keysH);
        measureKey(secondary, mouseWidth, keysH);
        measureKey(wheel, wheelWidth, keysH);
    }

    @Override protected void onLayout(boolean changed, int l, int t, int r, int b) {
        if (changed) releaseButtons();
        for (int i = 0; i < shortcuts.length; i++) {
            int x = railX + i % columns * itemW, y = railY + i / columns * itemH;
            shortcuts[i].layout(x, y, x + itemW, y + itemH);
        }
        int x = keysX;
        primary.layout(x, keysY, x + mouseWidth, keysY + keysH);
        x += mouseWidth + gap;
        wheel.layout(x, keysY, x + wheelWidth, keysY + keysH);
        x += wheelWidth + gap;
        secondary.layout(x, keysY, x + mouseWidth, keysY + keysH);
    }

    void releaseButtons() {
        primary.release();
        secondary.release();
        wheel.cancel();
    }

    @Override protected void onDetachedFromWindow() {
        releaseButtons();
        super.onDetachedFromWindow();
    }

    @Override protected void onVisibilityChanged(View changedView, int visibility) {
        super.onVisibilityChanged(changedView, visibility);
        if (visibility != VISIBLE && secondary != null) releaseButtons();
    }

    private void capsule(Canvas canvas, int x, int y, int w, int h, int color) {
        int radius = ui.dp(17);
        paint.setStyle(Paint.Style.FILL);
        paint.setColor(color);
        canvas.drawRoundRect(x, y, x + w, y + h, radius, radius, paint);
        paint.setColor(0x6d93a9dc);
        paint.setStrokeWidth(ui.dp(1));
        paint.setStyle(Paint.Style.STROKE);
        canvas.drawRoundRect(x + 1, y + 1, x + w - 1, y + h - 1, radius, radius, paint);
    }

    @Override protected void onDraw(Canvas c) {
        capsule(c, railX, railY, itemW * columns, itemH * (4 / columns), 0xe610192e);
    }

    private class Key extends View {
        final String text;
        final int icon;

        Key(String text, int icon, Runnable onTap) {
            super(ui);
            this.text = text;
            this.icon = icon;
            setFocusable(true);
            setContentDescription(text);
            if (onTap != null) setOnClickListener(v -> onTap.run());
        }

        @Override public CharSequence getAccessibilityClassName() { return "android.widget.Button"; }

        @Override protected void drawableStateChanged() {
            super.drawableStateChanged();
            invalidate();
        }

        @Override protected void onDraw(Canvas c) {
            int w = getWidth(), h = getHeight();
            boolean active = isPressed() || isFocused();
            if (icon >= 4 || active) capsule(c, 0, 0, w, h, active ? 0xf34c61d8 : 0xe61a2743);
            float unit = Math.min(Math.min(w / 54f, h / 47f), ui.dp(24) / 24f);
            if (unit <= 0) return;
            c.save();
            c.translate(w / 2f, h / 2f);
            c.scale(unit, unit);
            paint.setStrokeWidth(1.8f);
            paint.setColor(INK);
            paint.setStyle(Paint.Style.STROKE);
            c.save();
            c.translate(-12, -19);
            switch (icon) {
                case 0 -> {
                    c.drawRoundRect(1, 4, 23, 20, 3, 3, paint);
                    for (int x = 6; x <= 18; x += 4) {
                        c.drawPoint(x, 9, paint);
                        c.drawPoint(x, 12, paint);
                    }
                    c.drawLine(8, 16, 16, 16, paint);
                }
                case 1 -> {
                    c.drawRoundRect(2, 3, 22, 17, 2, 2, paint);
                    c.drawLine(12, 17, 12, 21, paint);
                    c.drawLine(7, 21, 17, 21, paint);
                    paint.setColor(MINT);
                    c.drawLine(6, 13, 11, 13, paint);
                }
                case 2 -> {
                    c.drawRoundRect(1, 4, 13, 20, 2, 2, paint);
                    c.drawRoundRect(17, 4, 23, 10, 1, 1, paint);
                    paint.setColor(MINT);
                    c.drawRoundRect(17, 14, 23, 20, 1, 1, paint);
                }
                case 3 -> {
                    if (!right) c.scale(-1, 1, 12, 12);
                    c.drawLine(6, 6, 12, 12, paint);
                    c.drawLine(12, 12, 6, 18, paint);
                    paint.setColor(MINT);
                    c.drawLine(18, 5, 18, 19, paint);
                }
                default -> {
                    c.drawRoundRect(4, 1, 20, 23, 7, 7, paint);
                    c.drawLine(4, 11, 20, 11, paint);
                    c.drawLine(12, 2, 12, 11, paint);
                    paint.setColor(MINT);
                    paint.setStyle(Paint.Style.FILL);
                    c.drawCircle(icon == 4 ? 8 : 16, 7, 2.4f, paint);
                }
            }
            c.restore();
            paint.setStyle(Paint.Style.FILL);
            paint.setTextAlign(Paint.Align.CENTER);
            paint.setTextSize(icon >= 4 ? 13 : 11.5f);
            paint.setColor(INK);
            c.drawText(text, 0, 17, paint);
            c.restore();
        }
    }

    private final class MouseKey extends Key {
        final int id;
        boolean held, touchClick;
        int owner = -1, motion = -1;

        MouseKey(String text, int id) {
            super(text, id == 0 ? 4 : 5, null);
            this.id = id;
            setContentDescription("鼠标" + text);
            setOnClickListener(v -> {
                if (!touchClick && !held) {
                    actions.button(id, true);
                    actions.button(id, false);
                }
            });
        }

        void release() {
            if (!held) return;
            held = false;
            owner = motion = -1;
            setPressed(false);
            actions.button(id, false);
        }

        @Override public boolean onTouchEvent(MotionEvent event) {
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN -> {
                    if (!held) {
                        owner = event.getPointerId(0);
                        held = true;
                        setPressed(true);
                        actions.button(id, true);
                    }
                }
                // The overlay owns this entire touch stream, even when another
                // finger lands over the video. Follow IDs, never changing indices.
                case MotionEvent.ACTION_POINTER_DOWN -> {
                    int index = event.getActionIndex();
                    if (held && motion == -1) {
                        motion = event.getPointerId(index);
                        actions.movePointer(true, event.getX(index), event.getY(index));
                    }
                }
                case MotionEvent.ACTION_MOVE -> {
                    if (held && motion != -1) {
                        int index = event.findPointerIndex(motion);
                        if (index >= 0) actions.movePointer(false, event.getX(index), event.getY(index));
                    }
                }
                case MotionEvent.ACTION_CANCEL -> release();
                case MotionEvent.ACTION_POINTER_UP -> {
                    int id = event.getPointerId(event.getActionIndex());
                    if (id == owner) release();
                    else if (id == motion) motion = -1;
                }
                case MotionEvent.ACTION_UP -> {
                    if (!held) return true;
                    release();
                    touchClick = true;
                    try { performClick(); } finally { touchClick = false; }
                }
            }
            return true;
        }
    }

    private final class Wheel extends View {
        private final int slop = ViewConfiguration.get(ui).getScaledTouchSlop();
        private float start, previous;
        private boolean touching, dragging;
        private int tap = 120;

        Wheel() {
            super(ui);
            setContentDescription("滚轮");
            setFocusable(true);
            setOnClickListener(v -> actions.wheel(tap));
        }

        @Override public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
            super.onInitializeAccessibilityNodeInfo(info);
            info.setScrollable(true);
            info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_FORWARD);
            info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_BACKWARD);
        }

        @Override public boolean performAccessibilityAction(int action, Bundle args) {
            if (action == AccessibilityNodeInfo.ACTION_SCROLL_FORWARD || action == AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD) {
                actions.wheel(action == AccessibilityNodeInfo.ACTION_SCROLL_FORWARD ? -120 : 120);
                return true;
            }
            return super.performAccessibilityAction(action, args);
        }

        void cancel() {
            touching = dragging = false;
            setPressed(false);
            invalidate();
        }

        @Override public boolean onTouchEvent(MotionEvent event) {
            float y = event.getY();
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN -> {
                    touching = true;
                    dragging = false;
                    start = previous = y;
                    setPressed(true);
                    invalidate();
                }
                case MotionEvent.ACTION_MOVE -> {
                    if (!touching) return true;
                    if (Math.abs(y - start) > slop) dragging = true;
                    int step = ui.dp(18);
                    int ticks = (int) ((previous - y) / step);
                    if (ticks != 0) {
                        dragging = true;
                        previous -= ticks * step;
                        for (int n = 0; n < Math.min(8, Math.abs(ticks)); n++)
                            actions.wheel(ticks > 0 ? 120 : -120);
                    }
                }
                case MotionEvent.ACTION_UP -> {
                    if (touching && !dragging) {
                        tap = start < getHeight() / 2f ? 120 : -120;
                        try { performClick(); } finally { tap = 120; }
                    }
                    cancel();
                }
                case MotionEvent.ACTION_CANCEL, MotionEvent.ACTION_POINTER_UP -> cancel();
            }
            return true;
        }

        @Override protected void onDraw(Canvas c) {
            int w = getWidth(), h = getHeight();
            capsule(c, 0, 0, w, h, touching || isFocused() ? 0xf34c61d8 : 0xe610192e);
            float x = w / 2f, u = Math.min(w / 42f, h / 60f);
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(2*u);
            paint.setColor(INK);
            for (int sign : new int[]{-1, 1}) {
                float y = h / 2f + sign * 18*u;
                c.drawLine(x - 5*u, y, x, y + sign*4*u, paint);
                c.drawLine(x, y + sign*4*u, x + 5*u, y, paint);
            }
            paint.setColor(MINT);
            for (int i = -1; i <= 1; i++)
                c.drawLine(x - 7*u, h / 2f + i*4*u, x + 7*u, h / 2f + i*4*u, paint);
        }
    }
}
