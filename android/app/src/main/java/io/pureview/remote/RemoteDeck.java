package io.pureview.remote;

import android.content.res.ColorStateList;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.InsetDrawable;
import android.graphics.drawable.RippleDrawable;
import android.os.Build;
import android.text.Layout;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.view.WindowInsets;
import android.widget.FrameLayout;
import android.widget.ImageButton;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.ArrayList;

import static io.pureview.remote.MainActivity.*;

/** In-app overlay only. Outside the handle, a closed deck never consumes desktop touches. */
final class RemoteDeck extends FrameLayout {
    static final int COBALT = 0xff315be9, SKY = 0xff8dabff, INK = 0xff101d38;
    private static final int KEY = 0xff1e3252, TRACK = 0xff09152b;
    private final MainActivity ui;
    private final DockAnchor anchor = new DockAnchor();
    private final Handle handle;
    private final LinearLayout panel, tools;
    private final LinearLayout tabs;
    private final FrameLayout pageHost;
    private final ArrayList<LinearLayout> pages = new ArrayList<>();
    private LinearLayout page;
    private final ScrollView scroll;
    private final Runnable onOpen;
    private final int panelWidth;
    private final ArrayList<TextView> labels = new ArrayList<>();
    final TextView summary;
    private final TextView transfer;
    private int safeLeft, safeTop, safeRight, safeBottom;
    private boolean expanded, shortcuts, rotated;
    private WindowInsets physicalInsets;
    private QuickPad quickPad;

    RemoteDeck(MainActivity ui, Runnable onOpen, Runnable disconnect, Runnable openFiles) {
        super(ui);
        this.ui = ui;
        SessionPreferences.loadAnchor(ui, anchor);
        this.onOpen = onOpen;
        panelWidth = ui.dp(368);
        setMotionEventSplittingEnabled(false);
        handle = new Handle();
        addView(handle, ui.dp(48), ui.dp(48));
        panel = ui.stack(true);
        panel.setClickable(true);
        panel.setPadding(ui.dp(14), ui.dp(6), ui.dp(14), ui.dp(12));
        panel.setElevation(ui.dp(12));
        panel.setBackground(surface(ui));
        panel.setVisibility(GONE);
        addView(panel, new LayoutParams(panelWidth, WRAP, Gravity.RIGHT | Gravity.CENTER_VERTICAL));

        LinearLayout header = ui.stack(false);
        TextView name = ui.label("远程控制", 16, WHITE, true);
        name.setSingleLine(true);
        name.setEllipsize(android.text.TextUtils.TruncateAt.END);
        name.setCompoundDrawablesRelative(icon(R.drawable.home_devices, 21, MINT), null, null, null);
        name.setCompoundDrawablePadding(ui.dp(8));
        name.setPadding(ui.dp(5), 0, 0, 0);
        ui.share(header, name);
        transfer = ui.button("文件传输", COBALT, WHITE, () -> {
            if (dismiss()) openFiles.run();
        });
        transfer.setCompoundDrawablesRelative(icon(R.drawable.remote_files, 16, WHITE), null, null, null);
        transfer.setCompoundDrawablePadding(ui.dp(4));
        transfer.setTextSize(14);
        transfer.setMinHeight(ui.dp(40));
        transfer.setVisibility(GONE);
        LinearLayout.LayoutParams action = new LinearLayout.LayoutParams(WRAP, WRAP);
        action.rightMargin = ui.dp(6);
        header.addView(transfer, action);
        TextView end = ui.button("断开", 0xff42283f, 0xffffb4bf, disconnect);
        end.setCompoundDrawablesRelative(icon(R.drawable.remote_disconnect, 16, 0xffffb4bf), null, null, null);
        end.setCompoundDrawablePadding(ui.dp(5));
        end.setTextSize(14);
        end.setMinHeight(ui.dp(40));
        header.addView(end);
        ImageButton close = new ImageButton(ui);
        close.setImageDrawable(icon(R.drawable.remote_close, 24, FADED));
        close.setBackground(new RippleDrawable(ColorStateList.valueOf(0x33ffffff), ui.shape(0, 14), null));
        close.setOnClickListener(v -> dismiss());
        close.setContentDescription("收起面板");
        header.addView(close, ui.dp(48), ui.dp(48));
        ui.add(panel, header, 0);
        scroll = new ScrollView(ui);
        scroll.setScrollbarFadingEnabled(false);
        scroll.setScrollBarSize(ui.dp(2));
        LinearLayout body = ui.stack(true);
        scroll.addView(body, FILL, WRAP);
        ui.add(panel, scroll, 0);
        summary = ui.label("", 12, 0xffc5d9fa, false);
        summary.setIncludeFontPadding(false);
        summary.setPadding(ui.dp(5), ui.dp(2), ui.dp(5), ui.dp(3));
        summary.setFontFeatureSettings("tnum");
        ui.add(body, summary, 0);
        tools = ui.stack(true);
        tools.setVisibility(GONE);
        ui.add(body, tools, 0);
        tabs = ui.stack(false);
        tabs.setBackground(ui.shape(TRACK, 15));
        tabs.setBaselineAligned(false);
        ui.add(tools, tabs, 6);
        pageHost = new FrameLayout(ui);
        ui.add(tools, pageHost, 1);

        setOnClickListener(v -> dismiss());
        setClickable(false);
        setFocusable(false);
        setOnApplyWindowInsetsListener((view, insets) -> {
            physicalInsets = insets;
            applyInsets(insets);
            return insets;
        });
        bounds(0, 0, 0, 0);
    }

