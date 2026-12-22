package io.pureview.remote;

import android.content.Context;
import android.content.SharedPreferences;
import android.content.res.ColorStateList;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.os.Bundle;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.view.accessibility.AccessibilityNodeInfo;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.TextView;

import static io.pureview.remote.PadLayout.Box;
import static io.pureview.remote.RemoteDeck.COBALT;
import static io.pureview.remote.RemoteDeck.SKY;

/** Pinned shortcuts and optional mouse controls. Only visible keys own touch targets. */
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
    private final GradientDrawable rail;
    private final Key[] shortcuts;
    private final MouseKey primary, secondary;
    private final Wheel wheel;
    private boolean right = true, mouse = true;
    private int leftInset, topInset, rightInset, bottomInset;
    private int railX, railY, itemW, itemH, columns;

    private final PadLayout saved = new PadLayout();
    private final View[] controls;
    private PadLayout draft;
    private Box[] defaults, placed;
    private Box tray;
    private int width, height, selected, moving = -1;
    private boolean opposite, binding, modified;
    private ScrollView editor;
    private TextView heading, sizeLabel, alphaLabel;
    private SeekBar sizeSlider, alphaSlider;
    private Runnable onSaved, onCancelled;
    private int owner = -1;
    private float downX, downY, centerX, centerY;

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
        rail = new GradientDrawable(GradientDrawable.Orientation.TL_BR,
                new int[]{0xf21d3356, 0xed101f3b, 0xeb0d192f});
        rail.setCornerRadius(ui.dp(18));
        rail.setStroke(ui.dp(1), 0x738eabe0);
        shortcuts = new Key[]{
                new Key("键盘", R.drawable.pad_keyboard, actions::keyboard),
                new Key("桌面", R.drawable.pad_desktop, actions::desktop),
                new Key("任务视图", R.drawable.pad_overview, actions::overview),
                new Key("收起", R.drawable.pad_hide, () -> { releaseButtons(); actions.hide(); })
        };
        for (Key key : shortcuts) addView(key);
        addView(primary = new MouseKey("左键", 0));
        addView(wheel = new Wheel());
        addView(secondary = new MouseKey("右键", 2));
        controls = new View[]{primary, wheel, secondary};
        readLayout();
    }

    void showMouse(boolean on) {
        if (mouse == on) return;
        mouse = on;
        if (!on) releaseButtons();
        updateMouseVisibility();
    }

    private void updateMouseVisibility() {
        // GONE also removes these targets from hit testing and accessibility traversal.
        for (View control : controls) control.setVisibility(mouse || editing() ? VISIBLE : GONE);
    }

    /** Called by RemoteDeck just before measuring its children. All insets are pixels. */
    void position(boolean right, int left, int top, int end, int bottom) {
        if (this.right == right && leftInset == left && topInset == top
                && rightInset == end && bottomInset == bottom) return;
        if (this.right != right) shortcuts[3].invalidate();
        this.right = right;
        leftInset = left;
        topInset = top;
        rightInset = end;
        bottomInset = bottom;
        forceLayout();
        invalidate();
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
        int gap = Math.min(ui.dp(6), w / 12);
        // Stack the two groups on phones in portrait. In a short landscape window
        // move the mouse keys beside the rail, clear of the reserved settings handle.
        boolean withMouse = mouse || editing();
        boolean beside = withMouse && h < ui.dp(282) && w >= ui.dp(268);
        boolean stacked = withMouse && !beside;
        columns = h < ui.dp(stacked ? 248 : 192) ? 2 : 1;
        if (h < ui.dp(96) && w >= ui.dp(withMouse ? 410 : 208)) columns = 4;
        int rows = 4 / columns;
        itemW = Math.min(ui.dp(52), w / columns);
        int railW = itemW * columns;
        int keysH = !withMouse ? 0 : Math.min(ui.dp(70), beside ? h : h / (rows + 1));
        itemH = Math.max(0, Math.min(ui.dp(51), (stacked ? h - keysH - gap : h) / rows));
        railX = right ? width - rightInset - railW : leftInset;
        railY = topInset + ui.dp(52);
        for (Key key : shortcuts) measureKey(key, itemW, itemH);
        if (!withMouse) return;

        int available = beside ? w - railW - gap : w;
        int keyW = Math.max(0, Math.min(ui.dp(188), available) - 2 * gap);
        int wheelWidth = Math.min(ui.dp(48), keyW / 3);
        int mouseWidth = (keyW - wheelWidth) / 2;
        int recess = beside ? railW + gap : 0;
        int rowW = 2 * (mouseWidth + gap) + wheelWidth;
        int keysX = right ? width - rightInset - rowW - recess : leftInset + recess;
        int keysY = height - bottomInset - keysH;
        this.width = w;
        this.height = Math.max(0, height - topInset - bottomInset);
        tray = new Box(railX - leftInset, 0, railW, ui.dp(52) + itemH * rows);
        int x = keysX - leftInset, y = keysY - topInset;
        defaults = new Box[]{new Box(x, y, mouseWidth, keysH),
                new Box(x + mouseWidth + gap, y, wheelWidth, keysH),
                new Box(x + mouseWidth + wheelWidth + 2 * gap, y, mouseWidth, keysH)};
        PadLayout profile = editing() ? draft : saved;
        placed = profile.place(w, this.height, tray, defaults, ui.dp(4), moving);
        for (int i = 0; i < controls.length; i++) {
            measureKey(controls[i], placed[i].w, placed[i].h);
            controls[i].setAlpha(profile.opacity[i] / 100f);
        }
        if (editing()) {
            editor.measure(MeasureSpec.makeMeasureSpec(Math.min(w, ui.dp(276)), MeasureSpec.EXACTLY),
                    MeasureSpec.makeMeasureSpec(Math.min(this.height, ui.dp(238)), MeasureSpec.AT_MOST));
        }
    }

    @Override protected void onLayout(boolean changed, int l, int t, int r, int b) {
        if (changed) releaseButtons();
        rail.setBounds(railX, railY, railX + columns * itemW, railY + itemH * (4 / columns));
        for (int i = 0; i < shortcuts.length; i++) {
            int x = railX + i % columns * itemW, y = railY + i / columns * itemH;
            shortcuts[i].layout(x, y, x + itemW, y + itemH);
        }
        if (!mouse && !editing()) return;
        for (int i = 0; i < controls.length; i++) {
            Box box = placed[i];
            int x = leftInset + box.x, y = topInset + box.y;
            controls[i].layout(x, y, x + box.w, y + box.h);
        }
        if (editing()) {
            int w = editor.getMeasuredWidth(), h = editor.getMeasuredHeight();
            boolean wide = width >= height;
            int x = leftInset + (wide ? (opposite ? width - w : 0) : (width - w) / 2);
            int y = topInset + (opposite ? height - h : 0);
            editor.layout(x, y, x + w, y + h);
        }
    }

    void releaseButtons() {
        owner = -1;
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

    private static SharedPreferences preferences(Context context) {
        return context.getSharedPreferences("remote_pad_layout", Context.MODE_PRIVATE);
    }

    static void resetLayout(Context ui) {
        preferences(ui).edit().clear().apply();
    }

    private void readLayout() {
        SharedPreferences p = preferences(ui);
        try {
            for (int i = 0; i < PadLayout.COUNT; i++) {
                float x = p.getFloat("x" + i, -1), y = p.getFloat("y" + i, -1);
                if (x >= 0 && x <= 1 && y >= 0 && y <= 1) {
                    saved.x[i] = x;
                    saved.y[i] = y;
                }
                saved.size[i] = Math.max(PadLayout.MIN_SIZE,
                        Math.min(PadLayout.MAX_SIZE, p.getInt("size" + i, 100)));
                saved.opacity[i] = Math.max(PadLayout.MIN_ALPHA,
                        Math.min(100, p.getInt("opacity" + i, 100)));
            }
        } catch (ClassCastException malformed) {
            saved.copy(new PadLayout());
        }
    }

    private void writeLayout() {
        SharedPreferences.Editor p = preferences(ui).edit();
        for (int i = 0; i < PadLayout.COUNT; i++) {
            p.putFloat("x" + i, saved.x[i]).putFloat("y" + i, saved.y[i])
                    .putInt("size" + i, saved.size[i]).putInt("opacity" + i, saved.opacity[i]);
        }
        p.apply();
    }

    boolean editing() { return draft != null; }

    void beginEdit(Runnable onSaved, Runnable onCancelled) {
        if (editing()) return;
        releaseButtons();
        this.onSaved = onSaved;
        this.onCancelled = onCancelled;
        draft = new PadLayout();
        draft.copy(saved);
        updateMouseVisibility();
        moving = -1;
        modified = false;
        opposite = false;
        setClickable(true);
        for (Key item : shortcuts) item.setVisibility(GONE);
        editor = new ScrollView(ui);
        editor.setBackground(RemoteDeck.surface(ui));
        LinearLayout body = ui.stack(true);
        body.setPadding(ui.dp(14), ui.dp(6), ui.dp(14), ui.dp(12));
        editor.addView(body);
        LinearLayout header = ui.stack(false);
        heading = ui.label("", 17, INK, true);
        ui.share(header, heading);
        header.addView(action("换边", 0x332c61e5, () -> {
            opposite = !opposite;
            requestLayout();
        }));
        ui.add(body, header, 0);
        ui.add(body, ui.label("拖动换位置，点选后调整样式", 12, 0xffb5c6e7, false), 3);
        sizeSlider = slider(body, "大小", PadLayout.MIN_SIZE, PadLayout.MAX_SIZE);
        alphaSlider = slider(body, "不透明度", PadLayout.MIN_ALPHA, 100);
        LinearLayout footer = ui.stack(false);
        ui.share(footer, action("恢复默认", 0, () -> {
            draft = new PadLayout();
            moving = -1;
            modified = false;
            select(0);
            requestLayout();
        }));
        ui.share(footer, action("取消", 0xff233353, this::cancelEdit));
        ui.share(footer, action("保存", COBALT, () -> finishEdit(true)));
        ui.add(body, footer, 6);
        addView(editor);
        select(0);
        invalidate();
    }

    private TextView action(String label, int color, Runnable click) {
        View current = editor;
        TextView key = ui.button(label, color, INK, () -> {
            if (editing() && current == editor) click.run();
        });
        key.setMinHeight(ui.dp(40));
        key.setMinWidth(ui.dp(48));
        if (color == 0) key.setTextColor(SKY);
        key.setPadding(ui.dp(3), 0, ui.dp(3), 0);
        key.setTextSize(13);
        return key;
    }

    private SeekBar slider(LinearLayout body, String title, int min, int max) {
        LinearLayout row = ui.stack(false);
        TextView caption = ui.label(title, 13, 0xffcad8ef, false);
        row.addView(caption, ui.dp(56), MainActivity.WRAP);
        SeekBar bar = new SeekBar(ui);
        bar.setMin(min);
        bar.setMax(max);
        bar.setContentDescription(title);
        bar.setThumbTintList(ColorStateList.valueOf(INK));
        bar.setProgressTintList(ColorStateList.valueOf(SKY));
        bar.setProgressBackgroundTintList(ColorStateList.valueOf(0xff354e75));
        ui.share(row, bar);
        // ProgressBar measures its own track height on several Android versions.
        // Give each slider a separate finger-sized target even when the track is thin.
        bar.getLayoutParams().height = ui.dp(42);
        TextView value = ui.label("", 13, SKY, true);
        value.setFontFeatureSettings("tnum");
        value.setGravity(android.view.Gravity.END);
        row.addView(value, ui.dp(41), MainActivity.WRAP);
        if (min == PadLayout.MIN_SIZE) sizeLabel = value;
        else alphaLabel = value;
        ui.add(body, row, 2);
        bar.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override public void onStartTrackingTouch(SeekBar s) {}
            @Override public void onStopTrackingTouch(SeekBar s) {}
            @Override public void onProgressChanged(SeekBar s, int value, boolean fromUser) {
                if (binding || !editing() || (s != sizeSlider && s != alphaSlider)) return;
                if (s == sizeSlider) {
                    rememberPositions();
                    draft.size[selected] = value;
                } else draft.opacity[selected] = value;
                values();
                requestLayout();
                invalidate();
            }
        });
        return bar;
    }

    private void select(int index) {
        selected = index;
        heading.setText("布局 · " + (index == 0 ? "左键" : index == 1 ? "滚轮" : "右键"));
        binding = true;
        sizeSlider.setProgress(draft.size[index]);
        alphaSlider.setProgress(draft.opacity[index]);
        binding = false;
        values();
        invalidate();
    }

    private void values() {
        sizeLabel.setText(draft.size[selected] + "%");
        alphaLabel.setText(draft.opacity[selected] + "%");
    }

    private void rememberPositions() {
        if (!modified || moving != selected) draft.remember(placed, width, height);
        modified = true;
        moving = selected;
    }

    private boolean drag(int index, MotionEvent e) {
        switch (e.getActionMasked()) {
            case MotionEvent.ACTION_DOWN -> {
                select(index);
                owner = e.getPointerId(0);
                downX = e.getX() + controls[index].getX();
                downY = e.getY() + controls[index].getY();
                Box box = placed[index];
                centerX = box.x + box.w / 2f;
                centerY = box.y + box.h / 2f;
            }
            case MotionEvent.ACTION_MOVE, MotionEvent.ACTION_UP -> {
                if (owner != e.getPointerId(0)) return true;
                float dx = e.getX() + controls[index].getX() - downX, dy = e.getY() + controls[index].getY() - downY;
                if (Math.abs(dx) + Math.abs(dy) > ui.dp(2)) {
                    rememberPositions();
                    draft.move(index, centerX + dx, centerY + dy, width, height);
                    requestLayout();
                    invalidate();
                }
                if (e.getActionMasked() == MotionEvent.ACTION_UP) owner = -1;
            }
            case MotionEvent.ACTION_POINTER_DOWN, MotionEvent.ACTION_CANCEL -> owner = -1;
        }
        return true;
    }

    void cancelEdit() { finishEdit(false); }

    private void finishEdit(boolean save) {
        if (!editing()) return;
        releaseButtons();
        if (save) {
            // A drag can end in the same frame as Save. Resolve its final position
            // from the draft, even if Android hasn't run the pending layout yet.
            if (modified && defaults != null && width > 0 && height > 0) {
                Box[] finalBoxes = draft.place(width, height, tray, defaults, ui.dp(4), moving);
                draft.remember(finalBoxes, width, height);
            }
            saved.copy(draft);
            writeLayout();
        }
        Runnable callback = save ? onSaved : onCancelled;
        onSaved = onCancelled = null;
        draft = null;
        updateMouseVisibility();
        moving = -1;
        removeView(editor);
        editor = null;
        heading = sizeLabel = alphaLabel = null;
        sizeSlider = alphaSlider = null;
        setClickable(false);
        for (Key item : shortcuts) item.setVisibility(VISIBLE);
        requestLayout();
        invalidate();
        if (callback != null) callback.run();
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
        if (!editing()) {
            rail.draw(c);
            if (columns == 1) {
                paint.setStyle(Paint.Style.STROKE);
                paint.setStrokeWidth(ui.dp(1));
                paint.setColor(0x3f97b5e7);
                float y = railY + itemH * 3;
                c.drawLine(railX + itemW * .24f, y, railX + itemW * .76f, y, paint);
            }
            return;
        }
        c.drawColor(0x59040b19);
        if (tray == null || placed == null) return;
        capsule(c, leftInset + tray.x, topInset, tray.w, tray.h, 0x55253553);
        if (tray.w >= ui.dp(52) && tray.h >= ui.dp(44)) {
            paint.setStyle(Paint.Style.FILL);
            paint.setTextAlign(Paint.Align.CENTER);
            paint.setTextSize(ui.dp(11));
            paint.setColor(0xd6e5edff);
            c.drawText("侧栏预留", leftInset + tray.x + tray.w / 2f, topInset + tray.h / 2f, paint);
        }
        Box b = placed[selected];
        int x = leftInset + b.x, y = topInset + b.y;
        paint.setColor(MINT);
        paint.setStyle(Paint.Style.STROKE);
        paint.setStrokeWidth(ui.dp(2));
        int gap = ui.dp(2);
        c.drawRoundRect(x - gap, y - gap, x + b.w + gap, y + b.h + gap, ui.dp(19), ui.dp(19), paint);
    }

    private class Key extends View {
        final int icon;
        private final String text;
        private final Drawable glyph;
        private float unit;

        Key(String text, int icon, Runnable onTap) {
            super(ui);
            this.text = text;
            this.icon = icon;
            glyph = ui.getDrawable(icon).mutate();
            setFocusable(true);
            setContentDescription(text);
            if (onTap != null) setOnClickListener(v -> { if (!editing()) onTap.run(); });
        }

        @Override public CharSequence getAccessibilityClassName() { return "android.widget.Button"; }

        @Override protected void drawableStateChanged() {
            super.drawableStateChanged();
            invalidate();
        }

        boolean mirrorIcon() { return icon == R.drawable.pad_hide && !right; }

        @Override protected void onSizeChanged(int w, int h, int oldW, int oldH) {
            boolean button = icon == R.drawable.pad_mouse;
            unit = button ? Math.min(w / 64f, h / 70f)
                    : Math.min(Math.min(w / 50f, h / 49f), getResources().getDisplayMetrics().density);
            int size = Math.round((button ? 29 : 22) * unit);
            int x = (w - size) / 2;
            int y = Math.round((h - size) / 2f - (button ? 8.5f : 7f) * unit);
            glyph.setBounds(x, y, x + size, y + size);
        }

        @Override protected void onDraw(Canvas c) {
            if (unit <= 0) return;
            int w = getWidth(), h = getHeight();
            boolean active = isPressed() || isFocused();
            boolean button = icon == R.drawable.pad_mouse;
            if (button) {
                capsule(c, 0, 0, w, h, active ? COBALT : 0xdf162c4e);
            } else if (icon == R.drawable.pad_keyboard || active) {
                float inset = 4 * unit, radius = 13 * unit;
                paint.setStyle(Paint.Style.FILL);
                paint.setColor(active ? 0xff2444b6 : COBALT);
                c.drawRoundRect(inset, inset, w - inset, h - inset, radius, radius, paint);
            }

            c.save();
            if (mirrorIcon()) c.scale(-1f, 1f, w / 2f, h / 2f);
            glyph.draw(c);
            c.restore();
            paint.setStyle(Paint.Style.FILL);
            paint.setTextAlign(Paint.Align.CENTER);
            paint.setTextSize((button ? 13f : 10.5f) * unit);
            paint.setColor(!active && icon == R.drawable.pad_hide ? 0xffb9cbea : INK);
            c.drawText(text, w / 2f, h / 2f + (button ? 20 : 15.5f) * unit, paint);
        }
    }

    private final class MouseKey extends Key {
        final int id;
        boolean held, touchClick;
        int owner = -1, motion = -1;

        MouseKey(String text, int id) {
            super(text, R.drawable.pad_mouse, null);
            this.id = id;
            setContentDescription("鼠标" + text);
            setOnClickListener(v -> {
                if (editing()) { select(id); return; }
                if (!touchClick && !held) {
                    actions.button(id, true);
                    actions.button(id, false);
                }
            });
        }

        @Override boolean mirrorIcon() { return id == 2; }

        void release() {
            if (!held) return;
            held = false;
            owner = motion = -1;
            setPressed(false);
            actions.button(id, false);
        }

        @Override public boolean onTouchEvent(MotionEvent event) {
            if (editing()) return drag(id, event);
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
        private final Drawable glyph = ui.getDrawable(R.drawable.pad_wheel).mutate();
        private final int slop = ViewConfiguration.get(ui).getScaledTouchSlop();
        private float start, previous;
        private boolean touching, dragging;
        private int tap = 120;

        Wheel() {
            super(ui);
            setContentDescription("滚轮");
            setFocusable(true);
            setOnClickListener(v -> {
                if (editing()) select(1);
                else actions.wheel(tap);
            });
        }

        @Override public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
            super.onInitializeAccessibilityNodeInfo(info);
            if (editing()) return;
            info.setScrollable(true);
            info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_FORWARD);
            info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_SCROLL_BACKWARD);
        }

        @Override public boolean performAccessibilityAction(int action, Bundle args) {
            if (action == AccessibilityNodeInfo.ACTION_SCROLL_FORWARD || action == AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD) {
                if (editing()) return false;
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
            if (editing()) return drag(1, event);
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

        @Override protected void onSizeChanged(int w, int h, int oldW, int oldH) {
            float unit = Math.min(w / 48f, h / 70f);
            int halfW = Math.round(12 * unit), halfH = Math.round(25 * unit);
            glyph.setBounds(w / 2 - halfW, h / 2 - halfH, w / 2 + halfW, h / 2 + halfH);
        }

        @Override protected void onDraw(Canvas c) {
            capsule(c, 0, 0, getWidth(), getHeight(), touching || isFocused() ? COBALT : 0xe110203c);
            glyph.draw(c);
        }
    }
}
