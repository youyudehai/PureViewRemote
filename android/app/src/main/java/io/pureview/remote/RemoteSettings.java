package io.pureview.remote;

import android.app.AlertDialog;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.InsetDrawable;
import android.graphics.drawable.RippleDrawable;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.Switch;
import android.widget.TextView;

import java.util.function.IntConsumer;

import static io.pureview.remote.MainActivity.*;
import static io.pureview.remote.MobileQuality.Mode;
import static io.pureview.remote.SessionPreferences.Theme;

/** A single settings sheet. Changes are local and independent of the current account. */
final class RemoteSettings {
    private final MainActivity ui;
    private final AlertDialog dialog;
    private final HomeTheme colors;
    private final SessionPreferences saved;
    private final LinearLayout page;

    static void show(MainActivity ui) { new RemoteSettings(ui).open(); }

    private RemoteSettings(MainActivity ui) {
        this.ui = ui;
        colors = HomeTheme.of(ui);
        saved = SessionPreferences.read(ui);
        page = ui.stack(true);
        page.setBackground(ui.shape(colors.background, 24));
        page.setPadding(ui.dp(16), ui.dp(12), ui.dp(16), ui.dp(16));
        dialog = new AlertDialog.Builder(ui, colors.dialogTheme).setView(page).create();
    }

    private void open() {
        LinearLayout header = ui.stack(false);
        TextView title = ui.label("设置", 22, colors.ink, true);
        Drawable gear = ui.icon(R.drawable.home_settings, colors.accent);
        title.setCompoundDrawablesRelativeWithIntrinsicBounds(gear, null, null, null);
        title.setCompoundDrawablePadding(ui.dp(9));
        title.setPadding(ui.dp(5), 0, 0, 0);
        ui.share(header, title);
        TextView done = ui.button("完成", colors.tint, colors.accent, dialog::dismiss);
        done.setMinWidth(ui.dp(67));
        done.setMinHeight(ui.dp(42));
        header.addView(done);
        ui.add(page, header, 0);
        ScrollView scroll = new ScrollView(ui);
        LinearLayout body = ui.stack(true);
        scroll.addView(body);
        page.addView(scroll, new LinearLayout.LayoutParams(FILL, WRAP, 1f));
        LinearLayout appearance = section(body, "外观");
        LinearLayout themes = track();
        for (Theme option : Theme.values()) {
            TextView button = segment(option.text, option == saved.theme, () -> {
                if (option == saved.theme) return;
                SessionPreferences now = SessionPreferences.read(ui);
                replace(new SessionPreferences(option, now.quality, now.trackpad, now.awake, now.stats));
            });
            ui.share(themes, button);
        }
        ui.add(appearance, themes, 0);

        LinearLayout session = section(body, "连接偏好");
        LinearLayout quality = ui.stack(false);
        quality.setMinimumHeight(ui.dp(52));
        ui.share(quality, ui.label("默认画质", 16, colors.ink, true));
        TextView value = ui.label(saved.quality.label + "  ›", 15, colors.accent, true);
        quality.addView(value);
        quality.setFocusable(true);
        quality.setOnClickListener(v -> chooseQuality());
        ui.add(session, quality, 0);
        line(session);
        ui.add(session, ui.label("操作方式", 16, colors.ink, true), 13);
        LinearLayout input = track();
        int selected = SessionPreferences.shortcuts(ui) ? 2 : saved.trackpad ? 1 : 0;
        String[] choices = {"直接触控", "触控板", "快捷操作"};
        for (int i = 0; i < choices.length; i++) {
            int index = i;
            ui.share(input, segment(choices[i], selected == i, () -> {
                if (input.getChildAt(index).isSelected()) return;
                boolean relative = index == 2 ? SessionPreferences.read(ui).trackpad : index == 1;
                SessionPreferences.rememberInput(ui, relative, index == 2);
                highlight(input, index);
            }));
        }
        ui.add(session, input, 12);
        LinearLayout speed = ui.stack(false);
        sensitivity(ui, speed, colors.ink, colors.accent, colors.edge, null);
        ui.add(session, speed, 9);
        ui.add(session, ui.label("指针大小", 16, colors.ink, true), 13);
        LinearLayout sizes = track();
        String[] sizeNames = {"小", "中", "大"};
        int cursor = SessionPreferences.cursorSize(ui);
        for (int i = 0; i < sizeNames.length; i++) {
            int index = i;
            ui.share(sizes, segment(sizeNames[i], cursor == i, () -> {
                SessionPreferences.rememberCursorSize(ui, index);
                highlight(sizes, index);
            }));
        }
        ui.add(session, sizes, 10);
        line(session);
        toggle(session, "固定远控快捷栏", SessionPreferences.pinnedKeys(ui))
                .setOnCheckedChangeListener((v, on) -> SessionPreferences.rememberPinnedKeys(ui, on));

        LinearLayout routing = section(body, "智能预连接");
        Switch warm = toggle(routing, "预连接最近的信任设备", SessionPreferences.preconnect(ui));
        line(routing);
        Switch data = toggle(routing, "允许移动数据和计费网络", SessionPreferences.allowMetered(ui));
        data.setEnabled(warm.isChecked());
        warm.setOnCheckedChangeListener((v, on) -> {
            data.setEnabled(on);
            SessionPreferences.rememberPreconnect(ui, on, data.isChecked());
        });
        data.setOnCheckedChangeListener((v, on) ->
                SessionPreferences.rememberPreconnect(ui, warm.isChecked(), on));
        ui.add(routing, ui.label("仅在设备页预连接 30 秒，点击后才开始远控。", 13, colors.muted, false), 3);

        LinearLayout display = section(body, "远控显示");
        toggle(display, "保持屏幕常亮", saved.awake, true);
        line(display);
        toggle(display, "显示性能数据", saved.stats, false);

        updateSection(section(body, "检查更新"));

        TextView reset = ui.button("恢复默认设置", colors.background, colors.muted, this::reset);
        ui.add(body, reset, 14);
        ui.present(dialog);
        Window window = dialog.getWindow();
        if (window != null) {
            window.setBackgroundDrawable(new ColorDrawable(Color.TRANSPARENT));
            int width = ui.getResources().getDisplayMetrics().widthPixels;
            window.setLayout(Math.min(ui.dp(452), width - ui.dp(24)), WRAP);
        }
    }

