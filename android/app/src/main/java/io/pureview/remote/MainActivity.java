package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.content.res.ColorStateList;
import android.os.Build;
import android.os.Bundle;
import android.text.InputFilter;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowManager;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import com.google.zxing.integration.android.IntentIntegrator;
import com.google.zxing.integration.android.IntentResult;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;

public final class MainActivity extends Activity {
    static final int BG = 0xff0b101c, PANEL = 0xff151e32, SURFACE = 0xff202e4b;
    static final int WHITE = 0xffedf2ff, FADED = 0xffadbcd8, MINT = 0xff72e9ce;
    static final int BLUE = 0xff94b2ff, PRIMARY = 0xff4559df, WARN = 0xffffbea2;
    static final int FILL = -1, WRAP = -2;
    private static final String LAST = "paired";
    private Pairing target;
    private String method;
    private SharedPreferences preferences;
    private FrameLayout root;
    private EditText secret;
    private ControlScreen control;
    private AccountPanel directory;
    private TextView status;
    private AlertDialog dialog;

    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((v, insets) -> {
                android.graphics.Insets pad = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                v.setPadding(pad.left, pad.top, pad.right, pad.bottom);
                return insets;
            });
        }
        setContentView(root);
        preferences = getPreferences(MODE_PRIVATE);
        directory = new AccountPanel(this);
        try { target = Pairing.parse(preferences.getString(LAST, "")); }
        catch (IllegalArgumentException ignored) { target = null; }
        home("");
    }

    int dp(int n) { return Math.round(getResources().getDisplayMetrics().density * n); }

    GradientDrawable shape(int color, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(radius));
        return shape;
    }

    LinearLayout stack(boolean vertical) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(vertical ? LinearLayout.VERTICAL : LinearLayout.HORIZONTAL);
        if (!vertical) box.setGravity(Gravity.CENTER_VERTICAL);
        return box;
    }

    TextView label(String title, int size, int color, boolean bold) {
        TextView v = new TextView(this);
        v.setText(title);
        v.setTextColor(color);
        v.setTextSize(size);
        v.setLineSpacing(dp(2), 1);
        if (bold) v.setTypeface(Typeface.DEFAULT_BOLD);
        return v;
    }

    TextView button(String title, int color, int ink, Runnable click) {
        TextView v = label(title, 15, ink, true);
        v.setGravity(Gravity.CENTER);
        v.setMinHeight(dp(48));
        v.setPadding(dp(10), dp(6), dp(10), dp(6));
        v.setFocusable(true);
        v.setBackground(new RippleDrawable(ColorStateList.valueOf(0x33ffffff), shape(color, 13), null));
        v.setOnClickListener(ignored -> click.run());
        v.setAccessibilityDelegate(new View.AccessibilityDelegate() {
            @Override public void onInitializeAccessibilityNodeInfo(View host,
                    android.view.accessibility.AccessibilityNodeInfo info) {
                super.onInitializeAccessibilityNodeInfo(host, info);
                info.setClassName("android.widget.Button");
            }
        });
        return v;
    }

    void add(LinearLayout parent, View child, int gap) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(FILL, WRAP);
        p.topMargin = dp(gap);
        parent.addView(child, p);
    }

    void share(LinearLayout row, View child) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(0, WRAP, 1);
        if (row.getChildCount() > 0) p.leftMargin = dp(6);
        row.addView(child, p);
    }

    EditText field(String hint, boolean hidden, int limit) {
        EditText box = new EditText(this);
        box.setInputType(InputType.TYPE_CLASS_TEXT | (hidden
                ? InputType.TYPE_TEXT_VARIATION_PASSWORD
                : InputType.TYPE_TEXT_FLAG_MULTI_LINE));
        box.setHint(hint);
        box.setHintTextColor(FADED);
        box.setTextColor(WHITE);
        box.setTextSize(16);
        box.setBackground(shape(BG, 12));
        box.setPadding(dp(14), dp(14), dp(14), dp(14));
        box.setSaveEnabled(false);
        box.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        box.setImeOptions(EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING | EditorInfo.IME_ACTION_DONE);
        box.setFilters(new InputFilter[]{new InputFilter.LengthFilter(limit)});
        return box;
    }

    private void home(String message) {
        root.removeAllViews();
        ScrollView scroll = new ScrollView(this);
        root.addView(scroll, FILL, FILL);
        LinearLayout body = stack(true);
        body.setPadding(dp(22), dp(28), dp(22), dp(20));
        scroll.addView(body, new FrameLayout.LayoutParams(FILL, WRAP));
        LinearLayout brand = stack(false);
        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.icon);
        logo.setClipToOutline(true);
        logo.setBackground(shape(PANEL, 13));
        brand.addView(logo, dp(45), dp(45));
        share(brand, label(" PureView", 23, WHITE, true));
        brand.addView(button("我的设备", SURFACE, BLUE, directory::show));
        add(body, brand, 0);

        add(body, label(target == null ? "连接你的电脑" : "远程控制", 28, WHITE, true), 30);
        add(body, label("点击电脑端的「扫码」。使用手机流量时，请选择「手机流量 · 内置组网」。", 15, FADED, false), 6);
        LinearLayout pair = stack(false);
        share(pair, button("扫码配对", target == null ? PRIMARY : SURFACE, WHITE, this::scan));
        share(pair, button("粘贴链接", SURFACE, BLUE, this::paste));
        add(body, pair, 18);

        LinearLayout card = stack(true);
        card.setPadding(dp(18), dp(15), dp(18), dp(18));
        card.setBackground(shape(PANEL, 22));
        add(body, card, 18);
        if (target == null) {
            add(card, label("首次使用", 18, WHITE, true), 2);
            add(card, label("01    在你的电脑上开启被控服务。\n\n02    扫码后核对设备码，用连接密码或授权码验证。\n\n03    连接成功后，横屏操作更方便。", 15, FADED, false), 16);
        } else {
            LinearLayout head = stack(false);
            share(head, label(target.mesh ? "跨网  ·  EasyTier" : "局域网  ·  Wi-Fi", 14, MINT, true));
            head.addView(button("移除", PANEL, FADED, () -> {
                target = null;
                preferences.edit().remove(LAST).apply();
                home("");
            }));
            add(card, head, 0);
            String id = target.deviceId;
            if (id.length() == 8) id = id.substring(0, 4) + " " + id.substring(4);
            add(card, label(id, 24, WHITE, true), 0);
            add(card, label("请核对电脑设备码，仅使用可信配对链接。", 13, FADED, false), 4);
            LinearLayout modes = stack(false);
            add(card, modes, 18);
            secret = field("", true, 256);
            secret.setSingleLine(true);
            secret.setOnEditorActionListener((v, action, event) -> {
                if (action != EditorInfo.IME_ACTION_DONE) return false;
                startControl();
                return true;
            });
            add(card, secret, 12);
            showModes(modes, target.token.isEmpty() ? "password" : "token");
            add(card, button("连接电脑   →", PRIMARY, WHITE, this::startControl), 12);
        }
        status = label(message, 14, WARN, false);
        add(body, status, 10);
        add(body, label("只记住上次连通的设备地址、设备码和证书指纹。连接密码和授权码不会保存。跨网串流会使用手机流量。", 13, FADED, false), 8);
        add(body, button("内置组网与开源许可", BG, BLUE, this::license), 14);
    }

    private void showModes(LinearLayout row, String selected) {
        method = selected;
        secret.setText("");
        secret.setVisibility("token".equals(method) ? View.GONE : View.VISIBLE);
        secret.setHint("password".equals(method) ? "输入电脑端的连接密码" : "输入电脑端当前授权码");
        row.removeAllViews();
        if (!target.token.isEmpty()) mode(row, "token", "扫码");
        mode(row, "password", "密码");
        mode(row, "pin", "授权码");
    }

    private void mode(LinearLayout row, String key, String title) {
        boolean active = key.equals(method);
        TextView v = button(title, active ? 0xff30457a : PANEL, active ? WHITE : FADED,
                () -> showModes(row, key));
        v.setSelected(active);
        share(row, v);
    }

    private void scan() {
        new IntentIntegrator(this).setDesiredBarcodeFormats(IntentIntegrator.QR_CODE)
                .setPrompt("扫描 PureView 电脑端的二维码").setOrientationLocked(false)
                .setBeepEnabled(false).setBarcodeImageEnabled(false).initiateScan();
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        if (directory.result(request, result, data)) return;
        IntentResult scanned = IntentIntegrator.parseActivityResult(request, result, data);
        if (scanned == null) { super.onActivityResult(request, result, data); return; }
        if (scanned.getContents() != null) pair(scanned.getContents());
    }

    private void paste() {
        ClipboardManager clipboard = getSystemService(ClipboardManager.class);
        ClipData clip = clipboard == null ? null : clipboard.getPrimaryClip();
        CharSequence value = clip == null || clip.getItemCount() == 0 ? null : clip.getItemAt(0).getText();
        pair(value == null ? "" : value.toString());
    }

    private void pair(String link) {
        try {
            target = Pairing.parse(link);
            home("");
        } catch (IllegalArgumentException invalid) {
            status.setText("请使用新版 PureView 电脑端的跨网或局域网配对链接。");
        }
    }

    Pairing known(String id) {
        try {
            Pairing pc = Pairing.parse(preferences.getString(LAST, ""));
            if (pc.deviceId.equals(id)) return pc;
        } catch (IllegalArgumentException ignored) {}
        return null;
    }

    void fromDirectory(Pairing pc) {
        if (control != null) return;
        target = pc;
        home("");
    }

    void remember(Pairing pc) {
        String link = "https://" + pc.host + ":" + pc.port + "/#pvpin=" + pc.pin
                + "&did=" + pc.deviceId + (pc.mesh ? "&mesh=1" : "");
        preferences.edit().putString(LAST, link).apply();
        target = Pairing.parse(link);
    }

    private void startControl() {
        if (control != null || target == null) return;
        String value = "token".equals(method) ? target.token : secret.getText().toString();
        if (value.isEmpty()) { secret.setError(secret.getHint()); return; }
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(root.getWindowToken(), 0);
        secret.setText("");
        root.removeAllViews();
        control = new ControlScreen(this, target);
        control.open(root, method, value);
    }

    boolean active(ControlScreen page) { return page == control; }

    void disconnect(ControlScreen page, String reason) {
        if (page == null || !active(page)) return;
        control = null;
        if (dialog != null) dialog.dismiss();
        page.close();
        home(reason);
    }

    void present(AlertDialog window) {
        dialog = window;
        window.setOnDismissListener(d -> { if (dialog == window) dialog = null; });
        window.getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        window.show();
    }

    private void license() {
        StringBuilder text = new StringBuilder("跨网仅转发本次远控连接。切到后台或断开时，内置组网随之关闭。\n\n");
        try (BufferedReader r = new BufferedReader(new InputStreamReader(
                getAssets().open("easytier.txt"), StandardCharsets.UTF_8))) {
            for (String line; (line = r.readLine()) != null;) text.append(line).append('\n');
        } catch (IOException missing) { text.append("https://github.com/EasyTier/EasyTier"); }
        present(new AlertDialog.Builder(this).setTitle("EasyTier").setMessage(text)
                .setPositiveButton("关闭", null).create());
    }

    @Override public void onBackPressed() {
        if (control != null) disconnect(control, "已断开连接。");
        else super.onBackPressed();
    }

    @Override protected void onPause() {
        if (control != null) control.releaseInput();
        super.onPause();
    }

    @Override protected void onStop() {
        disconnect(control, "已在进入后台时断开连接。");
        if (secret != null) secret.setText("");
        super.onStop();
    }

    @Override protected void onDestroy() {
        directory.close();
        if (control != null) control.close();
        control = null;
        if (dialog != null) dialog.dismiss();
        super.onDestroy();
    }
}
