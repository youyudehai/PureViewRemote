package io.pureview.remote;

import android.content.res.ColorStateList;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.BaseAdapter;
import android.widget.ImageButton;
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
    private final HomeTheme theme;
    final int background;
    final boolean light;
    final TextView status;
    private final ListView list;
    private final TextView count;
    private final ImageButton refresh;
    private final ProgressBar progress;
    private final DeviceRefreshLayout pull;
    private final LinearLayout footer, updates;
    private final Cards cards = new Cards();

    DeviceHome(MainActivity ui, AccountPanel directory) {
        super(ui);
        this.ui = ui;
        this.directory = directory;
        theme = ui.theme();
        light = theme.light;
        background = theme.background;
        setOrientation(VERTICAL);
        setBackgroundColor(background);

        LinearLayout header = ui.brandBar();
        header.setPadding(dp(18), dp(14), dp(18), dp(6));
        refresh = new ImageButton(ui);
        ui.headerAction(header, refresh, R.drawable.home_refresh, "刷新", this::requestRefresh);
        progress = new ProgressBar(ui, null, android.R.attr.progressBarStyleSmall);
        progress.setIndeterminateTintList(ColorStateList.valueOf(theme.accent));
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
        list.setPadding(dp(18), 0, dp(18), dp(14));
        list.setClipToPadding(false);
        pull = new DeviceRefreshLayout(ui, list, this::requestRefresh);
        addView(pull, new LayoutParams(FILL, 0, 1));
        updates = ui.stack(false);
        updates.setVisibility(GONE);
        updates.setBackground(ui.shape(theme.tint, 16));
        updates.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        LayoutParams strip = new LayoutParams(FILL, WRAP);
        strip.setMargins(dp(18), dp(4), dp(18), dp(10));
        addView(updates, strip);
        status = ui.label("", 14, theme.warning, false);
        status.setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);
        status.setPadding(dp(5), dp(6), dp(5), dp(4));
        status.setVisibility(GONE);
        LinearLayout notice = ui.stack(true);
        LinearLayout heading = ui.stack(false);
        heading.setPadding(0, dp(10), 0, dp(8));
        ui.share(heading, ui.pageHeading("我的设备"));
        count = ui.label("", 14, theme.muted, false);
        heading.addView(count);
        ui.add(notice, heading, 0);
        ui.add(notice, status, 0);
        list.addHeaderView(notice, null, false);
        footer = ui.stack(true);
        list.addFooterView(footer, null, false);
        list.setAdapter(cards);
    }

    private int dp(int value) { return ui.dp(value); }

    // Place the offer below the list, so an asynchronous check never shifts
    // a device card beneath a finger. It cannot cover a connection or playback.
    void showUpdate(AndroidRelease next) {
        updates.removeAllViews();
        updates.setVisibility(next == null ? GONE : VISIBLE);
        if (next == null) return;
        TextView download = ui.button("安卓 v" + next.version + "  ·  下载 APK", 0, theme.accent,
                () -> ui.updates.download(next));
        download.setContentDescription("从 GitHub 下载安卓新版 " + next.version);
        if (!compact()) download.setCompoundDrawablesRelativeWithIntrinsicBounds(
                ui.icon(R.drawable.home_arrow, theme.accent), null, null, null);
        ui.share(updates, download);
        TextView ignore = ui.button("忽略本版", 0, theme.muted, () -> ui.updates.ignore(next));
        ignore.setTextSize(13);
        updates.addView(ignore);
    }

    void revealStatus() { list.setSelection(0); }

    private DevicePresence.State presence(HomeDevice device) {
        return device.synced == null ? DevicePresence.State.UNKNOWN : directory.presence(device.id);
    }

    private void requestRefresh() {
        if (!isAttachedToWindow() || !ui.atHome() || directory.loading()
                || directory.waitingForLogin() || !directory.linked()) return;
        directory.refresh();
    }

    void display(List<HomeDevice> rows) {
        cards.rows = rows;
        boolean empty = cards.rows.isEmpty(), linked = directory.linked();
        boolean loading = directory.loading(), waiting = directory.waitingForLogin();
        boolean canRefresh = linked && !waiting && !loading;
        count.setVisibility(empty ? GONE : VISIBLE);
        int online = 0;
        boolean known = true;
        for (HomeDevice device : cards.rows) {
            DevicePresence.State state = presence(device);
            known &= state != DevicePresence.State.UNKNOWN;
            if (state == DevicePresence.State.ONLINE) online++;
        }
        count.setText((known && !compact() ? online + " 台在线  ·  " : "") + "共 " + cards.rows.size() + " 台");
        refresh.setVisibility(canRefresh ? VISIBLE : GONE);
        progress.setVisibility(loading ? VISIBLE : GONE);
        pull.refreshable(canRefresh);
        footer.removeAllViews();
        if (empty) {
            footer.setPadding(0, dp(8), 0, dp(22));
            LinearLayout welcome = ui.stack(true);
            welcome.setBackground(ui.shape(theme.primary, 22));
            welcome.setClipToOutline(true);
            LinearLayout scene = ui.stack(true);
            scene.setBackground(DeviceArt.panorama(ui));
            scene.setMinimumHeight(dp(166));
            scene.setGravity(Gravity.CENTER_VERTICAL);
            scene.setPadding(dp(20), dp(22), dp(20), dp(22));
            String title = waiting ? "等待微软登录" : loading ? "正在同步设备"
                    : linked ? "暂未找到设备" : "连接你的电脑";
            TextView prompt = ui.label(title, 22, 0xffffffff, true);
            prompt.setMaxWidth(dp(165));
            scene.addView(prompt, WRAP, WRAP);
            if (!loading && !waiting) {
                TextView help = ui.label(linked ? "电脑同步后，下拉刷新" : "登录后同步设备", 14, WHITE, false);
                help.setPadding(0, dp(8), 0, 0);
                help.setMaxWidth(dp(148));
                scene.addView(help, WRAP, WRAP);
            }
            ui.add(welcome, scene, 0);
            ui.add(footer, welcome, 0);
        } else footer.setPadding(0, 0, 0, 0);
        if (waiting || !linked) {
            String action = waiting ? "继续微软登录" : "登录微软账号";
            ui.add(footer, ui.button(action, empty ? theme.primary : theme.tint,
                    empty ? 0xffffffff : theme.accent, directory::signIn), 18);
        }
        if (empty && !waiting && !loading) {
            LinearLayout local = ui.stack(false);
            ui.share(local, ui.button("输入设备码", theme.tint, theme.accent, () -> ui.fromDeviceId("")));
            if (!linked) ui.share(local, ui.button("导入设备", theme.tint, theme.accent, directory::pick));
            ui.add(footer, local, linked ? 18 : 10);
        }
        cards.notifyDataSetChanged();
    }

    private TextView badge(HomeDevice device, DevicePresence.State state) {
        boolean online = state == DevicePresence.State.ONLINE;
        int color = online ? theme.online : theme.muted;
        TextView badge = ui.label(state.label, 13, color, true);
        badge.setGravity(Gravity.CENTER);
        badge.setBackground(ui.shape(online ? theme.positive : theme.background, 14));
        badge.setPadding(dp(9), dp(4), dp(9), dp(4));
        GradientDrawable dot = new GradientDrawable();
        dot.setShape(GradientDrawable.OVAL);
        dot.setColor(color);
        dot.setSize(dp(7), dp(7));
        badge.setCompoundDrawablesRelativeWithIntrinsicBounds(dot, null, null, null);
        badge.setCompoundDrawablePadding(dp(5));
        badge.setContentDescription(device.name + " · " + state.label);
        return badge;
    }

    private boolean compact() {
        android.content.res.Configuration screen = getResources().getConfiguration();
        return screen.screenWidthDp < 350 || screen.fontScale > 1.15f;
    }

    private View cover(HomeDevice device) {
        LinearLayout landscape = ui.stack(false);
        landscape.setBackground(DeviceArt.forDevice(ui, device.id));
        landscape.setMinimumHeight(dp(compact() ? 98 : 120));
        landscape.setPadding(dp(20), dp(14), dp(12), dp(14));
        LinearLayout details = ui.stack(true);
        TextView name = ui.label(device.name, compact() ? 18 : 21, 0xffffffff, true);
        name.setMaxLines(2);
        name.setEllipsize(TextUtils.TruncateAt.END);
        ui.add(details, name, 0);
        TextView id = ui.label(HomeDevice.displayId(device.id), 15, WHITE, false);
        id.setLetterSpacing(.05f);
        id.setMaxLines(2);
        id.setEllipsize(TextUtils.TruncateAt.END);
        ui.add(details, id, 4);
        landscape.addView(details, new LayoutParams(0, WRAP, 3));
        landscape.addView(new View(ui), new LayoutParams(0, 1, 2));
        return landscape;
    }

    private View actions(HomeDevice device) {
        LinearLayout row = ui.stack(false);
        row.setBaselineAligned(false);
        row.setPadding(dp(14), dp(10), dp(12), dp(10));
        DevicePresence.State state = presence(device);
        row.addView(badge(device, state));
        boolean concise = device.conflict || compact() || state == DevicePresence.State.UNKNOWN;
        String route = directory.preconnect.status(device.id);
        TextView source = route.isEmpty() ? ui.label(concise ? "" : device.subtitle, 13, theme.muted, false)
                : ui.label(route, 13, theme.accent, true);
        source.setSingleLine();
        source.setEllipsize(TextUtils.TruncateAt.END);
        source.setPadding(dp(3), 0, 0, 0);
        ui.share(row, source);
        if (device.account || device.paired || device.offers(HomeDevice.Method.PIN)) {
            ImageButton more = new ImageButton(ui);
            more.setContentDescription("更多 · " + device.name);
            more.setBackground(new RippleDrawable(ColorStateList.valueOf(0x20315be9),
                    ui.shape(theme.paper, 18), null));
            more.setImageDrawable(ui.icon(R.drawable.home_more, theme.muted));
            more.setOnClickListener(v -> ui.deviceOptions(device));
            row.addView(more, dp(48), dp(48));
        }
        // Presence is only advisory. Even a stale offline report must never block a connection.
        boolean offline = state == DevicePresence.State.OFFLINE;
        int text = offline ? theme.accent : 0xffffffff;
        String action = device.conflict ? "核对" : directory.hasTrust(device) ? "快连" : "连接";
        TextView connect = ui.button(action, offline ? theme.tint : theme.primary, text,
                () -> directory.choose(device, device.preferred()));
        connect.setContentDescription(connect.getText() + " · " + device.name);
        connect.setMinWidth(dp(compact() ? 58 : 80));
        connect.setPadding(dp(15), dp(6), dp(15), dp(6));
        if (!compact()) connect.setCompoundDrawablesRelativeWithIntrinsicBounds(
                null, null, ui.icon(R.drawable.home_arrow, text), null);
        connect.setCompoundDrawablePadding(dp(6));
        row.addView(connect, WRAP, WRAP);
        return row;
    }

    private final class Cards extends BaseAdapter {
        List<HomeDevice> rows = Collections.emptyList();
        @Override public int getCount() { return rows.size(); }
        @Override public HomeDevice getItem(int i) { return rows.get(i); }
        @Override public long getItemId(int i) { return i; }

        @Override public View getView(int i, View recycled, ViewGroup parent) {
            HomeDevice device = getItem(i);
            if (recycled != null && recycled.getTag() == device
                    && recycled.getWidth() == parent.getWidth() - parent.getPaddingLeft() - parent.getPaddingRight()) {
                return recycled;
            }
            LinearLayout wrapper = ui.stack(true);
            wrapper.setTag(device);
            wrapper.setPadding(0, dp(8), 0, dp(6));
            LinearLayout card = ui.stack(true);
            card.setBackground(ui.shape(theme.paper, 22));
            card.setClipToOutline(true);
            card.setForeground(new RippleDrawable(ColorStateList.valueOf(0x20315be9), null, ui.shape(-1, 22)));
            card.setOnClickListener(v -> directory.choose(device, device.preferred()));
            card.setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
            ui.add(card, cover(device), 0);
            if (device.conflict) {
                TextView warning = ui.label(device.subtitle, 14, theme.warning, true);
                warning.setPadding(dp(16), dp(10), dp(16), 0);
                ui.add(card, warning, 0);
            }
            ui.add(card, actions(device), 0);
            ui.add(wrapper, card, 0);
            return wrapper;
        }
    }
}