    private void updateSection(LinearLayout section) {
        LinearLayout row = ui.stack(false);
        ui.share(row, ui.label("安卓 v" + BuildConfig.VERSION_NAME, 16, colors.ink, true));
        TextView check = ui.button("检查更新", colors.tint, colors.accent, null);
        row.addView(check);
        ui.add(section, row, 0);
        TextView status = ui.label("", 14, colors.muted, false);
        status.setVisibility(View.GONE);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        ui.add(section, status, 8);
        TextView download = ui.button("", colors.primary, Color.WHITE, null);
        ui.add(section, download, 8);
        showDownload(download);
        check.setOnClickListener(v -> {
            check.setEnabled(false);
            check.setText("检查中…");
            status.setVisibility(View.GONE);
            download.setVisibility(View.GONE);
            ui.updates.check(result -> {
                if (!dialog.isShowing()) return;
                check.setText("检查更新");
                check.setEnabled(true);
                if (result == null || ui.updates.available() == null) {
                    status.setText(result == null ? "暂时无法检查 GitHub 更新，请稍后再试。" : "已是最新版本");
                    status.setVisibility(View.VISIBLE);
                }
                showDownload(download);
            });
        });
    }

    private void showDownload(TextView button) {
        AndroidRelease next = ui.updates.available();
        button.setVisibility(next == null ? View.GONE : View.VISIBLE);
        if (next == null) return;
        button.setText("下载并安装 v" + next.version);
        button.setOnClickListener(v -> {
            dialog.dismiss();
            ui.updates.download(next);
        });
    }

