package io.pureview.remote;

import android.content.res.ColorStateList;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.BaseAdapter;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.TextView;

import java.util.Collections;
import java.util.List;

import static io.pureview.remote.MainActivity.*;

/** Native device list. Only the visible cards are inflated, even for large directories. */
final class DeviceHome extends LinearLayout {
    private final MainActivity ui;
    private final AccountPanel directory;
    private final int paper, ink, muted, accent, tint, edge, warning;
    final int background;
    final boolean light;
    final TextView status;
    private final ListView list;
    private final TextView count, source, refresh;
    private final LinearLayout footer;
    private final Cards cards = new Cards();

    DeviceHome(MainActivity ui, AccountPanel directory) {
        super(ui);
        this.ui = ui;
        this.directory = directory;
        HomeTheme theme = ui.theme();
        light = theme.light;
        background = theme.background;
        paper = theme.paper;
        ink = theme.ink;
        muted = theme.muted;
        accent = theme.accent;
        tint = theme.tint;
        edge = theme.edge;
        warning = theme.warning;
        setOrientation(VERTICAL);
        setBackgroundColor(background);

        list = new ListView(ui);
        list.setDivider(null);
        list.setSelector(android.R.color.transparent);
        list.setItemsCanFocus(true);
        list.setVerticalScrollBarEnabled(false);
        list.setPadding(dp(16), 0, dp(16), dp(14));
        list.setClipToPadding(false);
        addView(list, new LayoutParams(FILL, 0, 1));

        LinearLayout header = ui.stack(true);
        header.setPadding(dp(4), dp(14), dp(4), dp(4));
        LinearLayout brand = ui.stack(false);
        ImageView logo = new ImageView(ui);
        logo.setImageResource(R.drawable.icon);
        logo.setBackground(ui.shape(PANEL, 11));
        logo.setClipToOutline(true);
        brand.addView(logo, dp(36), dp(36));
        TextView name = ui.label("PureView", 21, ink, true);
        name.setPadding(dp(9), 0, 0, 0);
        name.setLetterSpacing(-0.025f);
        name.setSingleLine();
        ui.share(brand, name);
        source = ui.label("", 12, muted, false);
        brand.addView(source);
        ImageView settings = new ImageView(ui);
        settings.setImageDrawable(icon(R.drawable.home_settings, ink));
        settings.setContentDescription("设置");
        settings.setScaleType(ImageView.ScaleType.CENTER);
        settings.setBackground(new RippleDrawable(ColorStateList.valueOf(0x183c5bff), ui.shape(background, 18), null));
        settings.setOnClickListener(v -> ui.openSettings());
        settings.setFocusable(true);
        brand.addView(settings, dp(48), dp(48));
        ui.add(header, brand, 0);

        LinearLayout heading = ui.stack(false);
        heading.addView(ui.label("我的设备", 25, ink, true));
        count = ui.label("", 14, accent, true);
        count.setGravity(Gravity.CENTER);
        count.setBackground(ui.shape(tint, 10));
        count.setPadding(dp(8), dp(2), dp(8), dp(2));
        LayoutParams badge = new LayoutParams(WRAP, WRAP);
        badge.leftMargin = dp(8);
        heading.addView(count, badge);
        heading.addView(new View(ui), new LayoutParams(0, 1, 1));
        refresh = ui.button("刷新", background, accent, directory::refresh);
        refresh.setTextSize(14);
        refresh.setPadding(dp(6), 0, dp(3), 0);
        refresh.setCompoundDrawablesWithIntrinsicBounds(icon(R.drawable.home_refresh, accent), null, null, null);
        refresh.setCompoundDrawablePadding(dp(5));
        heading.addView(refresh);
        ui.add(header, heading, 15);
        status = ui.label("", 14, warning, false);
        status.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        status.setVisibility(GONE);
        ui.add(header, status, 6);
        list.addHeaderView(header, null, false);
        footer = ui.stack(true);
        list.addFooterView(footer, null, false);
        list.setAdapter(cards);

        View divider = new View(ui);
        divider.setBackgroundColor(edge);
        addView(divider, FILL, dp(1));
        LinearLayout navigation = ui.stack(false);
        navigation.setBackgroundColor(paper);
        navigation.setPadding(dp(8), dp(6), dp(8), dp(7));
        navigation.setBaselineAligned(false);
        ui.share(navigation, tab("设备", R.drawable.home_devices, true, () -> list.smoothScrollToPosition(0)));
        ui.share(navigation, tab("手动连接", R.drawable.home_manual, false, () -> {
            if (directory.waitingForLogin()) directory.show();
            else ui.fromDeviceId("");
        }));
        ui.share(navigation, tab("账号信息", R.drawable.home_account, false, directory::show));
        addView(navigation, FILL, WRAP);
    }

    @Override protected void onMeasure(int width, int height) {
        int limit = dp(680);
        if (MeasureSpec.getSize(width) > limit) width = MeasureSpec.makeMeasureSpec(limit, MeasureSpec.EXACTLY);
        super.onMeasure(width, height);
    }

    private int dp(int value) { return ui.dp(value); }

    void revealStatus() { list.setSelection(0); }

    private Drawable icon(int id, int color) {
        Drawable drawable = ui.getDrawable(id).mutate();
        drawable.setTint(color);
        return drawable;
    }

