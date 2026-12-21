package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.net.Uri;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.io.IOException;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.function.Consumer;

import static io.pureview.remote.MainActivity.*;

/** User-selected documents and Graph are independent sources, never implicitly mixed. */
final class AccountPanel {
    private static final int LOGIN = 9180, PICK = 9181;
    private final MainActivity ui;
    private final LocalDirectory local;
    private final MicrosoftLogin login;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private AlertDialog panel;
    private LinearLayout body;
    private boolean busy, disposed;

    AccountPanel(MainActivity ui) {
        this.ui = ui;
        local = new LocalDirectory(ui);
        login = new MicrosoftLogin(ui);
    }

    private boolean open() { return !disposed && panel != null && panel.isShowing(); }

    private void ensurePanel() {
        if (open()) return;
        ScrollView scroll = new ScrollView(ui);
        body = ui.stack(true);
        body.setPadding(ui.dp(21), 0, ui.dp(21), ui.dp(18));
        scroll.addView(body);
        panel = new AlertDialog.Builder(ui).setTitle("我的设备").setView(scroll)
                .setNegativeButton("关闭", null).create();
        ui.present(panel);
    }

    void show() {
        ensurePanel();
        if (busy) progress();
        else if (login.enabled() || local.enabled()) refresh();
        else render(null, "");
    }

    /** Only the bundled app-folder profile can skip the settings screen. A custom ID,
     * broader Windows directory scope, or account replacement needs explicit review. */
    static boolean directLogin(String saved, boolean appFolder, String bundled, boolean signedIn) {
        return !signedIn && MicrosoftLogin.validClientId(bundled)
                && MicrosoftLogin.preferredClientId(saved, bundled).equalsIgnoreCase(bundled)
                && MicrosoftLogin.preferredAppFolder(saved, appFolder);
    }

    void signIn() {
        String bundled = BuildConfig.MICROSOFT_CLIENT_ID;
        if (!busy && directLogin(login.clientId(), login.appFolder(), bundled, login.enabled())) {
            authorize(bundled, true, MicrosoftLogin.Prompt.CHOOSE);
            return;
        }
        ensurePanel();
        if (busy) progress();
        else configure();
    }

    private void authorize(String id, boolean appFolder, MicrosoftLogin.Prompt prompt) {
        try {
            Intent browser = login.browser(id, appFolder, prompt);
            ui.startActivityForResult(browser, LOGIN);
            progress();
        } catch (RuntimeException error) {
            login.cancelPending();
            ensurePanel();
            render(null, "无法打开授权页面，请检查系统浏览器。");
        }
    }

    private void signInOptions() {
        ui.add(body, ui.button("登录微软账号", PRIMARY, WHITE, this::signIn), 10);
        paragraph("使用与电脑相同的个人微软账号。默认同步 OneDrive 应用专属目录，手机只读取设备文件。", FADED);
        action("高级登录设置", this::configure);
    }

    private void paragraph(String text, int color) {
        ui.add(body, ui.label(text, 14, color, false), 10);
    }

    private void action(String label, Runnable task) {
        ui.add(body, ui.button(label, SURFACE, WHITE, task), 10);
    }