    static GradientDrawable surface(MainActivity ui) {
        GradientDrawable shade = new GradientDrawable(GradientDrawable.Orientation.TL_BR,
                new int[]{0xff1a3260, INK, 0xff0b162b});
        shade.setCornerRadius(ui.dp(22));
        shade.setStroke(ui.dp(1), 0xff3a5278);
        return shade;
    }

    private Drawable icon(int id, int size, int color) {
        Drawable glyph = ui.icon(id, color);
        glyph.setBounds(0, 0, ui.dp(size), ui.dp(size));
        return glyph;
    }

    void installPad(QuickPad.Actions actions) {
        quickPad = new QuickPad(ui, actions);
        quickPad.setVisibility(GONE);
        addView(quickPad, 0, new LayoutParams(FILL, FILL));
    }

    void releaseButtons() {
        if (quickPad != null) quickPad.releaseButtons();
    }

    void showPad(boolean mouse, boolean pinned) {
        shortcuts = mouse || pinned;
        quickPad.showMouse(mouse);
        if (!mouse) releaseButtons();
        redrawPad();
        requestLayout();
    }

    boolean editing() { return quickPad != null && quickPad.editing(); }

    void cancelEdit() {
        if (editing()) quickPad.cancelEdit();
    }

    void editLayout(Runnable saved, Runnable cancelled) {
        handle.setVisibility(INVISIBLE);
        quickPad.beginEdit(() -> {
            handle.setVisibility(VISIBLE);
            saved.run();
        }, () -> {
            handle.setVisibility(VISIBLE);
            cancelled.run();
        });
    }

    private void redrawPad() {
        if (quickPad != null) quickPad.setVisibility(shortcuts && !expanded ? VISIBLE : GONE);
    }

    void rotated(boolean next) {
        if (rotated == next) return;
        rotated = next;
        if (physicalInsets != null) applyInsets(physicalInsets);
    }

    private void applyInsets(WindowInsets insets) {
        if (Build.VERSION.SDK_INT >= 30) {
            android.graphics.Insets safe = insets.getInsets(WindowInsets.Type.displayCutout()
                    | WindowInsets.Type.systemGestures() | WindowInsets.Type.captionBar());
            bounds(safe.left, safe.top, safe.right, safe.bottom);
        } else if (Build.VERSION.SDK_INT >= 28) {
            android.view.DisplayCutout cutout = insets.getDisplayCutout();
            int l = cutout == null ? 0 : cutout.getSafeInsetLeft();
            int t = cutout == null ? 0 : cutout.getSafeInsetTop();
            int r = cutout == null ? 0 : cutout.getSafeInsetRight();
            int b = cutout == null ? 0 : cutout.getSafeInsetBottom();
            if (Build.VERSION.SDK_INT == 29) {
                android.graphics.Insets gestures = insets.getSystemGestureInsets();
                l = Math.max(l, gestures.left);
                t = Math.max(t, gestures.top);
                r = Math.max(r, gestures.right);
                b = Math.max(b, gestures.bottom);
            }
            bounds(l, t, r, b);
        }
    }

    private void bounds(int left, int top, int right, int bottom) {
        if (rotated) {
            // The physical top edge is the logical left in our clockwise stage.
            int physicalLeft = left;
            left = top;
            top = right;
            right = bottom;
            bottom = physicalLeft;
        }
        int gap = ui.dp(6);
        left = Math.max(gap, left);
        right = Math.max(gap, right);
        top = Math.max(gap, top);
        bottom = Math.max(gap, bottom);
        if (left == safeLeft && right == safeRight && top == safeTop && bottom == safeBottom) return;
        safeLeft = left;
        safeRight = right;
        safeTop = top;
        safeBottom = bottom;
        requestLayout();
    }

