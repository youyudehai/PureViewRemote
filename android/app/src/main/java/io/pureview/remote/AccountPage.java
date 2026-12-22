package io.pureview.remote;

import android.content.res.ColorStateList;
import android.graphics.drawable.RippleDrawable;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import static io.pureview.remote.MainActivity.FILL;
import static io.pureview.remote.MainActivity.WRAP;

/** Account information and its child pages share one scroll area above the tab bar. */
final class AccountPage extends ScrollView {
    enum Section { INFO, CONFIGURE, REMOVE, WAITING, PROGRESS }

    private final MainActivity ui;
    private final HomeTheme theme;
    private final LinearLayout content;
    private Section section;

    AccountPage(MainActivity ui) {
        super(ui);
        this.ui = ui;
        theme = ui.theme();
        setVerticalScrollBarEnabled(false);
        content = ui.stack(true);
        content.setPadding(ui.dp(18), ui.dp(14), ui.dp(18), ui.dp(24));
        addView(content, new FrameLayout.LayoutParams(FILL, WRAP));
    }

    Section section() { return section; }

    void begin(Section next, String title, Runnable back) {
        section = next;
        content.removeAllViews();
        scrollTo(0, 0);
        if (next == Section.INFO) {
            ui.addPageHeading(content, title);
            ui.add(content, ui.profile().card(), 16);
            return;
        }
        LinearLayout header = ui.stack(false);
        header.setMinimumHeight(ui.dp(48));
        if (back != null) header.addView(ui.button("‹  返回", theme.tint, theme.accent, back));
        TextView heading = ui.label(title, back == null ? 25 : 21, theme.ink, true);
        if (back != null) heading.setGravity(Gravity.END);
        ui.share(header, heading);
        ui.add(content, header, 0);
    }

    LinearLayout card() {
        LinearLayout card = ui.stack(true);
        card.setPadding(ui.dp(18), ui.dp(12), ui.dp(18), ui.dp(14));
        card.setBackground(ui.sheet());
        ui.add(content, card, 14);
        return card;
    }

    void accountStatus(LinearLayout card, boolean loggedIn, boolean available, String directory, int devices) {
        LinearLayout row = ui.stack(false);
        TextView title = ui.label("微软账号", 18, theme.ink, true);
        title.setCompoundDrawablesRelativeWithIntrinsicBounds(ui.icon(R.drawable.home_cloud, theme.accent),
                null, null, null);
        title.setCompoundDrawablePadding(ui.dp(10));
        ui.share(row, title);
        String state = !loggedIn ? "未登录" : available ? "已登录" : "已保存登录信息";
        TextView badge = ui.label(state, 13, loggedIn && available ? theme.online : theme.muted, true);
        badge.setBackground(ui.shape(loggedIn && available ? theme.positive : theme.background, 16));
        badge.setPadding(ui.dp(10), ui.dp(5), ui.dp(10), ui.dp(5));
        row.addView(badge);
        ui.add(card, row, 3);
        if (!directory.isEmpty()) {
            String count = available ? "  ·  " + devices + " 台设备" : "";
            ui.add(card, ui.label(directory + count, 14, theme.muted, false), 8);
        }
    }

    void link(LinearLayout group, int icon, String title, int color, Runnable click) {
        if (group.getChildCount() > 0) {
            View divider = new View(ui);
            divider.setBackgroundColor(theme.edge);
            group.addView(divider, FILL, ui.dp(1));
        }
        LinearLayout row = ui.stack(false);
        row.setMinimumHeight(ui.dp(56));
        row.setOnClickListener(v -> click.run());
        row.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        row.setBackground(new RippleDrawable(ColorStateList.valueOf(0x183c5bff), ui.shape(theme.paper, 10), null));
        TextView button = ui.button(title, theme.paper, color, click);
        button.setCompoundDrawablesRelativeWithIntrinsicBounds(
                ui.icon(icon, color == theme.warning ? color : theme.accent), null, null, null);
        button.setCompoundDrawablePadding(ui.dp(12));
        button.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
        button.setPadding(0, ui.dp(6), ui.dp(6), ui.dp(6));
        ui.share(row, button);
        row.addView(ui.label("›", 21, theme.muted, false));
        ui.add(group, row, 0);
    }
}