    private void render(List<DeviceList.Device> devices, String message) {
        busy = false;
        if (!open()) return;
        panel.setTitle("我的设备");
        body.removeAllViews();
        boolean online = login.enabled(), files = local.enabled();
        if (online || files) {
            String source = online ? "微软账号 · " + (login.appFolder() ? "应用专属目录" : "Windows 同步目录")
                    : "已选文件 · 免注册";
            paragraph(source, MINT);
        }
        if (!message.isEmpty()) paragraph(message, WARN);
        if (devices != null) {
            if (devices.isEmpty()) paragraph("列表为空。请在电脑端启用账号同步并核对目录。", FADED);
            else {
                paragraph("列表不代表设备在线。选择电脑后仍需验证远控权限。", FADED);
                for (DeviceList.Device device : devices) {
                    Destination choice = destination(device.id, ui.known(device.id), device.pairing);
                    String line = device.label + "\n" + device.id + "   ·   " + choice.label;
                    action(line, () -> select(device));
                }
            }
        }
        if (online || files) {
            LinearLayout commands = ui.stack(false);
            ui.share(commands, ui.button("刷新", PRIMARY, WHITE, this::refresh));
            ui.share(commands, ui.button(online ? "退出登录" : "取消关联", SURFACE, WARN, this::remove));
            ui.add(body, commands, 14);
            if (!online) {
                action("重新选择文件", this::pick);
                paragraph("刷新会重读所选文件。新增电脑后，请重新选择全部列表和配对文件。", FADED);
                signInOptions();
            } else {
                action("切换账号或高级登录设置", this::configure);
                paragraph("退出只会清除本应用的登录信息，浏览器中的微软账号仍可保持登录。", FADED);
            }
            return;
        }
        signInOptions();
        fileOption();
    }

    private void fileOption() {
        action("选择 OneDrive 文件  ·  免注册", this::pick);
        paragraph("在系统文件选择器中打开已登录的 OneDrive，进入 PureView Remote - Account，选中全部 .pvlist 和 .pvlink 文件。找不到 OneDrive 时，可先下载到手机。", FADED);
    }

    enum Destination {
        PAIRED("选择"), CODE("使用设备码"), PAIR("需配对"), CONFLICT("需核对指纹");
        final String label;
        Destination(String label) { this.label = label; }
    }

    static Destination destination(String id, Pairing known, Pairing cloud) {
        if (known != null && cloud != null && !cloud.pin.equals(known.pin)) return Destination.CONFLICT;
        if (known != null || cloud != null) return Destination.PAIRED;
        return id != null && id.matches("[0-9]{8}") ? Destination.CODE : Destination.PAIR;
    }

    private void select(DeviceList.Device device) {
        Pairing known = ui.known(device.id), cloud = device.pairing;
        switch (destination(device.id, known, cloud)) {
            case CONFLICT -> render(null, "证书指纹已变更，已停止使用云端配对信息。请在电脑旁核实后重新扫码。");
            case PAIR -> render(null, "在对应电脑上打开「我的设备 → 同步手机配对」。等 OneDrive 上传完成后，刷新列表或重新选择文件。也可直接扫码。");
            case CODE -> {
                panel.dismiss();
                ui.fromDeviceId(device.id);
            }
            case PAIRED -> {
                panel.dismiss();
                ui.fromDirectory(cloud == null ? known : cloud);
            }
        }
    }

    private void pick() {
        try { ui.startActivityForResult(LocalDirectory.picker(), PICK); }
        catch (RuntimeException invalid) { render(null, "无法打开系统文件选择器。"); }
    }

