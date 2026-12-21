package io.pureview.remote;

import android.app.AlertDialog;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;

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
        TextView title = ui.label("设置", 23, colors.ink, true);
        title.setPadding(ui.dp(5), 0, 0, 0);
        ui.share(header, title);
        header.addView(ui.button("完成", colors.background, colors.accent, dialog::dismiss));
        ui.add(page, header, 0);
        ScrollView scroll = new ScrollView(ui);
        LinearLayout body = ui.stack(true);
        scroll.addView(body);
        page.addView(scroll, new LinearLayout.LayoutParams(FILL, WRAP, 1f));
        LinearLayout appearance = section(body, "外观");
        LinearLayout themes = ui.stack(false);
        themes.setBaselineAligned(false);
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
        TextView value = ui.label(saved.quality.title.split(" · ")[0] + "  ›", 15, colors.accent, true);
        quality.addView(value);
        quality.setFocusable(true);
        quality.setOnClickListener(v -> chooseQuality());
        ui.add(session, quality, 0);
        line(session);
        ui.add(session, ui.label("操作方式", 16, colors.ink, true), 13);
        LinearLayout input = ui.stack(false);
        input.setBaselineAligned(false);
        int selected = SessionPreferences.shortcuts(ui) ? 2 : saved.trackpad ? 1 : 0;
        String[] choices = {"直接触控", "触控板", "快捷操作"};
        for (int i = 0; i < choices.length; i++) {
            int index = i;
            ui.share(input, segment(choices[i], selected == i, () -> {
                if (index == selected) return;
                SessionPreferences.rememberInput(ui, index == 2 ? saved.trackpad : index == 1, index == 2);
                dialog.dismiss();
                show(ui);
            }));
        }
        ui.add(session, input, 12);
        ui.add(session, ui.label("指针大小", 16, colors.ink, true), 13);
        LinearLayout sizes = ui.stack(false);
        sizes.setBaselineAligned(false);
        String[] sizeNames = {"小", "中", "大"};
        int cursor = SessionPreferences.cursorSize(ui);
        for (int i = 0; i < sizeNames.length; i++) {
            int index = i;
            ui.share(sizes, segment(sizeNames[i], cursor == i, () -> {
                SessionPreferences.rememberCursorSize(ui, index);
                for (int j = 0; j < sizes.getChildCount(); j++) {
                    TextView option = (TextView) sizes.getChildAt(j);
                    option.setSelected(index == j);
                    option.setTextColor(index == j ? Color.WHITE : colors.accent);
                    option.setBackground(ui.shape(index == j ? colors.primary : colors.tint, 13));
                }
            }));
        }
        ui.add(session, sizes, 10);

        LinearLayout display = section(body, "远控显示");
        toggle(display, "保持屏幕常亮", saved.awake, true);
        line(display);
        toggle(display, "显示性能数据", saved.stats, false);

        TextView reset = ui.button("恢复默认设置", colors.background, colors.accent, this::reset);
        ui.add(body, reset, 14);
        ui.present(dialog);
        Window window = dialog.getWindow();
        if (window != null) {
            window.setBackgroundDrawable(new ColorDrawable(Color.TRANSPARENT));
            int width = ui.getResources().getDisplayMetrics().widthPixels;
            window.setLayout(Math.min(ui.dp(452), width - ui.dp(24)), WRAP);
        }
    }

    private void replace(SessionPreferences next) {
        next.save(ui);
        dialog.dismiss();
        if (saved.theme != next.theme) ui.themeChanged();
        show(ui);
    }

    private void chooseQuality() {
        Mode[] choices = {Mode.ORIGINAL, Mode.SMART, Mode.ECONOMY, Mode.BALANCED, Mode.QHD, Mode.UHD, Mode.COMPATIBLE};
        String[] titles = new String[choices.length];
        int selected = 0;
        for (int i = 0; i < choices.length; i++) {
            titles[i] = choices[i] == Mode.ORIGINAL ? "原画 · 沿用电脑画质" : choices[i].title;
            if (saved.quality == choices[i]) selected = i;
        }
        dialog.dismiss();
        AlertDialog picker = new AlertDialog.Builder(ui, colors.dialogTheme).setTitle("默认画质")
                .setSingleChoiceItems(titles, selected, (d, which) -> {
                    SessionPreferences now = SessionPreferences.read(ui);
                    new SessionPreferences(now.theme, choices[which], now.trackpad, now.awake, now.stats).save(ui);
                    d.dismiss();
                    show(ui);
                }).setNegativeButton("取消", (d, i) -> show(ui))
                .setOnCancelListener(d -> show(ui)).create();
        ui.present(picker);
    }

    private void reset() {
        dialog.dismiss();
        ui.present(new AlertDialog.Builder(ui, colors.dialogTheme).setTitle("恢复默认设置？")
                .setMessage("重置本页偏好、鼠标布局和画面显示方式。账号、设备和配对记录都会保留。")
                .setPositiveButton("恢复", (d, i) -> {
                    SessionPreferences.resetDisplay(ui);
                    SessionPreferences.resetInput(ui);
                    replace(SessionPreferences.DEFAULTS);
                })
                .setNegativeButton("取消", (d, i) -> show(ui))
                .setOnCancelListener(d -> show(ui)).create());
    }

    private TextView segment(String label, boolean selected, Runnable action) {
        TextView choice = ui.button(label, selected ? colors.primary : colors.tint,
                selected ? Color.WHITE : colors.accent, action);
        choice.setTextSize(14);
        choice.setSelected(selected);
        choice.setPadding(ui.dp(3), ui.dp(7), ui.dp(3), ui.dp(7));
        return choice;
    }

    private LinearLayout section(LinearLayout body, String label) {
        TextView caption = ui.label(label, 13, colors.muted, true);
        caption.setPadding(ui.dp(5), 0, 0, 0);
        ui.add(body, caption, 13);
        LinearLayout box = ui.stack(true);
        box.setBackground(ui.shape(colors.paper, 17));
        box.setPadding(ui.dp(13), ui.dp(10), ui.dp(13), ui.dp(10));
        ui.add(body, box, 7);
        return box;
    }

    private void line(LinearLayout parent) {
        View divider = new View(ui);
        divider.setBackgroundColor(colors.edge);
        parent.addView(divider, FILL, Math.max(1, ui.dp(1)));
    }

    private void toggle(LinearLayout box, String label, boolean checked, boolean awake) {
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
        control.setOnCheckedChangeListener((v, on) -> {
            SessionPreferences now = SessionPreferences.read(ui);
            new SessionPreferences(now.theme, now.quality, now.trackpad,
                    awake ? on : now.awake, awake ? now.stats : on).save(ui);
        });
        ui.add(box, control, 0);
    }
}
