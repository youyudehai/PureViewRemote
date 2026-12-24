package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.content.pm.ActivityInfo;
import android.content.SharedPreferences;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.content.res.ColorStateList;
import android.content.res.Configuration;
import android.os.Build;
import android.os.Bundle;
import android.text.InputFilter;
import android.text.InputType;
import android.text.method.PasswordTransformationMethod;
import android.view.ContextThemeWrapper;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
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
import java.util.List;
import java.util.concurrent.CompletionStage;

import static io.pureview.remote.HomeDevice.Method;
import static io.pureview.remote.MainTabs.Tab;

public final class MainActivity extends Activity {
    static final int BG = 0xff0b101c, PANEL = 0xff151e32, SURFACE = 0xff202e4b;
    static final int WHITE = 0xffedf2ff, FADED = 0xffadbcd8, MINT = 0xff72e9ce;
    static final int BLUE = 0xff94b2ff, PRIMARY = 0xff4559df, WARN = 0xffffbea2;
    static final int FILL = -1, WRAP = -2;
    private static final String LAST = "paired";
    private static final String RECENT = "recentPairings";
    private static final String MANUAL_PASSWORD_MODE = "manual_password_mode";
    private static final String MANUAL_PORT = "manual_port";
    private RecentPairings recent;
    private EditText deviceIdField, portField;
    private boolean plainManual;
    private String draftId = "", draftPort = "", draftMethod = "pin";
    private Pairing target;
    private String method;
    private SharedPreferences preferences;
    private FrameLayout root;
    private EditText secret;
    private ControlScreen control;
    private DeviceHome devices;
    private MainTabs tabs;
    private AppProfile profile;
    private HomeTheme theme;
    private HomeDevice manualOrigin, pendingAccount;
    private AlertDialog deviceChooser;
    private boolean resumed;
    private AccountPanel directory;
    AppUpdates updates;
    private TextView status;
    private AlertDialog dialog;
    private ImmersiveMode immersive;
    private int previousOrientation;
    private boolean sessionOrientation;