    private void configure() {
        panel.setTitle("高级登录设置");
        body.removeAllViews();
        String saved = login.clientId();
        String preferred = MicrosoftLogin.preferredClientId(saved, BuildConfig.MICROSOFT_CLIENT_ID);
        boolean online = login.enabled();
        paragraph("请在系统浏览器的微软页面完成登录。更改应用或目录后需重新授权。", FADED);
        if (preferred.isEmpty()) {
            paragraph("此版本尚未配置登录。首次使用需在 Microsoft Entra 注册支持个人账号的应用，添加 Android 平台并填写下方公开 ID。无需客户端密钥。", WARN);
            if (!online) fileOption();
            registration();
        } else {
            paragraph(MicrosoftLogin.validClientId(saved) ? "已填入上次使用的公开客户端 ID 和目录。"
                    : "已填入内置客户端 ID。使用应用专属目录时，电脑端应登录同一应用。", MINT);
        }
        paragraph("应用程序（客户端）ID", WHITE);
        EditText id = ui.field("请粘贴公开客户端 ID", false, 64);
        id.setSingleLine(true);
        id.setText(preferred);
        ui.add(body, id, 14);
        RadioGroup directory = new RadioGroup(ui);
        RadioButton normal = option("Windows OneDrive 目录");
        RadioButton app = option("应用专属目录");
        directory.addView(app);
        directory.addView(normal);
        ui.add(body, directory, 12);
        TextView hint = ui.label("", 14, FADED, false);
        directory.setOnCheckedChangeListener((group, selected) -> hint.setText(app.isChecked()
                ? "适合 Windows 应用内登录，需要相同的应用 ID。微软要求授予应用文件夹读写权限，手机只读取设备文件。"
                : "适合 Windows 自动识别的同步目录。微软的 Files.Read 授权可读取整个网盘，本应用仅访问 PureView Remote - Account。若只想授权指定文件，请用免注册方式。"));
        (MicrosoftLogin.preferredAppFolder(saved, login.appFolder()) ? app : normal).setChecked(true);
        ui.add(body, hint, 6);
        if (MicrosoftLogin.validClientId(BuildConfig.MICROSOFT_CLIENT_ID)) {
            action("使用内置应用和专属目录", () -> {
                id.setText(BuildConfig.MICROSOFT_CLIENT_ID);
                app.setChecked(true);
            });
        }
        CheckBox confirm = new CheckBox(ui);
        if (online) {
            confirm.setText("确认在新账号授权并成功读取目录后替换本机登录。取消或失败将保留原账号。");
            confirm.setTextColor(WHITE);
            ui.add(body, confirm, 10);
        }
        Consumer<MicrosoftLogin.Prompt> start = prompt -> {
            String clientId = id.getText().toString().trim();
            if (!MicrosoftLogin.validClientId(clientId)) {
                id.setError("请填写应用注册中的客户端 ID，勿输入账号、密码或密钥。");
                id.requestFocus();
                return;
            }
            if (online && !confirm.isChecked()) {
                Toast.makeText(ui, "请先确认替换本机登录。", Toast.LENGTH_SHORT).show();
                return;
            }
            authorize(clientId, app.isChecked(), prompt);
        };
        ui.add(body, ui.button("继续前往微软", PRIMARY, WHITE,
                () -> start.accept(MicrosoftLogin.Prompt.CHOOSE)), 14);
        action("用其他账号登录", () -> start.accept(MicrosoftLogin.Prompt.SIGN_IN));
        if (!preferred.isEmpty()) {
            if (!online) fileOption();
            registration();
        }
        action("返回我的设备", this::show);
    }

