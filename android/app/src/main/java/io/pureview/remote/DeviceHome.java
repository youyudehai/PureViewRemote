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
import android.widget.FrameLayout;
import android.widget.ImageButton;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ListView;
import android.widget.ProgressBar;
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
    private final TextView count;
    private final ImageButton refresh;
    private final ProgressBar progress;
    private final DeviceRefreshLayout pull;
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

        LinearLayout header = ui.stack(false);
        header.setPadding(dp(20), dp(14), dp(20), dp(6));
        TextView heading = ui.label("我的设备", 25, ink, true);
        if (android.os.Build.VERSION.SDK_INT >= 28) heading.setAccessibilityHeading(true);
        header.addView(heading);
        count = ui.label("", 14, accent, true);
        count.setGravity(Gravity.CENTER);
        count.setBackground(ui.shape(tint, 10));
        count.setPadding(dp(8), dp(2), dp(8), dp(2));
        LayoutParams badge = new LayoutParams(WRAP, WRAP);
        badge.leftMargin = dp(8);
        header.addView(count, badge);
        header.addView(new View(ui), new LayoutParams(0, 1, 1));
        refresh = new ImageButton(ui);
        refresh.setContentDescription("刷新");
        refresh.setScaleType(ImageView.ScaleType.FIT_CENTER);
        refresh.setImageDrawable(icon(R.drawable.home_refresh, ink));
        refresh.setPadding(dp(13), dp(13), dp(13), dp(13));
        refresh.setBackground(new RippleDrawable(ColorStateList.valueOf(0x183c5bff), ui.shape(background, 18), null));
        refresh.setFocusable(true);
        refresh.setOnClickListener(v -> requestRefresh());
        header.addView(refresh, dp(48), dp(48));
        progress = new ProgressBar(ui, null, android.R.attr.progressBarStyleSmall);
        progress.setIndeterminateTintList(ColorStateList.valueOf(accent));
        progress.setPadding(dp(13), dp(13), dp(13), dp(13));
        progress.setContentDescription("同步中");
        progress.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        header.addView(progress, dp(48), dp(48));
        ui.addSettingsButton(header);
        ui.add(this, header, 0);

        list = new ListView(ui);
        list.setDivider(null);
        list.setSelector(android.R.color.transparent);
        list.setItemsCanFocus(true);
        list.setVerticalScrollBarEnabled(false);
        list.setOverScrollMode(OVER_SCROLL_NEVER);
        list.setPadding(dp(16), 0, dp(16), dp(14));
        list.setClipToPadding(false);
        pull = new DeviceRefreshLayout(ui, list, this::requestRefresh);
        addView(pull, new LayoutParams(FILL, 0, 1));
        status = ui.label("", 14, warning, false);
        status.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        status.setPadding(dp(5), dp(6), dp(5), dp(4));
        status.setVisibility(GONE);
        LinearLayout notice = ui.stack(true);
        ui.add(notice, status, 0);
        list.addHeaderView(notice, null, false);
        footer = ui.stack(true);
        list.addFooterView(footer, null, false);
        list.setAdapter(cards);
    }

    private int dp(int value) { return ui.dp(value); }

    void revealStatus() { list.setSelection(0); }

    private Drawable icon(int id, int color) {
        Drawable drawable = ui.getDrawable(id).mutate();
        drawable.setTint(color);
        return drawable;
    }

    private void requestRefresh() {
        if (!isAttachedToWindow() || !ui.atHome() || directory.loading()
                || directory.waitingForLogin() || !directory.linked()) return;
        directory.refresh();
    }

    void display(RecentPairings recent) {
        cards.rows = directory.rows(recent);
        boolean empty = cards.rows.isEmpty(), linked = directory.linked();
        boolean loading = directory.loading(), waiting = directory.waitingForLogin();
        boolean canRefresh = linked && !waiting && !loading;
        count.setVisibility(empty ? GONE : VISIBLE);
        count.setText(Integer.toString(cards.rows.size()));
        count.setContentDescription(cards.rows.size() + " 台设备");
        refresh.setVisibility(canRefresh ? VISIBLE : GONE);
        progress.setVisibility(loading ? VISIBLE : GONE);
        pull.refreshable(canRefresh);
        footer.removeAllViews();
        if (empty) {
            footer.setPadding(dp(12), dp(34), dp(12), dp(22));
            LayoutParams image = new LayoutParams(dp(154), dp(110));
            image.gravity = Gravity.CENTER_HORIZONTAL;
            footer.addView(DeviceArt.create(ui, "PureView"), image);
            String title = waiting ? "等待微软登录" : loading ? "正在同步设备"
                    : linked ? "暂未找到设备" : "连接你的电脑";
            TextView prompt = ui.label(title, 21, ink, true);
            prompt.setGravity(Gravity.CENTER);
            ui.add(footer, prompt, 22);
            if (!loading && !waiting) {
                TextView help = ui.label(linked ? "电脑端同步后，下拉刷新设备列表。"
                        : "用同一微软账号登录，即可同步电脑。", 14, muted, false);
                help.setGravity(Gravity.CENTER);
                ui.add(footer, help, 8);
            }
        } else footer.setPadding(dp(4), 0, dp(4), 0);
        if (waiting || !linked) {
            String action = waiting ? "继续微软登录" : "登录微软账号";
            ui.add(footer, ui.button(action, empty ? ui.theme().primary : tint,
                    empty ? 0xffffffff : accent, directory::signIn), 22);
        }
        if (empty && !waiting && !loading) {
            LinearLayout local = ui.stack(false);
            ui.share(local, ui.button("输入设备码", tint, accent, () -> ui.fromDeviceId("")));
            if (!linked) ui.share(local, ui.button("导入设备", tint, accent, directory::pick));
            ui.add(footer, local, linked ? 20 : 10);
        }
        cards.notifyDataSetChanged();
    }

    private View thumbnail(HomeDevice device) {
        FrameLayout art = new FrameLayout(ui);
        art.addView(DeviceArt.create(ui, device.id), FILL, FILL);
        DevicePresence.State state = device.synced == null ? DevicePresence.State.UNKNOWN : directory.presence(device.id);
        TextView badge = ui.label(state.label, 10, WHITE, true);
        badge.setSingleLine();
        badge.setGravity(Gravity.CENTER);
        badge.setBackground(ui.shape(0xe0152037, 10));
        badge.setPadding(dp(5), dp(2), dp(6), dp(2));
        GradientDrawable dot = new GradientDrawable();
        dot.setShape(GradientDrawable.OVAL);
        dot.setColor(switch (state) {
            case ONLINE -> 0xff45e3aa;
            case OFFLINE -> 0xffc1cadf;
            case UNKNOWN -> 0xffffcc72;
        });
        dot.setSize(dp(6), dp(6));
        badge.setCompoundDrawablesRelativeWithIntrinsicBounds(dot, null, null, null);
        badge.setCompoundDrawablePadding(dp(4));
        badge.setContentDescription(device.name + " · " + state.label);
        FrameLayout.LayoutParams anchor = new FrameLayout.LayoutParams(WRAP, WRAP, Gravity.TOP | Gravity.START);
        anchor.setMargins(dp(4), dp(4), dp(3), 0);
        art.addView(badge, anchor);
        return art;
    }

    private final class Cards extends BaseAdapter {
        List<HomeDevice> rows = Collections.emptyList();
        @Override public int getCount() { return rows.size(); }
        @Override public HomeDevice getItem(int i) { return rows.get(i); }
        @Override public long getItemId(int i) { return i; }

        @Override public View getView(int i, View recycled, ViewGroup parent) {
            HomeDevice device = getItem(i);
            boolean compact = ui.getResources().getConfiguration().screenWidthDp < 344;
            if (recycled != null && recycled.getTag() == device
                    && recycled.getWidth() == parent.getWidth() - parent.getPaddingLeft() - parent.getPaddingRight()) {
                return recycled;
            }
            LinearLayout wrapper = ui.stack(true);
            wrapper.setTag(device);
            wrapper.setPadding(0, dp(10), 0, dp(2));
            LinearLayout row = ui.stack(false);
            row.setBaselineAligned(false);
            row.setPadding(dp(compact ? 10 : 12), dp(13), dp(5), dp(13));
            GradientDrawable border = ui.shape(paper, 19);
            border.setStroke(dp(1), edge);
            row.setBackground(new RippleDrawable(ColorStateList.valueOf(0x183c5bff), border, null));
            row.setOnClickListener(v -> directory.choose(device, device.preferred()));
            row.setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
            row.addView(thumbnail(device), dp(compact ? 68 : 76), dp(56));
            LinearLayout details = ui.stack(true);
            details.setPadding(dp(compact ? 4 : 6), 0, dp(5), 0);
            TextView name = ui.label(device.name, 17, ink, true);
            name.setMaxLines(2);
            name.setEllipsize(TextUtils.TruncateAt.END);
            ui.add(details, name, 0);
            TextView id = ui.label(HomeDevice.displayId(device.id), 14, muted, false);
            id.setMaxLines(2);
            id.setEllipsize(TextUtils.TruncateAt.END);
            ui.add(details, id, 3);
            if (device.conflict) ui.add(details, ui.label(device.subtitle, 12, warning, false), 3);
            ui.share(row, details);

            TextView connect = ui.button(device.conflict ? "核对" : "连接", tint, accent,
                    () -> directory.choose(device, device.preferred()));
            connect.setContentDescription(connect.getText() + " · " + device.name);
            connect.setTextSize(14);
            connect.setMinWidth(dp(compact ? 48 : 56));
            connect.setPadding(dp(8), dp(6), dp(8), dp(6));
            row.addView(connect, WRAP, WRAP);
            if (device.account || device.paired || device.offers(HomeDevice.Method.PIN)) {
                TextView more = ui.button("", paper, muted, () -> ui.deviceOptions(device));
                more.setContentDescription("更多 · " + device.name);
                more.setPadding(0, dp(13), 0, 0);
                more.setCompoundDrawablesWithIntrinsicBounds(null, icon(R.drawable.home_more, muted), null, null);
                row.addView(more, dp(48), dp(48));
            } else connect.setMinWidth(dp(64));
            ui.add(wrapper, row, 0);
            return wrapper;
        }
    }
}