    @Override protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        theme = HomeTheme.of(this);
        root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((v, insets) -> {
                if (control != null) return insets;
                android.graphics.Insets pad = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                v.setPadding(pad.left, pad.top, pad.right, pad.bottom);
                return insets;
            });
        }
        setContentView(root);
        preferences = getPreferences(MODE_PRIVATE);
        profile = new AppProfile(this);
        directory = new AccountPanel(this);
        updates = new AppUpdates(this, saved);
        recent = new RecentPairings(preferences.getString(RECENT, ""), preferences.getString(LAST, ""));
        if (preferences.contains(LAST)) saveRecent();
        home("");
        if (!receiveLogin(getIntent())) directory.start();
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

    HomeTheme theme() { return theme; }

    AppProfile profile() { return profile; }

    void refreshProfile() { directory.refresh(); }

    void profileChanged() {
        if (!isDestroyed() && !isFinishing() && control == null) directory.profileChanged();
    }

    void openSettings() {
        if (tabs != null && control == null) {
            directory.preconnect.leave();
            RemoteSettings.show(this);
        }
    }

    Drawable icon(int resource, int color) {
        Drawable glyph = getDrawable(resource).mutate();
        glyph.setTint(color);
        return glyph;
    }

    GradientDrawable sheet() {
        GradientDrawable surface = shape(theme.paper, 22);
        surface.setStroke(dp(1), theme.edge);
        return surface;
    }

    void headerAction(LinearLayout header, ImageView action, int resource, String name, Runnable click) {
        action.setContentDescription(name);
        action.setImageDrawable(icon(resource, theme.ink));
        action.setScaleType(ImageView.ScaleType.CENTER);
        action.setBackground(new RippleDrawable(ColorStateList.valueOf(0x20315be9),
                shape(theme.paper, 24), null));
        action.setFocusable(true);
        action.setOnClickListener(v -> click.run());
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(dp(48), dp(48));
        params.leftMargin = dp(8);
        header.addView(action, params);
    }

    LinearLayout brandBar() {
        LinearLayout bar = stack(false);
        TextView brand = label("PureView", 18, theme.ink, true);
        brand.setCompoundDrawablesRelativeWithIntrinsicBounds(icon(R.drawable.home_devices, theme.accent),
                null, null, null);
        brand.setCompoundDrawablePadding(dp(8));
        share(bar, brand);
        return bar;
    }

    void addSettingsButton(LinearLayout header) {
        headerAction(header, new ImageView(this), R.drawable.home_settings, "设置", this::openSettings);
    }

    TextView pageHeading(String title) {
        TextView heading = label(title, 26, theme.ink, true);
        if (Build.VERSION.SDK_INT >= 28) heading.setAccessibilityHeading(true);
        return heading;
    }

    void addPageHeading(LinearLayout content, String title) {
        LinearLayout bar = brandBar();
        addSettingsButton(bar);
        add(content, bar, 0);
        add(content, pageHeading(title), 16);
    }

    void themeChanged() {
        HomeTheme next = HomeTheme.of(this);
        boolean changed = theme.light != next.light;
        theme = next;
        if (!changed || control != null) return;
        boolean account = tabs != null && tabs.selected() == Tab.ACCOUNT;
        tabs = null;
        if (account) {
            directory.recreatePage();
        } else if (devices != null) {
            home(status.getVisibility() == View.VISIBLE ? status.getText().toString() : "");
        } else {
            // Never persist credentials to restore a form across theme changes.
            if (deviceIdField != null) {
                draftId = deviceIdField.getText().toString();
                draftPort = portField.getText().toString();
            }
            draftMethod = method;
            char[] text = new char[secret.length()];
            secret.getText().getChars(0, text.length, text, 0);
            try {
                manual(plainManual);
                secret.setText(text, 0, text.length);
            } finally {
                java.util.Arrays.fill(text, (char)0);
            }
        }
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
        boolean remote = control != null;
        EditText box = new EditText(remote ? this : new ContextThemeWrapper(this, theme.dialogTheme));
        box.setInputType(InputType.TYPE_CLASS_TEXT | (hidden
                ? InputType.TYPE_TEXT_VARIATION_PASSWORD
                : InputType.TYPE_TEXT_FLAG_MULTI_LINE));
        box.setHint(hint);
        box.setHintTextColor(remote ? FADED : theme.muted);
        box.setTextColor(remote ? WHITE : theme.ink);
        box.setTextSize(16);
        GradientDrawable boxShape = shape(remote ? BG : theme.background, 12);
        if (!remote) boxShape.setStroke(dp(1), theme.edge);
        box.setBackground(boxShape);
        box.setPadding(dp(14), dp(14), dp(14), dp(14));
        box.setSaveEnabled(false);
        box.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO_EXCLUDE_DESCENDANTS);
        box.setImeOptions(EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING | EditorInfo.IME_ACTION_DONE);
        box.setFilters(new InputFilter[]{new InputFilter.LengthFilter(limit)});
        return box;
    }

    private void clearForm() {
        rememberManualPort();
        plainManual = false;
        if (secret != null) secret.setText("");
        if (deviceIdField != null) deviceIdField.setText("");
        secret = deviceIdField = portField = null;
        method = null;
    }

    @SuppressWarnings("deprecation")
    private void surface(int background, boolean light) {
        root.setBackgroundColor(background);
        Window window = getWindow();
        if (Build.VERSION.SDK_INT < 35) {
            window.setStatusBarColor(background);
            window.setNavigationBarColor(background);
        }
        View decor = window.getDecorView();
        int mask = View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        int flags = decor.getSystemUiVisibility();
        decor.setSystemUiVisibility(light ? flags | mask : flags & ~mask);
    }

    private void navigate(Tab tab) {
        if (tabs == null || control != null || isDestroyed() || isFinishing()) return;
        if (tab == tabs.selected()) {
            if (tab == Tab.DEVICES) devices.revealStatus();
            if (tab == Tab.ACCOUNT) directory.reselect();
            return;
        }
        switch (tab) {
            case DEVICES -> home("");
            case MANUAL -> fromDeviceId("");
            case ACCOUNT -> directory.show();
        }
    }

    private void mount(Tab tab, View content) {
        if (tab != Tab.DEVICES) directory.preconnect.leave();
        if (tab != Tab.ACCOUNT) directory.leavePage();
        if (root.getWindowToken() != null)
            getSystemService(InputMethodManager.class).hideSoftInputFromWindow(root.getWindowToken(), 0);
        if (tabs == null) {
            root.removeAllViews();
            surface(theme.background, theme.light);
            tabs = new MainTabs(this, this::navigate);
            root.addView(tabs, new FrameLayout.LayoutParams(FILL, FILL, Gravity.CENTER_HORIZONTAL));
        }
        tabs.display(tab, content);
    }

    private void clearDestination() {
        clearForm();
        target = null;
        manualOrigin = pendingAccount = null;
        draftId = draftPort = "";
        draftMethod = "pin";
    }

    void mountAccount(AccountPage page) {
        clearDestination();
        devices = null;
        status = null;
        mount(Tab.ACCOUNT, page);
    }

    void showDevices() {
        if (control == null && !isDestroyed() && !isFinishing()) home("");
    }

    private void home(String message) {
        clearDestination();
        devices = new DeviceHome(this, directory);
        mount(Tab.DEVICES, devices);
        status = devices.status;
        updateDevices();
        if (!message.isEmpty()) notice(message);
        resumeUpdates();
    }

    void refreshUpdates() {
        if (deviceListVisible()) devices.showUpdate(updates.banner());
    }

    private void resumeUpdates() {
        refreshUpdates();
        updates.schedule();
    }

    void updateDevices() {
        if (devices == null || control != null || isDestroyed()) return;
        List<HomeDevice> rows = directory.rows(recent);
        directory.prepareRecent(recent, rows);
        devices.display(rows);
    }

    void directoryMessage(String message) {
        if (devices == null || control != null || isDestroyed()) return;
        if (message.isEmpty()) status.setVisibility(View.GONE);
        else notice(message);
    }

    @Override public void onConfigurationChanged(Configuration next) {
        super.onConfigurationChanged(next);
        themeChanged();
        if (immersive != null) {
            immersive.hide();
            root.requestApplyInsets();
        }
    }

    // Only the empty manual entry point has reusable defaults. A QR target,
    // pasted token or device row supplies independent connection parameters.
    private void manual(boolean plain) {
        clearForm();
        plainManual = plain;
        devices = null;
        ScrollView scroll = new ScrollView(this);
        scroll.setVerticalScrollBarEnabled(false);
        mount(Tab.MANUAL, scroll);
        LinearLayout body = stack(true);
        body.setPadding(dp(18), dp(14), dp(18), dp(24));
        scroll.addView(body, new FrameLayout.LayoutParams(FILL, WRAP));
        addPageHeading(body, "手动连接");

        status = label("", 14, theme.warning, false);
        status.setVisibility(View.GONE);
        add(body, status, 10);

        LinearLayout card = stack(true);
        card.setPadding(dp(18), dp(15), dp(18), dp(18));
        card.setBackground(sheet());
        add(body, card, 16);
        if (target == null) {
            LinearLayout line = stack(false);
            share(line, label("设备码", 18, theme.ink, true));
            portField = field("电脑端口，默认 8443", false, 5);
            portField.setSingleLine(true);
            portField.setInputType(InputType.TYPE_CLASS_NUMBER);
            // Reject a long paste as a whole. Never remember the first five
            // digits of a device code or credential as a valid port.
            portField.setFilters(new InputFilter[]{(source, start, end, dest, from, to) -> {
                if (dest.length() - (to - from) + end - start > 5) return dest.subSequence(from, to);
                for (int i = start; i < end; i++) {
                    if (source.charAt(i) < '0' || source.charAt(i) > '9') return dest.subSequence(from, to);
                }
                return null;
            }});
            portField.setText(draftPort);
            portField.setVisibility(draftPort.isEmpty() ? View.GONE : View.VISIBLE);
            TextView portButton = button(draftPort.isEmpty() ? "端口设置" : "使用默认", theme.paper, theme.accent, null);
            portButton.setTextSize(14);
            portButton.setPadding(dp(8), 0, 0, 0);
            portButton.setOnClickListener(view -> {
                boolean visible = portField.getVisibility() == View.VISIBLE;
                if (visible) {
                    portField.setText("");
                    portField.setError(null);
                    rememberManualPort();
                }
                portField.setVisibility(visible ? View.GONE : View.VISIBLE);
                if (!visible) portField.requestFocus();
                portButton.setText(visible ? "端口设置" : "使用默认");
            });
            line.addView(portButton);
            add(card, line, 0);
            deviceIdField = field("输入 8 位设备码", false, 32);
            deviceIdField.setSingleLine(true);
            deviceIdField.setTextSize(18);
            deviceIdField.setLetterSpacing(.055f);
            deviceIdField.setRawInputType(InputType.TYPE_CLASS_NUMBER);
            // A numeric keyboard does not constrain clipboard contents. Keep full
            // credentials out of this visible field; the paste action splits them.
            deviceIdField.setFilters(new InputFilter[]{(source, start, end, dest, from, to) -> {
                if (end <= start) return null;
                if (end - start <= 32) {
                    String draft = dest.subSequence(0, from).toString() + source.subSequence(start, end)
                            + dest.subSequence(to, dest.length());
                    if (draft.matches("(?i)\\s*(?:PV?-?)?[0-9]{0,4}[ -]?[0-9]{0,4}\\s*")) return null;
                }
                if (end - start > 1) deviceIdField.setError("此处仅填写设备码。完整令牌请使用「粘贴令牌」。");
                return dest.subSequence(from, to);
            }, new InputFilter.LengthFilter(32)});
            deviceIdField.setImeOptions(EditorInfo.IME_ACTION_NEXT | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING);
            deviceIdField.setText(draftId);
            add(card, deviceIdField, 6);
            add(card, portField, 8);
        } else {
            LinearLayout head = stack(false);
            share(head, label(target.mesh ? "跨网  ·  EasyTier" : "局域网  ·  Wi-Fi", 14, theme.accent, true));
            if (known(target.deviceId) != null)
                head.addView(button("移除", theme.paper, theme.muted, () -> remove(target)));
            add(card, head, 0);
            String id = HomeDevice.displayId(target.deviceId);
            add(card, label(id, 24, theme.ink, true), 0);
        }
        LinearLayout modes = stack(false);
        modes.setBackground(shape(theme.background, 12));
        modes.setPadding(dp(3), dp(3), dp(3), dp(3));
        add(card, modes, 22);
        secret = field("", true, 256);
        secret.setSingleLine(true);
        // Some Android versions replace the password transformation in setSingleLine().
        secret.setTransformationMethod(PasswordTransformationMethod.getInstance());
        secret.setOnEditorActionListener((v, action, event) -> {
            if (action != EditorInfo.IME_ACTION_DONE) return false;
            startControl();
            return true;
        });
        add(card, secret, 10);
        showModes(modes, draftMethod);
        TextView connect = button("连接电脑", theme.primary, 0xffffffff, this::startControl);
        connect.setMinHeight(dp(54));
        connect.setTextSize(17);
        add(card, connect, 20);
        if (target != null) add(body, button("更换设备", theme.tint, theme.accent, () -> fromDeviceId("")), 10);
        LinearLayout pair = stack(false);
        share(pair, pairingOption("扫码配对", R.drawable.home_scan, this::scan));
        share(pair, pairingOption("粘贴令牌", R.drawable.home_paste, this::paste));
        add(body, pair, 14);
    }

    private TextView pairingOption(String title, int glyph, Runnable action) {
        TextView option = button(title, theme.paper, theme.ink, action);
        option.setCompoundDrawablesWithIntrinsicBounds(null, icon(glyph, theme.accent), null, null);
        option.setCompoundDrawablePadding(dp(8));
        option.setPadding(dp(4), dp(16), dp(4), dp(16));
        option.setBackground(new RippleDrawable(ColorStateList.valueOf(0x20315be9), sheet(), null));
        return option;
    }

    private void showModes(LinearLayout row, String selected) {
        method = selected;
        secret.setText("");
        secret.setError(null);
        secret.setVisibility("token".equals(method) ? View.GONE : View.VISIBLE);
        secret.setHint("password".equals(method) ? "输入连接密码" : "输入授权码");
        row.removeAllViews();
        if (target != null && !target.token.isEmpty()) mode(row, "token", "扫码");
        mode(row, "pin", "授权码");
        mode(row, "password", "连接密码");
    }

    private void mode(LinearLayout row, String key, String title) {
        boolean active = key.equals(method);
        TextView v = button(title, active ? theme.paper : theme.background, active ? theme.accent : theme.muted,
                () -> {
                    if (key.equals(method)) return;
                    if (plainManual && ("pin".equals(key) || "password".equals(key))) {
                        preferences.edit().putBoolean(MANUAL_PASSWORD_MODE, "password".equals(key)).apply();
                    }
                    status.setVisibility(View.GONE);
                    showModes(row, key);
                });
        v.setSelected(active);
        v.setMinHeight(dp(48));
        v.setPadding(dp(5), dp(6), dp(5), dp(6));
        share(row, v);
    }

    private void scan() {
        new IntentIntegrator(this).setDesiredBarcodeFormats(IntentIntegrator.QR_CODE)
                .setPrompt("扫描 PureView 电脑端的二维码").setOrientationLocked(false)
                .setBeepEnabled(false).setBarcodeImageEnabled(false).initiateScan();
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        if (control != null && control.fileResult(request, result, data)) return;
        if (profile.result(request, result, data)) return;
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
        if (status == null) return;
        status.setText(text);
        status.setVisibility(View.VISIBLE);
        if (devices != null) {
            devices.revealStatus();
            return;
        }
        TextView current = status;
        current.post(() -> current.requestRectangleOnScreen(new android.graphics.Rect(0, 0,
                current.getWidth(), current.getHeight())));
    }

    Pairing known(String id) { return recent.known(id); }

    // Commit the finished edit on navigation or pause, never partial digits
    // while typing. An invalid edit leaves the previous valid choice intact.
    private void rememberManualPort() {
        if (!plainManual || portField == null) return;
        String value = portField.getText().toString();
        if (value.isEmpty()) {
            preferences.edit().remove(MANUAL_PORT).apply();
        } else if (value.matches("[1-9][0-9]{0,4}")) {
            int port = Integer.parseInt(value);
            if (port <= 65535) preferences.edit().putInt(MANUAL_PORT, port).apply();
        }
    }

    void resetManualPreferences() {
        preferences.edit().remove(MANUAL_PASSWORD_MODE).remove(MANUAL_PORT).apply();
        if (plainManual && deviceIdField != null) {
            // Keep the visible destination but never reinterpret a password
            // as a PIN, or write the old port back when leaving this form.
            draftId = deviceIdField.getText().toString();
            draftPort = "";
            draftMethod = "pin";
            plainManual = false;
            manual(true);
        }
    }

    void fromDeviceId(String id) {
        if (control != null) return;
        manualOrigin = null;
        target = null;
        draftId = id;
        draftPort = "";
        draftMethod = "pin";
        if (id.isEmpty()) {
            try {
                if (preferences.getBoolean(MANUAL_PASSWORD_MODE, false)) draftMethod = "password";
            } catch (ClassCastException malformed) { /* Use the PIN form. */ }
            try {
                int port = preferences.getInt(MANUAL_PORT, 0);
                if (port >= 1 && port <= 65535) draftPort = Integer.toString(port);
            } catch (ClassCastException malformed) { /* Use the configured device port. */ }
        }
        manual(id.isEmpty());
    }

    void fromDirectory(Pairing pc) {
        if (control != null) return;
        Pairing previous = known(pc.deviceId);
        if (previous != null && !previous.pin.equals(pc.pin)) {
            notice("电脑证书已变更。请向机主核实，更换证书后需移除旧配对才能重新配对。");
            return;
        }
        manualOrigin = null;
        target = pc;
        draftMethod = pc.token.isEmpty() ? "password" : "token";
        manual(false);
    }

    void prepareManual(HomeDevice device, Method choice, Pairing verified) {
        if (!atHome() || choice == Method.ACCOUNT || !device.offers(choice)) return;
        manualOrigin = device.synced == null ? null : device;
        target = verified;
        draftId = device.id;
        draftPort = verified == null ? device.suggestedPort() : "";
        draftMethod = choice.form();
        manual(false);
        secret.requestFocus();
    }

    /** Legacy alphanumeric IDs cannot be resolved by the numeric device-code form. */
    void confirmLegacyPairing(HomeDevice device, Method choice, Pairing pc) {
        if (!atHome() || !directory.validOrigin(device)) return;
        String code = CertificatePreview.safetyCode(pc.pin);
        AlertDialog check = new AlertDialog.Builder(this, theme.dialogTheme).setTitle("首次连接 · 核对电脑身份")
                .setMessage("请在电脑端打开「扫码 → 手机流量 · 内置组网」，逐组核对安全码。无法核实时请取消。\n\n" + code)
                .setNegativeButton("取消", null)
                .setPositiveButton("安全码一致，继续", (d, i) -> {
                    if (d == deviceChooser && atHome() && directory.validOrigin(device))
                        prepareManual(device, choice, pc);
                }).create();
        deviceChooser = check;
        present(check);
    }

    boolean canInstallUpdate(AlertDialog owner) {
        return resumed && control == null && !isDestroyed() && !isFinishing()
                && (dialog == owner || owner == null && dialog != null && !dialog.isShowing());
    }

    boolean deviceListVisible() { return atHome() && dialog == null; }

    boolean atHome() {
        return devices != null && control == null && resumed && !isFinishing() && !isDestroyed();
    }

    /** A one-time host grant or locally unsealed trusted credential. Neither
     * goes into the manual form, preferences or pairing history as plaintext. */
    void fromAccount(HomeDevice device, Pairing pc, String seed, String meshSecret, AccountTrust trust, long startedAt) {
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
        if (!device.id.equals(pc.deviceId) || !directory.validOrigin(device)) {
            notice("设备列表已更新，请重新选择电脑。");
            return;
        }
        pendingAccount = device;
        openControl(pc, null, "account", grant, trust, startedAt);
    }

    void trustResult(AccountTrust trust) {
        directory.trustResult(pendingAccount, trust);
    }

    private void saveRecent() {
        preferences.edit().putString(RECENT, recent.encode()).remove(LAST).apply();
    }

    void remember(Pairing pc) {
        pendingAccount = null;
        recent.remember(pc);
        saveRecent();
        target = recent.known(pc.deviceId);
        draftId = draftPort = "";
    }

    private void remove(Pairing pc) {
        present(new AlertDialog.Builder(this, theme.dialogTheme).setTitle("移除 " + pc.deviceId + "？")
                .setMessage("清除本机保存的地址、证书指纹和快连密钥，已同步的电脑仍会显示。再次连接前请核对电脑身份。")
                .setNegativeButton("取消", null)
                .setPositiveButton("移除", (d, i) -> {
                    directory.forgetTrust(pc.deviceId);
                    recent.forget(pc.deviceId);
                    saveRecent();
                    home("");
                }).create());
    }

    void deviceOptions(HomeDevice device) {
        showMethods(device, null, false);
    }

    void accountUnavailable(HomeDevice device, String message) {
        accountUnavailable(device, message, false);
    }

    private void accountUnavailable(HomeDevice device, String message, boolean retryTrust) {
        directoryMessage(message);
        if ((device.account || device.offers(Method.PIN)) && directory.validOrigin(device))
            showMethods(device, message, retryTrust && directory.hasTrust(device));
    }

    private void showMethods(HomeDevice device, String error, boolean retryTrust) {
        if (!atHome() || deviceChooser != null) return;
        if (device.synced != null && !directory.currentRow(device)) {
            directoryMessage("登录状态已更改，请刷新设备列表。");
            return;
        }
        ScrollView scroll = new ScrollView(this);
        LinearLayout options = stack(true);
        options.setPadding(dp(20), 0, dp(20), dp(12));
        scroll.addView(options);
        boolean retry = error != null;
        AlertDialog chooser = new AlertDialog.Builder(this, theme.dialogTheme)
                .setTitle(retry ? "同账号连接未完成" : device.name).setView(scroll)
                .setNegativeButton("关闭", null).create();
        String id = HomeDevice.displayId(device.id);
        add(options, label(retry ? device.name + "  ·  " + id : id, 15, theme.muted, false), 6);
        if (retry) add(options, label(error, 14, theme.warning, false), 10);
        if (device.conflict) add(options, label("电脑证书指纹已变更。请先核实电脑身份，再移除旧配对。", 14, theme.warning, false), 10);
        for (Method choice : Method.values()) {
            if (!device.offers(choice) || (retry && !retryTrust && choice == Method.ACCOUNT)) continue;
            boolean primary = (!retry || retryTrust) && choice == device.preferred();
            String title = !retry ? choice.label : choice == Method.ACCOUNT ? "重试连接" : "改用" + choice.label;
            add(options, button(title, primary ? theme.primary : theme.tint,
                    primary ? 0xffffffff : theme.accent, () -> {
                if (!atHome() || !chooser.isShowing() || deviceChooser != chooser) return;
                chooser.dismiss();
                directory.choose(device, choice);
            }), 10);
        }
        if (device.account && (retry || directory.hasTrust(device))) {
            add(options, button("重新验证同账号", theme.tint, theme.accent, () -> {
                if (!atHome() || !chooser.isShowing() || deviceChooser != chooser) return;
                chooser.dismiss();
                directory.reverify(device);
            }), 10);
        }
        Pairing saved = known(device.id);
        if (!retry && saved != null) {
            add(options, button("移除本机配对", theme.paper, theme.warning, () -> {
                if (!atHome() || !chooser.isShowing() || deviceChooser != chooser) return;
                chooser.dismiss();
                remove(saved);
            }), 10);
        }
        deviceChooser = chooser;
        present(chooser);
    }

    private void startControl() {
        if (control != null || secret == null || !resumed) return;
        if (manualOrigin != null && !directory.validOrigin(manualOrigin)) {
            home("登录状态或设备信息已更改，请重新选择电脑。");
            return;
        }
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
        openControl(pc, firstContact, method, value, null, android.os.SystemClock.elapsedRealtime());
    }

    // Keep a single orientation request across account verification and playback.
    void beginLandscape() {
        if (sessionOrientation) return;
        previousOrientation = getRequestedOrientation();
        sessionOrientation = true;
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);
    }

    void endLandscapeIfIdle() {
        if (!sessionOrientation || control != null) return;
        sessionOrientation = false;
        if (!isDestroyed() && !isFinishing()) setRequestedOrientation(previousOrientation);
    }

    private void openControl(Pairing pc, DeviceCode firstContact, String authMode, String value, AccountTrust trust, long startedAt) {
        // Only fromAccount can reach this path after a foreground tap,
        // local unlock, directory-version check and target pin comparison.
        MeshLink.Opening opening = null;
        if (trust != null && trust.resuming() && "account".equals(authMode)) {
            opening = directory.preconnect.take(trust, pc);
            if (opening == null) opening = new MeshLink(getApplicationContext(), pc).prepareTrusted(trust, value);
            else pc = opening.pairing();
        } else {
            directory.preconnect.stop();
        }
        try {
            mountControl(pc, firstContact, authMode, value, trust, startedAt, opening);
        } catch (RuntimeException | Error failure) {
            if (opening != null) opening.link().close();
            throw failure;
        }
    }

    private void mountControl(Pairing pc, DeviceCode firstContact, String authMode, String value,
                              AccountTrust trust, long startedAt, MeshLink.Opening opening) {
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(root.getWindowToken(), 0);
        control = new ControlScreen(this, pc, firstContact, trust, startedAt);
        clearForm();
        devices = null;
        target = null;
        manualOrigin = null;
        draftId = draftPort = "";
        surface(BG, false);
        tabs = null;
        directory.leavePage();
        root.removeAllViews();
        root.setPadding(0, 0, 0, 0);
        beginLandscape();
        immersive = new ImmersiveMode(getWindow());
        control.open(root, authMode, value, opening);
        root.requestApplyInsets();
    }

    boolean active(ControlScreen page) { return page == control; }

    void connectionFailed(ControlScreen page, String reason) {
        if (!active(page)) return;
        HomeDevice failed = pendingAccount;
        boolean retryTrust = page.canRetryTrust();
        disconnect(page, reason);
        if (failed != null && resumed) accountUnavailable(failed, reason, retryTrust);
    }

    void disconnect(ControlScreen page, String reason) {
        if (page == null || !active(page)) return;
        control = null;
        if (dialog != null) dialog.dismiss();
        CompletionStage<Void> released = page.close();
        if (resumed && page.accountSession()) directory.preconnect.afterDisconnect(released);
        if (immersive != null) immersive.restore();
        immersive = null;
        endLandscapeIfIdle();
        root.requestApplyInsets();
        home(reason);
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused && immersive != null) immersive.hide();
    }

    void present(AlertDialog window) {
        dialog = window;
        window.setOnDismissListener(d -> {
            if (deviceChooser == window) deviceChooser = null;
            if (dialog != window) return;
            dialog = null;
            if (atHome()) {
                root.post(this::updateDevices);
                resumeUpdates();
            }
            if (immersive != null && !isDestroyed()) immersive.hide();
        });
        window.show();
        if (control == null) {
            for (int id : new int[]{AlertDialog.BUTTON_NEGATIVE, AlertDialog.BUTTON_POSITIVE, AlertDialog.BUTTON_NEUTRAL}) {
                TextView button = window.getButton(id);
                if (button != null) button.setTextColor(theme.accent);
            }
        }
    }

    void dismissDialog() { if (dialog != null) dialog.dismiss(); }

    void license() {
        StringBuilder text = new StringBuilder("设备页可为最近的信任电脑预先组网，点击后才开始远控。切到后台时停止预连接。\n\n");
        try (BufferedReader r = new BufferedReader(new InputStreamReader(
                getAssets().open("easytier.txt"), StandardCharsets.UTF_8))) {
            for (String line; (line = r.readLine()) != null;) text.append(line).append('\n');
        } catch (IOException missing) { text.append("https://github.com/EasyTier/EasyTier"); }
        present(new AlertDialog.Builder(this, theme.dialogTheme).setTitle("EasyTier").setMessage(text)
                .setPositiveButton("关闭", null).create());
    }

    @Override public void onBackPressed() {
        if (control != null) {
            if (!control.dismissPanel()) disconnect(control, "已断开连接。");
        } else if (tabs != null && tabs.selected() == Tab.ACCOUNT && directory.back()) return;
        else if (devices == null) home("");
        else super.onBackPressed();
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state);
        updates.save(state);
    }

    @Override protected void onResume() {
        super.onResume();
        resumed = true;
        if (control == null) directory.preconnect.leave();
        directory.resumed();
        updates.resume();
        updateDevices();
        resumeUpdates();
        if (manualOrigin != null && !directory.validOrigin(manualOrigin))
            home("登录状态或设备信息已更改，请重新选择电脑。");
    }

    @Override protected void onPause() {
        resumed = false;
        updates.pause();
        rememberManualPort();
        directory.preconnect.stop();
        if (control != null) control.releaseInput();
        super.onPause();
    }

    @Override protected void onStop() {
        directory.stopped();
        if (deviceChooser != null) deviceChooser.dismiss();
        if (control != null && !control.pauseForFiles())
            disconnect(control, "已在进入后台时断开连接。");
        if (secret != null) secret.setText("");
        super.onStop();
    }

    @Override protected void onDestroy() {
        updates.close();
        directory.close();
        profile.close();
        ControlScreen previous = control;
        control = null;
        if (previous != null) previous.close();
        immersive = null;
        if (dialog != null) dialog.dismiss();
        super.onDestroy();
    }
}