    /** Shared by the home settings and the live remote panel. Only the latter owns a pointer. */
    static void sensitivity(MainActivity ui, LinearLayout row, int ink, int accent, int track,
                            IntConsumer live) {
        int initial = SessionPreferences.sensitivity(ui);
        if (live != null) live.accept(initial);
        LinearLayout caption = ui.stack(true);
        ui.add(caption, ui.label("鼠标灵敏度", 13, ink, true), 0);
        TextView value = ui.label(initial + "%", 13, accent, true);
        value.setFontFeatureSettings("tnum");
        ui.add(caption, value, 0);
        row.addView(caption, WRAP, WRAP);

        int step = TouchGesture.SPEED_STEP;
        SeekBar bar = new SeekBar(ui);
        bar.setMax(TouchGesture.MAX_SPEED / step);
        bar.setMin(TouchGesture.MIN_SPEED / step);
        bar.setProgress(initial / step);
        bar.setKeyProgressIncrement(1);
        bar.setContentDescription("鼠标灵敏度，仅用于远程触控板和快捷操作");
        if (android.os.Build.VERSION.SDK_INT >= 30) bar.setStateDescription(value.getText());
        bar.setThumbTintList(ColorStateList.valueOf(accent));
        bar.setProgressTintList(ColorStateList.valueOf(accent));
        bar.setProgressBackgroundTintList(ColorStateList.valueOf(track));
        ui.share(row, bar);
        bar.getLayoutParams().height = ui.dp(48);
        TextView reset = ui.button("复位", 0, accent, () -> bar.setProgress(TouchGesture.DEFAULT_SPEED / step));
        reset.setTextSize(13);
        reset.setContentDescription("鼠标灵敏度恢复为 100%");
        row.addView(reset, WRAP, WRAP);

        bar.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            private boolean dragging;

            @Override public void onStartTrackingTouch(SeekBar s) { dragging = true; }
            @Override public void onStopTrackingTouch(SeekBar s) {
                dragging = false;
                SessionPreferences.rememberSensitivity(ui, s.getProgress() * step);
            }
            @Override public void onProgressChanged(SeekBar s, int progress, boolean fromUser) {
                int percent = progress * step;
                value.setText(percent + "%");
                if (android.os.Build.VERSION.SDK_INT >= 30) s.setStateDescription(value.getText());
                if (live != null) live.accept(percent);
                // A reset, keyboard step or accessibility action has no finger-up event.
                if (!dragging) SessionPreferences.rememberSensitivity(ui, percent);
            }
        });
    }

    private void replace(SessionPreferences next) {
        next.save(ui);
        dialog.dismiss();
        if (saved.theme != next.theme) ui.themeChanged();
        show(ui);
    }

    static LinearLayout qualityTitle(MainActivity ui, String title, String hint, int ink, int muted) {
        LinearLayout group = ui.stack(true);
        group.setPadding(ui.dp(24), ui.dp(18), ui.dp(24), ui.dp(8));
        ui.add(group, ui.label(title, 20, ink, true), 0);
        ui.add(group, ui.label(hint, 13, muted, false), 4);
        return group;
    }

    static void showQuality(MainActivity ui, AlertDialog picker, int surface, int accent) {
        ui.present(picker);
        Window window = picker.getWindow();
        if (window == null) return;
        int available = ui.getResources().getDisplayMetrics().widthPixels - ui.dp(24);
        window.setBackgroundDrawable(ui.shape(surface, 22));
        window.setLayout(Math.min(ui.dp(460), Math.max(1, available)), WRAP);
        picker.getButton(AlertDialog.BUTTON_NEGATIVE).setTextColor(accent);
        picker.getListView().setDivider(null);
    }

    private void chooseQuality() {
        Mode[] choices = Mode.startupChoices();
        String[] titles = new String[choices.length];
        int selected = 0;
        for (int i = 0; i < choices.length; i++) {
            titles[i] = choices[i] == Mode.ORIGINAL ? "原画 · 沿用电脑画质" : choices[i].title;
            if (saved.quality == choices[i]) selected = i;
        }
        dialog.dismiss();
        AlertDialog picker = new AlertDialog.Builder(ui, colors.dialogTheme)
                .setCustomTitle(qualityTitle(ui, "默认画质", "已单独设置过画质的电脑会保留原选择。", colors.ink, colors.muted))
                .setSingleChoiceItems(titles, selected, (d, which) -> {
                    SessionPreferences now = SessionPreferences.read(ui);
                    new SessionPreferences(now.theme, choices[which], now.trackpad, now.awake, now.stats).save(ui);
                    d.dismiss();
                    show(ui);
                }).setNegativeButton("取消", (d, i) -> show(ui))
                .setOnCancelListener(d -> show(ui)).create();
        showQuality(ui, picker, colors.paper, colors.accent);
    }

    private void reset() {
        dialog.dismiss();
        ui.present(new AlertDialog.Builder(ui, colors.dialogTheme).setTitle("恢复默认设置？")
                .setMessage("重置画质、HDR 转换、缩放、鼠标布局、手动连接方式和端口等偏好。账号、设备和配对记录都会保留。")
                .setPositiveButton("恢复", (d, i) -> {
                    SessionPreferences.resetDisplay(ui);
                    SessionPreferences.resetQuality(ui);
                    SessionPreferences.resetInput(ui);
                    ui.resetManualPreferences();
                    SessionPreferences.rememberPreconnect(ui, true, false);
                    replace(SessionPreferences.DEFAULTS);
                })
                .setNegativeButton("取消", (d, i) -> show(ui))
                .setOnCancelListener(d -> show(ui)).create());
    }

    private LinearLayout track() {
        LinearLayout track = ui.stack(false);
        track.setBaselineAligned(false);
        track.setBackground(ui.shape(colors.background, 14));
        return track;
    }

    private void style(TextView choice, boolean selected) {
        choice.setSelected(selected);
        choice.setTextColor(selected ? Color.WHITE : colors.muted);
        choice.setBackground(new RippleDrawable(ColorStateList.valueOf(0x304d70ff),
                new InsetDrawable(ui.shape(selected ? colors.primary : Color.TRANSPARENT, 11), ui.dp(3)), null));
    }

    private void highlight(LinearLayout track, int selected) {
        for (int i = 0; i < track.getChildCount(); i++) {
            style((TextView) track.getChildAt(i), selected == i);
        }
    }

    private TextView segment(String label, boolean selected, Runnable action) {
        TextView choice = ui.button(label, 0, colors.muted, action);
        choice.setTextSize(14);
        style(choice, selected);
        choice.setPadding(ui.dp(3), ui.dp(7), ui.dp(3), ui.dp(7));
        return choice;
    }

    private LinearLayout section(LinearLayout body, String label) {
        TextView caption = ui.label(label, 13, colors.muted, true);
        caption.setPadding(ui.dp(5), 0, 0, 0);
        ui.add(body, caption, 13);
        LinearLayout box = ui.stack(true);
        GradientDrawable card = ui.shape(colors.paper, 18);
        card.setStroke(ui.dp(1), colors.edge);
        box.setBackground(card);
        box.setPadding(ui.dp(13), ui.dp(10), ui.dp(13), ui.dp(10));
        ui.add(body, box, 7);
        return box;
    }

    private void line(LinearLayout parent) {
        View divider = new View(ui);
        divider.setBackgroundColor(colors.edge);
        parent.addView(divider, FILL, Math.max(1, ui.dp(1)));
    }

    private Switch toggle(LinearLayout box, String label, boolean checked) {
        Switch control = new Switch(ui);
        control.setText(label);
        control.setTextColor(colors.ink);
        control.setTextSize(16);
        control.setGravity(Gravity.CENTER_VERTICAL);
        control.setMinimumHeight(ui.dp(52));
        control.setSwitchPadding(ui.dp(10));
        int[][] states = {{android.R.attr.state_checked}, {}};
        control.setThumbTintList(new ColorStateList(states, new int[]{colors.accent, colors.muted}));
        control.setTrackTintList(new ColorStateList(states, new int[]{
                (colors.accent & 0xffffff) | 0x55000000, colors.edge}));
        control.setChecked(checked);
        ui.add(box, control, 0);
        return control;
    }

    private void toggle(LinearLayout box, String label, boolean checked, boolean awake) {
        toggle(box, label, checked).setOnCheckedChangeListener((v, on) -> {
            SessionPreferences now = SessionPreferences.read(ui);
            new SessionPreferences(now.theme, now.quality, now.trackpad,
                    awake ? on : now.awake, awake ? now.stats : on).save(ui);
        });
    }
}