    @Override protected void onMeasure(int w, int h) {
        LayoutParams p = (LayoutParams) panel.getLayoutParams();
        p.width = Math.max(0, Math.min(panelWidth, MeasureSpec.getSize(w) - safeLeft - safeRight));
        p.setMargins(safeLeft, safeTop, safeRight, safeBottom);
        p.gravity = (anchor.right() ? Gravity.RIGHT : Gravity.LEFT) | Gravity.CENTER_VERTICAL;
        // Keep the shortcuts within reach on a landscape phone. The body still
        // scrolls on shorter windows and when the user increases the font scale.
        int caption = MeasureSpec.getSize(h) - safeTop - safeBottom < ui.dp(480) ? GONE : VISIBLE;
        for (TextView label : labels) label.setVisibility(caption);
        if (quickPad != null && shortcuts)
            quickPad.position(anchor.right(), safeLeft, safeTop, safeRight, safeBottom);
        super.onMeasure(w, h);
    }

    @Override protected void onLayout(boolean changed, int l, int t, int r, int b) {
        super.onLayout(changed, l, t, r, b);
        anchor.bounds(r - l, b - t, handle.getMeasuredWidth(), safeLeft, safeTop, safeRight, safeBottom);
        if (!handle.dragging) handle.snap(false);
        if (expanded) {
            // Center in the actual usable height, accounting for asymmetric notches.
            int top = safeTop + Math.max(0, b - t - safeTop - safeBottom - panel.getHeight()) / 2;
            panel.offsetTopAndBottom(top - panel.getTop());
        }
    }

    void authenticated() {
        transfer.setVisibility(VISIBLE);
        tools.setVisibility(VISIBLE);
        GradientDrawable dot = ui.shape(MINT, 4);
        dot.setBounds(0, 0, ui.dp(7), ui.dp(7));
        summary.setCompoundDrawablesRelative(dot, null, null, null);
        summary.setCompoundDrawablePadding(ui.dp(7));
    }

    private void open() {
        if (expanded || editing()) return;
        onOpen.run();
        expanded = true;
        redrawPad();
        setClickable(true);
        setBackgroundColor(0x59050e21);
        handle.setVisibility(INVISIBLE);
        panel.setVisibility(VISIBLE);
        scroll.scrollTo(0, 0);
        panel.announceForAccessibility("远程控制");
    }

    boolean dismiss() {
        if (!expanded) return false;
        expanded = false;
        redrawPad();
        panel.setVisibility(GONE);
        setBackgroundColor(0);
        setClickable(false);
        handle.setVisibility(VISIBLE);
        return true;
    }

    LinearLayout row() {
        LinearLayout row = ui.stack(false);
        row.setBaselineAligned(false);
        ui.add(page, row, 7);
        return row;
    }

    void section(String title, int drawable) {
        int index = pages.size();
        TextView tab = ui.button(title, 0, 0xffa3b9dc, () -> {
            selectPage(index);
            SessionPreferences.rememberDeckTab(ui, index);
        });
        tab.setCompoundDrawablesRelative(icon(drawable, 17, SKY), null, null, null);
        tab.setCompoundDrawablePadding(ui.dp(6));
        tab.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
        tab.addOnLayoutChangeListener((v,l,t,r,b,ol,ot,or,ob) -> alignTab(tab));
        tab.setTextSize(14);
        tab.setMinHeight(ui.dp(44));
        ui.share(tabs, tab);
        page = ui.stack(true);
        pages.add(page);
        // Reserve the tallest page so tab switches do not shift the header.
        page.setVisibility(index == 0 ? VISIBLE : INVISIBLE);
        pageHost.addView(page, FILL, WRAP);
        if (index == 0 || index == SessionPreferences.deckTab(ui)) selectPage(index);
    }

    private void alignTab(TextView tab) {
        int label = (int) Math.ceil(tab.getPaint().measureText(tab.getText().toString()));
        int left = Math.max(ui.dp(3), (tab.getWidth() - ui.dp(23) - label) / 2);
        tab.setPaddingRelative(left, ui.dp(3), ui.dp(3), ui.dp(3));
    }

    private void selectPage(int index) {
        for (int i = 0; i < pages.size(); i++) {
            boolean active = i == index;
            TextView tab = (TextView) tabs.getChildAt(i);
            selected(tab, active);
            tab.setTextColor(active ? WHITE : 0xffa3b9dc);
            tab.getCompoundDrawablesRelative()[0].setTint(active ? WHITE : SKY);
            alignTab(tab);
            pages.get(i).setVisibility(active ? VISIBLE : INVISIBLE);
        }
        scroll.scrollTo(0, 0);
    }

    LinearLayout choices() {
        LinearLayout group = row();
        group.setBackground(ui.shape(TRACK, 14));
        return group;
    }

    void label(String text) {
        TextView caption = ui.label(text, 12, SKY, true);
        caption.setPadding(ui.dp(5), 0, 0, 0);
        labels.add(caption);
        ui.add(page, caption, 11);
    }

