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
import android.text.Editable;
import android.text.InputFilter;
import android.text.InputType;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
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
    private static final String RECENT = "recentPairings";
    private RecentPairings recent;
    private EditText deviceIdField, portField;
    private String draftId = "", draftPort = "", draftMethod = "pin";
    private Pairing target;
    private String method;
    private SharedPreferences preferences;
    private FrameLayout root;
    private EditText secret;
    private ControlScreen control;
    private boolean resumed;
    private AccountPanel directory;
    private TextView status;
    private AlertDialog dialog;
    private boolean privateDialog;
    private final TextWatcher protectInput = new TextWatcher() {
        @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
        @Override public void onTextChanged(CharSequence s, int start, int before, int count) {
            refreshScreenProtection();
        }
        @Override public void afterTextChanged(Editable s) {}
    };

    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        if (Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(false);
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
        recent = new RecentPairings(preferences.getString(RECENT, ""), preferences.getString(LAST, ""));
        if (!recent.all().isEmpty()) target = recent.all().get(0);
        if (preferences.contains(LAST)) saveRecent();
        home("");
        if (!receiveLogin(getIntent())) directory.restorePending();
    }

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        receiveLogin(intent);
    }

    private boolean receiveLogin(Intent intent) {
        if (intent == null || !Intent.ACTION_VIEW.equals(intent.getAction())
                || intent.getData() == null || !"msauth".equals(intent.getScheme())) return false;
        // Do not retain the URL as this activity's launch intent.
        String callback = intent.getDataString();
        intent.setData(null);
        setIntent(new Intent(this, MainActivity.class));
        if (control != null || (intent.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0) return false;
        return directory.redirect(callback);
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
        if (click != null) v.setOnClickListener(ignored -> click.run());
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
        if (secret != null) {
            secret.removeTextChangedListener(protectInput);
            secret.setText("");
        }
        if (deviceIdField != null) deviceIdField.removeTextChangedListener(protectInput);
        secret = deviceIdField = portField = null;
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

        status = label(message, 14, WARN, false);
        status.setVisibility(message.isEmpty() ? View.GONE : View.VISIBLE);
        add(body, status, 10);

        LinearLayout card = stack(true);
        card.setPadding(dp(18), dp(15), dp(18), dp(18));
        card.setBackground(shape(PANEL, 22));
        add(body, card, 15);
        if (target == null) {
            LinearLayout line = stack(false);
            share(line, label("配对码连接", 18, WHITE, true));
            portField = field("电脑端口，默认 8443", false, 5);
            portField.setSingleLine(true);
            portField.setInputType(InputType.TYPE_CLASS_NUMBER);
            portField.setText(draftPort);
            portField.setVisibility(draftPort.isEmpty() ? View.GONE : View.VISIBLE);
            TextView portButton = button(draftPort.isEmpty() ? "端口设置" : "使用默认", PANEL, BLUE, null);
            portButton.setOnClickListener(view -> {
                boolean visible = portField.getVisibility() == View.VISIBLE;
                if (visible) {
                    portField.setText("");
                    portField.setError(null);
                }
                portField.setVisibility(visible ? View.GONE : View.VISIBLE);
                if (!visible) portField.requestFocus();
                portButton.setText(visible ? "端口设置" : "使用默认");
            });
            line.addView(portButton);
            add(card, line, 0);
            deviceIdField = field("电脑上的 8 位设备码", false, 32);
            deviceIdField.setSingleLine(true);
            deviceIdField.setRawInputType(InputType.TYPE_CLASS_NUMBER);
            deviceIdField.setImeOptions(EditorInfo.IME_ACTION_NEXT | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING);
            deviceIdField.setText(draftId);
            deviceIdField.addTextChangedListener(protectInput);
            add(card, deviceIdField, 6);
            add(card, portField, 8);
        } else {
            LinearLayout head = stack(false);
            share(head, label(target.mesh ? "跨网  ·  EasyTier" : "局域网  ·  Wi-Fi", 14, MINT, true));
            head.addView(button("移除", PANEL, FADED, () -> {
                remove(target);
            }));
            add(card, head, 0);
            String id = target.deviceId;
            if (id.length() == 8) id = id.substring(0, 4) + " " + id.substring(4);
            add(card, label(id, 24, WHITE, true), 0);
            add(card, label("请核对电脑设备码。", 13, FADED, false), 4);
        }
        LinearLayout modes = stack(false);
        add(card, modes, 14);
        secret = field("", true, 256);
        secret.setSingleLine(true);
        secret.addTextChangedListener(protectInput);
        secret.setOnEditorActionListener((v, action, event) -> {
            if (action != EditorInfo.IME_ACTION_DONE) return false;
            startControl();
            return true;
        });
        add(card, secret, 10);
        showModes(modes, target == null ? draftMethod : target.token.isEmpty() ? "password" : "token");
        add(card, button("连接电脑   →", PRIMARY, WHITE, this::startControl), 12);
        if (target != null) add(body, button("使用配对码连接其他电脑", SURFACE, MINT, () -> fromDeviceId("")), 10);
        LinearLayout pair = stack(false);
        share(pair, button("扫码配对", SURFACE, WHITE, this::scan));
        share(pair, button("粘贴链接或令牌", SURFACE, BLUE, this::paste));
        add(body, pair, 10);
        if (!recent.all().isEmpty())
            add(body, button("已配对电脑   ·   " + recent.all().size(), PANEL, MINT, this::history), 10);
        add(body, button("登录微软账号", PANEL, WHITE, directory::signIn), 10);
        add(body, label("使用与电脑相同的微软账号同步设备。更改同步目录或选择 OneDrive 文件，请打开「我的设备」。", 13, FADED, false), 8);
        add(body, label("本机仅保存最近 32 台电脑的地址、设备码和证书指纹。连接密码和授权码不保存。跨网串流会使用手机流量。", 13, FADED, false), 8);
        add(body, button("内置组网与开源许可", BG, BLUE, this::license), 14);
    }

    private void showModes(LinearLayout row, String selected) {
        method = selected;
        secret.setText("");
        secret.setError(null);
        secret.setVisibility("token".equals(method) ? View.GONE : View.VISIBLE);
        secret.setHint("password".equals(method) ? "电脑端设置的连接密码" : "电脑端当前授权码");
        row.removeAllViews();
        if (target != null && !target.token.isEmpty()) mode(row, "token", "扫码");
        mode(row, "pin", "授权码");
        mode(row, "password", "连接密码");
        refreshScreenProtection();
    }

    private void mode(LinearLayout row, String key, String title) {
        boolean active = key.equals(method);
        TextView v = button(title, active ? 0xff30457a : PANEL, active ? WHITE : FADED,
                () -> {
                    if (key.equals(method)) return;
                    status.setVisibility(View.GONE);
                    showModes(row, key);
                });
        v.setSelected(active);
        v.setPadding(dp(5), dp(6), dp(5), dp(6));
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
        String text = value == null || value.length() > 320 ? "" : value.toString();
        String[] token = DeviceCode.token(text);
        if (token != null) {
            fromDeviceId(token[0]);
            secret.setText(token[1]);
            notice("已填入授权码。请核对设备码后再连接。");
        } else pair(text);
    }

    private void pair(String link) {
        try {
            fromDirectory(Pairing.parse(link));
        } catch (IllegalArgumentException invalid) {
            notice("请使用电脑端复制的配对链接或 PV 连接令牌。");
        }
    }

    private void notice(String text) {
        status.setText(text);
        status.setVisibility(View.VISIBLE);
        TextView current = status;
        current.post(() -> current.requestRectangleOnScreen(new android.graphics.Rect(0, 0,
                current.getWidth(), current.getHeight())));
    }

    Pairing known(String id) { return recent.known(id); }

    void fromDeviceId(String id) {
        if (control != null) return;
        target = null;
        draftId = id;
        draftPort = "";
        draftMethod = "pin";
        home("");
    }

    void fromDirectory(Pairing pc) {
        if (control != null) return;
        Pairing previous = known(pc.deviceId);
        if (previous != null && !previous.pin.equals(pc.pin)) {
            notice("电脑证书已变更。请向机主核实，更换证书后需移除旧配对才能重新配对。");
            return;
        }
        target = pc;
        home("");
    }

    /** Only called for a freshly verified, host-issued grant. Do not put the
     * credentials in the manual form, preferences or pairing history. */
    void fromAccount(Pairing pc, String seed, String meshSecret) {
        if (control != null || isFinishing() || isDestroyed()) return;
        if (!resumed) {
            notice("已停止后台连接，请在「我的设备」重新选择电脑。");
            return;
        }
        String grant = seed != null && seed.length() == 64 && meshSecret != null && meshSecret.length() == 24
                ? seed + meshSecret : null;
        if (!AuthProof.validAccount(pc, grant)) {
            notice("本次账号授权无效，请刷新设备列表后重试。");
            return;
        }
        Pairing previous = known(pc.deviceId);
        if (previous != null && !previous.pin.equals(pc.pin)) {
            notice("电脑证书与已配对记录不一致，已停止账号连接。请先核实电脑身份。");
            return;
        }
        openControl(pc, null, "account", grant);
    }

    private void saveRecent() {
        preferences.edit().putString(RECENT, recent.encode()).remove(LAST).apply();
    }

    void remember(Pairing pc) {
        recent.remember(pc);
        saveRecent();
        target = recent.known(pc.deviceId);
        draftId = draftPort = "";
    }

    private void remove(Pairing pc) {
        present(new AlertDialog.Builder(this).setTitle("移除 " + pc.deviceId + "？")
                .setMessage("这会清除本机保存的地址和证书指纹。下次手动配对需重新核对安全码。")
                .setNegativeButton("取消", null)
                .setPositiveButton("移除", (d, i) -> {
                    recent.forget(pc.deviceId);
                    saveRecent();
                    fromDeviceId("");
                }).create());
    }

    private void history() {
        ScrollView scroll = new ScrollView(this);
        LinearLayout content = stack(true);
        content.setPadding(dp(18), 0, dp(18), dp(14));
        scroll.addView(content);
        for (Pairing pc : recent.all()) {
            LinearLayout row = stack(false);
            share(row, button(pc.deviceId + (pc.mesh ? "   ·   跨网" : "   ·   局域网"),
                    SURFACE, WHITE, () -> { dismissDialog(); fromDirectory(pc); }));
            row.addView(button("移除", PANEL, WARN, () -> { dismissDialog(); remove(pc); }));
            add(content, row, 8);
        }
        present(new AlertDialog.Builder(this).setTitle("已配对电脑").setView(scroll)
                .setNegativeButton("关闭", null).create());
    }

    private void startControl() {
        if (control != null) return;
        status.setVisibility(View.GONE);
        Pairing pc = target;
        DeviceCode firstContact = null;
        if (pc == null) {
            draftId = deviceIdField.getText().toString().trim();
            draftPort = portField.getText().toString().trim();
            draftMethod = method;
            deviceIdField.setError(null);
            portField.setError(null);
            try {
                DeviceCode code = DeviceCode.parse(draftId, draftPort);
                Pairing previous = known(code.id);
                if (previous != null && draftPort.isEmpty())
                    pc = Pairing.mesh(code.id, previous.port, previous.pin);
                else pc = code.withKnownPin(previous);
                if (pc == null) firstContact = code;
            } catch (IllegalArgumentException invalid) {
                EditText field = invalid instanceof DeviceCode.InvalidPort ? portField : deviceIdField;
                field.requestFocus();
                field.setError(invalid.getMessage());
                return;
            }
        }
        String value = "token".equals(method) && pc != null ? pc.token : secret.getText().toString();
        if (value.isEmpty() || ("pin".equals(method) && value.trim().isEmpty())) {
            secret.requestFocus();
            secret.setError(secret.getHint()); return;
        }
        openControl(pc, firstContact, method, value);
    }

    private void openControl(Pairing pc, DeviceCode firstContact, String authMode, String value) {
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(root.getWindowToken(), 0);
        control = new ControlScreen(this, pc, firstContact);
        refreshScreenProtection();
        secret.setText("");
        root.removeAllViews();
        control.open(root, authMode, value);
    }

    boolean active(ControlScreen page) { return page == control; }

    void disconnect(ControlScreen page, String reason) {
        if (page == null || !active(page)) return;
        control = null;
        if (dialog != null) dialog.dismiss();
        page.close();
        home(reason);
    }

    private static void secure(Window window, boolean protect) {
        int flag = WindowManager.LayoutParams.FLAG_SECURE;
        if (((window.getAttributes().flags & flag) != 0) == protect) return;
        if (protect) window.addFlags(flag);
        else window.clearFlags(flag);
    }

    // Dialog windows do not inherit FLAG_SECURE. Keep the activity and its
    // overlay in sync, including when a browser opens and the form is cleared.
    void refreshScreenProtection() {
        boolean protect = privateDialog || (control != null ? !control.screenshotsAllowed()
                : CapturePolicy.protectForm(deviceIdField == null ? null : deviceIdField.getText(),
                        secret != null && secret.length() > 0, "token".equals(method)));
        secure(getWindow(), protect);
        if (dialog != null) secure(dialog.getWindow(), protect);
    }

    void present(AlertDialog window) { present(window, false); }

    void present(AlertDialog window, boolean sensitive) {
        dialog = window;
        privateDialog = sensitive;
        window.setOnDismissListener(d -> {
            if (dialog != window) return;
            dialog = null;
            privateDialog = false;
            if (!isDestroyed()) refreshScreenProtection();
        });
        refreshScreenProtection();
        window.show();
    }

    void dismissDialog() { if (dialog != null) dialog.dismiss(); }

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

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
    }

    @Override protected void onPause() {
        resumed = false;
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