    private void registration() {
        paragraph("注册时选择「身份验证 → 添加平台 → Android」。\n包名  " + ui.getPackageName()
                + "\n签名哈希  " + ui.getString(R.string.login_signature)
                + "\n在应用概述中复制「应用程序（客户端）ID」。请仅使用自己的应用或受信任的 PureView 配置。", FADED);
        action("打开 Microsoft Entra 应用注册", () -> {
            try {
                ui.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(
                        "https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade")));
            } catch (RuntimeException unavailable) {
                Toast.makeText(ui, "请在浏览器中打开 entra.microsoft.com，进入「应用注册」。", Toast.LENGTH_LONG).show();
            }
        });
        LinearLayout copy = ui.stack(false);
        ui.share(copy, ui.button("复制签名哈希", SURFACE, BLUE,
                () -> copyPublic("签名哈希", ui.getString(R.string.login_signature))));
        ui.share(copy, ui.button("复制回调地址", SURFACE, BLUE,
                () -> copyPublic("回调地址", login.redirectUri().toString())));
        ui.add(body, copy, 8);
    }

    private void copyPublic(String label, String text) {
        try {
            ui.getSystemService(ClipboardManager.class).setPrimaryClip(ClipData.newPlainText(label, text));
            Toast.makeText(ui, label + "已复制", Toast.LENGTH_SHORT).show();
        } catch (RuntimeException unavailable) {
            Toast.makeText(ui, "无法使用剪贴板，请检查系统设置。", Toast.LENGTH_SHORT).show();
        }
    }

    private RadioButton option(String text) {
        RadioButton button = new RadioButton(ui);
        button.setMinHeight(ui.dp(48));
        button.setId(android.view.View.generateViewId());
        button.setText(text);
        button.setTextColor(WHITE);
        return button;
    }

    private void progress() {
        busy = true;
        if (!open()) return;
        body.removeAllViews();
        paragraph("正在读取设备目录…", BLUE);
    }

    private <T> void background(Callable<T> job, Consumer<T> done, String failure) {
        if (disposed) return;
        worker.submit(() -> {
            try {
                T result = job.call();
                ui.runOnUiThread(() -> { if (!disposed) done.accept(result); });
            } catch (Exception error) {
                ui.runOnUiThread(() -> render(null, failure));
            }
        });
    }

    private void remove() {
        body.removeAllViews();
        boolean online = login.enabled();
        panel.setTitle(online ? "退出微软账号？" : "取消文件关联？");
        if (online) {
            paragraph("将清除本机保存的微软登录凭据。你可以保留公开客户端 ID 和目录选项，方便下次登录。", FADED);
            if (local.enabled()) paragraph("原先选择的本地文件仍可从「我的设备」访问。", FADED);
            action("退出并保留公开配置", () -> removeSource(true, true));
            action("退出并清除登录配置", () -> removeSource(true, false));
        } else {
            paragraph("仅移除本应用的文件读取权限。OneDrive 文件不会被删除。", FADED);
            action("确认取消关联", () -> removeSource(false, false));
        }
        action("取消", this::show);
    }

    private void removeSource(boolean online, boolean keepConfiguration) {
        progress();
        background(() -> {
            if (online) login.clear(keepConfiguration);
            else local.clear();
            return true;
        }, ok -> render(null, ""), "无法清除登录信息，请重试。");
    }

    private void refresh() {
        progress();
        if (login.enabled()) background(login::load, session -> readOnline(session, false), "登录已失效，请重新登录。");
        else background(local::refresh, list -> render(list, ""), "无法读取列表。请检查文件权限或重新选择全部设备文件。");
    }

    boolean result(int request, int code, Intent data) {
        if (request != LOGIN && request != PICK) return false;
        // Reopening a result must not concurrently refresh and re-save the previous login.
        ensurePanel();
        if (code != Activity.RESULT_OK || data == null) {
            if (request == LOGIN) login.cancelPending();
            render(null, "已取消。");
            return true;
        }
        progress();
        if (request == PICK) {
            background(() -> local.attach(data), list -> render(list, ""),
                    "请选择完整的 .pvlist 和 .pvlink 文件。如果云盘不支持长期读取，请先下载到手机后再选择。");
        } else {
            try { login.complete(data, session -> readOnline(session, true)); }
            catch (RuntimeException invalid) { render(null, "微软登录未完成，请检查注册信息。"); }
        }
        return true;
    }

    private void readOnline(MicrosoftLogin.Session session, boolean signingIn) {
        if (disposed) return;
        if (session == null) { render(null, "微软登录未完成，请检查网络和授权，或核对高级登录设置。"); return; }
        try {
            login.access(session, token -> {
                if (disposed) return;
                if (token == null) { render(null, "登录已失效，请重新登录。"); return; }
                background(() -> {
                    // Refresh-token rotation belongs to the current account. A replacement
                    // account must also prove it can read the selected directory first.
                    if (!signingIn) login.save(session);
                    List<DeviceList.Device> list;
                    try {
                        list = DeviceList.merge(GraphDirectory.read(token, session.appFolder));
                    } catch (IOException safe) {
                        String reason = safe.getMessage();
                        return (Runnable) () -> render(null, reason == null ? "无法读取设备目录。" : reason);
                    }
                    if (signingIn) login.save(session);
                    return (Runnable) () -> render(list, "");
                }, Runnable::run, "无法安全保存登录状态，请检查手机的安全存储。");
            });
        } catch (RuntimeException error) { render(null, "无法读取登录状态，请重新登录。"); }
    }

    void close() {
        disposed = true;
        worker.shutdownNow();
        login.dispose();
    }
}