    TextView button(LinearLayout row, String label, Runnable action) {
        TextView button = ui.button(label, row.getBackground() == null ? KEY : 0, WHITE, action == null ? null : () -> {
            if (dismiss()) action.run();
        });
        button.setTextSize(14);
        button.setBreakStrategy(Layout.BREAK_STRATEGY_BALANCED);
        button.setPadding(0, ui.dp(5), 0, ui.dp(5));
        ui.share(row, button);
        return button;
    }

    TextView tool(LinearLayout row, String label, int drawable, Runnable action) {
        TextView button = button(row, label, action);
        button.setCompoundDrawables(null, icon(drawable, 21, SKY), null, null);
        button.setCompoundDrawablePadding(ui.dp(2));
        button.setIncludeFontPadding(false);
        button.setTextSize(12);
        button.setPadding(0, ui.dp(4), 0, ui.dp(4));
        return button;
    }

    void selected(TextView button, boolean active) {
        if (button.isSelected() == active) return;
        button.setSelected(active);
        button.setTextColor(active ? 0xffffffff : WHITE);
        if (button.getCompoundDrawables()[1] != null) {
            button.getCompoundDrawables()[1].setTint(active ? 0xffffffff : SKY);
        }
        boolean grouped = ((View) button.getParent()).getBackground() != null;
        GradientDrawable fill = ui.shape(active ? COBALT : grouped ? 0 : KEY, 11);
        if (active) fill.setStroke(ui.dp(1), 0xff597eff);
        else if (!grouped) fill.setStroke(ui.dp(1), 0xff2b4265);
        button.setBackground(new RippleDrawable(ColorStateList.valueOf(0x33ffffff),
                grouped ? new InsetDrawable(fill, ui.dp(3)) : fill, null));
    }

    private final class Handle extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final int slop = ViewConfiguration.get(ui).getScaledTouchSlop();
        private float downX, downY, originalX, originalY;
        private boolean dragging;

        Handle() {
            super(ui);
            setContentDescription("远控设置");
            setFocusable(true);
            setOnClickListener(v -> open());
            setAlpha(.86f);
        }

        @Override protected void onDraw(Canvas canvas) {
            float d = getWidth() / 48f;
            paint.setStyle(Paint.Style.FILL);
            paint.setColor(INK);
            canvas.drawRoundRect(3*d, 3*d, 45*d, 45*d, 15*d, 15*d, paint);
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(1.3f*d);
            paint.setColor(SKY);
            canvas.drawRoundRect(3*d, 3*d, 45*d, 45*d, 15*d, 15*d, paint);
            paint.setStrokeWidth(2*d);
            paint.setStrokeCap(Paint.Cap.ROUND);
            for (int line = 0; line < 3; line++) {
                float y = (17 + line * 7)*d;
                paint.setStyle(Paint.Style.STROKE);
                paint.setColor(WHITE);
                canvas.drawLine(15*d, y, 33*d, y, paint);
                paint.setStyle(Paint.Style.FILL);
                paint.setColor(MINT);
                canvas.drawCircle((line == 1 ? 28 : 20)*d, y, 2.8f*d, paint);
            }
        }

        void snap(boolean animate) {
            animate().cancel();
            float y = shortcuts ? anchor.clampY(0) : anchor.y();
            if (animate) animate().x(anchor.x()).y(y).setDuration(145).start();
            else {
                setX(anchor.x());
                setY(y);
            }
        }

        @Override public boolean onTouchEvent(MotionEvent e) {
            switch (e.getActionMasked()) {
                case MotionEvent.ACTION_DOWN -> {
                    animate().cancel();
                    downX = e.getX() + getX();
                    downY = e.getY() + getY();
                    originalX = getX();
                    originalY = getY();
                    dragging = false;
                    setAlpha(1f);
                }
                case MotionEvent.ACTION_MOVE -> {
                    float x = e.getX() + getX() - downX, y = e.getY() + getY() - downY;
                    if (x*x + y*y > slop*slop) dragging = true;
                    if (dragging) {
                        setX(anchor.clampX(originalX + x));
                        setY(anchor.clampY(originalY + y));
                    }
                }
                case MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                    boolean drop = dragging;
                    dragging = false;
                    setAlpha(.86f);
                    if (e.getActionMasked() == MotionEvent.ACTION_CANCEL) snap(true);
                    else if (!drop) performClick();
                    else {
                        anchor.drop(getX(), shortcuts ? anchor.y() : getY());
                        SessionPreferences.storeAnchor(ui, anchor);
                        if (shortcuts) requestLayout();
                        snap(true);
                    }
                }
            }
            return true;
        }
    }
}
