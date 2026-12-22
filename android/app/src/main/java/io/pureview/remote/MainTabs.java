package io.pureview.remote;

import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.LayerDrawable;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.util.EnumMap;
import java.util.function.Consumer;

import static io.pureview.remote.MainActivity.FILL;
import static io.pureview.remote.MainActivity.WRAP;

/** Keep the same navigation controls while swapping only the active page. */
final class MainTabs extends LinearLayout {
    enum Tab {
        DEVICES("设备", R.drawable.home_devices),
        MANUAL("手动连接", R.drawable.home_manual),
        ACCOUNT("账号信息", R.drawable.home_account);

        final String label;
        final int icon;
        Tab(String label, int icon) { this.label = label; this.icon = icon; }
    }

    private final MainActivity ui;
    private final FrameLayout content;
    private final EnumMap<Tab, TextView> buttons = new EnumMap<>(Tab.class);
    private Tab selected;

    MainTabs(MainActivity ui, Consumer<Tab> navigate) {
        super(ui);
        this.ui = ui;
        HomeTheme theme = ui.theme();
        setOrientation(VERTICAL);
        setGravity(Gravity.CENTER_HORIZONTAL);
        setBackgroundColor(theme.background);
        content = new FrameLayout(ui);
        addView(content, new LayoutParams(FILL, 0, 1));
        View divider = new View(ui);
        divider.setBackgroundColor(theme.edge);
        addView(divider, FILL, ui.dp(1));
        LinearLayout bar = ui.stack(false);
        bar.setBackgroundColor(theme.paper);
        bar.setPadding(ui.dp(8), ui.dp(6), ui.dp(8), ui.dp(7));
        bar.setBaselineAligned(false);
        for (Tab tab : Tab.values()) {
            TextView button = ui.button(tab.label, theme.paper, theme.muted, () -> navigate.accept(tab));
            button.setTextSize(12);
            button.setCompoundDrawablePadding(ui.dp(3));
            button.setPadding(ui.dp(2), ui.dp(3), ui.dp(2), ui.dp(4));
            buttons.put(tab, button);
            ui.share(bar, button);
        }
        addView(bar, FILL, WRAP);
    }

    void display(Tab tab, View page) {
        content.removeAllViews();
        content.addView(page, FILL, FILL);
        selected = tab;
        for (Tab item : Tab.values()) {
            TextView button = buttons.get(item);
            int color = item == tab ? ui.theme().accent : ui.theme().muted;
            button.setSelected(item == tab);
            button.setTextColor(color);
            button.setTypeface(item == tab ? Typeface.DEFAULT_BOLD : Typeface.DEFAULT);
            Drawable pill = ui.shape(item == tab ? ui.theme().tint : 0, 16);
            LayerDrawable icon = new LayerDrawable(new Drawable[]{pill, ui.icon(item.icon, color)});
            icon.setLayerGravity(1, Gravity.CENTER);
            icon.setBounds(0, 0, ui.dp(58), ui.dp(32));
            button.setCompoundDrawables(null, icon, null, null);
        }
    }

    Tab selected() { return selected; }

    @Override protected void onMeasure(int width, int height) {
        int limit = ui.dp(680);
        if (MeasureSpec.getSize(width) > limit) width = MeasureSpec.makeMeasureSpec(limit, MeasureSpec.EXACTLY);
        super.onMeasure(width, height);
    }
}