    private TextView tab(String title, int image, boolean selected, Runnable click) {
        int color = selected ? accent : muted;
        TextView view = ui.button(title, paper, color, click);
        view.setSelected(selected);
        view.setTextSize(12);
        view.setCompoundDrawablesWithIntrinsicBounds(null, icon(image, color), null, null);
        view.setCompoundDrawablePadding(dp(4));
        view.setPadding(dp(2), dp(7), dp(2), dp(6));
        return view;
    }

    void display(RecentPairings recent) {
        cards.rows = directory.rows(recent);
        boolean empty = cards.rows.isEmpty();
        boolean linked = directory.linked();
        boolean loading = directory.loading();
        source.setText(directory.source());
        count.setVisibility(empty ? GONE : VISIBLE);
        count.setText(Integer.toString(cards.rows.size()));
        refresh.setVisibility(linked ? VISIBLE : GONE);
        refresh.setText(loading ? "同步中" : "刷新");
        refresh.setEnabled(!loading);
        refresh.setAlpha(loading ? 0.65f : 1f);
        footer.removeAllViews();
        if (empty) {
            footer.setPadding(dp(15), dp(32), dp(15), dp(25));
            ImageView illustration = DeviceArt.create(ui, "PureView");
            LayoutParams image = new LayoutParams(dp(168), dp(120));
            image.gravity = Gravity.CENTER_HORIZONTAL;
            footer.addView(illustration, image);
            String title = loading ? "正在同步设备" : linked ? "暂未找到设备" : "在手机上连接电脑";
            TextView prompt = ui.label(title, 21, ink, true);
            prompt.setGravity(Gravity.CENTER);
            ui.add(footer, prompt, 23);
            if (!loading) {
                String tip = linked ? "在电脑上开启设备同步后，点击刷新。"
                        : "登录和电脑相同的微软账号，即可在这里查看设备。";
                TextView help = ui.label(tip, 14, muted, false);
                help.setGravity(Gravity.CENTER);
                ui.add(footer, help, 8);
            }
        } else footer.setPadding(dp(4), dp(6), dp(4), dp(8));
        if (!linked || directory.waitingForLogin()) {
            String action = directory.waitingForLogin() ? "继续微软登录" : "登录微软账号";
            ui.add(footer, ui.button(action, empty ? ui.theme().primary : tint, empty ? WHITE : accent, directory::signIn), 20);
        }
        cards.notifyDataSetChanged();
    }

    private final class Cards extends BaseAdapter {
        List<HomeDevice> rows = Collections.emptyList();
        @Override public int getCount() { return rows.size(); }
        @Override public HomeDevice getItem(int i) { return rows.get(i); }
        @Override public long getItemId(int i) { return i; }

        @Override public View getView(int i, View recycled, ViewGroup parent) {
            HomeDevice device = getItem(i);
            if (recycled != null && recycled.getTag() == device) return recycled;
            LinearLayout wrapper = ui.stack(true);
            wrapper.setTag(device);
            wrapper.setPadding(0, dp(10), 0, dp(2));
            LinearLayout row = ui.stack(false);
            row.setBaselineAligned(false);
            row.setPadding(dp(12), dp(9), dp(9), dp(9));
            GradientDrawable border = ui.shape(paper, 19);
            border.setStroke(dp(1), edge);
            row.setBackground(new RippleDrawable(ColorStateList.valueOf(0x183c5bff), border, null));
            row.setOnClickListener(v -> directory.choose(device, device.preferred()));
            row.setFocusable(true);
            row.addView(DeviceArt.create(ui, device.id), dp(84), dp(60));
            LinearLayout details = ui.stack(true);
            details.setPadding(dp(11), dp(4), dp(5), dp(4));
            TextView name = ui.label(device.name, 17, ink, true);
            name.setMaxLines(2);
            name.setEllipsize(TextUtils.TruncateAt.END);
            ui.add(details, name, 0);
            TextView id = ui.label(HomeDevice.displayId(device.id), 14, muted, false);
            id.setMaxLines(2);
            id.setEllipsize(TextUtils.TruncateAt.END);
            ui.add(details, id, 2);
            ui.add(details, ui.label(device.subtitle, 12, device.conflict ? warning : muted, false), 3);
            ui.share(row, details);

            LinearLayout actions = ui.stack(true);
            if (device.account || device.paired || device.offers(HomeDevice.Method.PIN)) {
                TextView more = ui.button("", paper, muted, () -> ui.deviceOptions(device));
                more.setContentDescription("更多 · " + device.name);
                more.setGravity(Gravity.CENTER);
                more.setMinHeight(dp(40));
                more.setPadding(0, dp(8), 0, dp(8));
                more.setCompoundDrawablesWithIntrinsicBounds(null, icon(R.drawable.home_more, muted), null, null);
                ui.add(actions, more, 0);
            }
            TextView connect = ui.button(device.conflict ? "核对" : "连接", tint, accent,
                    () -> directory.choose(device, device.preferred()));
            connect.setContentDescription(connect.getText() + " · " + device.name);
            connect.setTextSize(14);
            connect.setMinWidth(dp(56));
            connect.setMinHeight(dp(42));
            connect.setPadding(dp(8), dp(6), dp(8), dp(6));
            actions.addView(connect, WRAP, WRAP);
            row.addView(actions, WRAP, WRAP);
            ui.add(wrapper, row, 0);
            return wrapper;
        }
    }
}
