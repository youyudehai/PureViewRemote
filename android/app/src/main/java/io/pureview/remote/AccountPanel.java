package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.ScrollView;
import android.widget.TextView;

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

    void show() {
        ScrollView scroll = new ScrollView(ui);
        body = ui.stack(true);
        body.setPadding(ui.dp(21), 0, ui.dp(21), ui.dp(18));
        scroll.addView(body);
        panel = new AlertDialog.Builder(ui).setTitle("我的设备").setView(scroll)
                .setNegativeButton("关闭", null).create();
        ui.present(panel);
        if (busy) progress();
        else if (login.enabled() || local.enabled()) refresh();
        else render(null, "");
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
                    boolean available = device.pairing != null || ui.known(device.id) != null;
                    String line = device.label + "\n" + device.id + (available ? "   ·   选择" : "   ·   需配对");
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
            } else {
                paragraph("退出只会清除本应用的登录信息，浏览器中的微软账号仍可保持登录。", FADED);
            }
            return;
        }
        action("选择 OneDrive 文件  ·  免注册", this::pick);
        paragraph("在系统文件选择器中打开 PureView Remote - Account，选中全部 .pvlist 和 .pvlink 文件。找不到 OneDrive 时，可先下载到手机。", FADED);
        action("登录微软账号", this::configure);
        paragraph("通过系统浏览器登录个人微软账号，需要公开的应用程序 ID。两种入口都不需要同步密钥。", FADED);
    }

    private void select(DeviceList.Device device) {
        Pairing known = ui.known(device.id), cloud = device.pairing;
        if (known != null && cloud != null && !cloud.pin.equals(known.pin)) {
            render(null, "证书指纹已变更，已停止使用云端配对信息。请在电脑旁核实后重新扫码。");
            return;
        }
        if (known == null && cloud == null) {
            render(null, "在对应电脑上打开「我的设备 → 同步手机配对」。等 OneDrive 上传完成后，刷新列表或重新选择文件。也可直接扫码。");
            return;
        }
        panel.dismiss();
        ui.fromDirectory(cloud == null ? known : cloud);
    }

    private void pick() {
        try { ui.startActivityForResult(LocalDirectory.picker(), PICK); }
        catch (RuntimeException invalid) { render(null, "无法打开系统文件选择器。"); }
    }

    private void configure() {
        body.removeAllViews();
        paragraph("使用电脑端相同的个人微软账号。只填写自己注册或信任的公开客户端 ID。", FADED);
        EditText id = ui.field("应用程序（客户端）ID", false, 36);
        id.setSingleLine(true);
        ui.add(body, id, 14);
        RadioGroup directory = new RadioGroup(ui);
        RadioButton normal = option("Windows OneDrive 目录");
        RadioButton app = option("应用专属目录");
        directory.addView(normal);
        directory.addView(app);
        ui.add(body, directory, 12);
        TextView hint = ui.label("", 14, FADED, false);
        directory.setOnCheckedChangeListener((group, selected) -> hint.setText(app.isChecked()
                ? "适合 Windows 应用内登录，需要相同的应用 ID。微软要求授予应用文件夹读写权限，手机只读取设备文件。"
                : "适合 Windows 自动识别的同步目录。微软的 Files.Read 授权可读取整个网盘，本应用仅访问 PureView Remote - Account。若只想授权指定文件，请用免注册方式。"));
        normal.setChecked(true);
        ui.add(body, hint, 6);
        action("前往 Microsoft 登录", () -> {
            String clientId = id.getText().toString().trim();
            if (!MicrosoftLogin.validClientId(clientId)) { id.setError("请输入有效的客户端 ID"); return; }
            try { ui.startActivityForResult(login.browser(clientId, app.isChecked()), LOGIN); }
            catch (RuntimeException error) { render(null, "无法打开授权页面，请检查系统浏览器。"); }
        });
        action("返回", () -> render(null, ""));
    }

    private RadioButton option(String text) {
        RadioButton button = new RadioButton(ui);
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
        progress();
        background(() -> {
            if (login.enabled()) login.clear();
            local.clear();
            return true;
        }, ok -> render(null, ""), "无法清除登录信息，请重试。");
    }

    private void refresh() {
        progress();
        if (login.enabled()) background(login::load, this::readOnline, "登录已失效，请退出并重新登录。");
        else background(local::refresh, list -> render(list, ""), "无法读取列表。请检查文件权限或重新选择全部设备文件。");
    }

    boolean result(int request, int code, Intent data) {
        if (request != LOGIN && request != PICK) return false;
        if (!open()) show();
        if (code != Activity.RESULT_OK || data == null) {
            render(null, "已取消。");
            return true;
        }
        progress();
        if (request == PICK) {
            background(() -> local.attach(data), list -> render(list, ""),
                    "请选择完整的 .pvlist 和 .pvlink 文件。如果云盘不支持长期读取，请先下载到手机后再选择。");
        } else {
            try { login.complete(data, this::readOnline); }
            catch (RuntimeException invalid) { render(null, "微软登录未完成，请检查注册信息。"); }
        }
        return true;
    }

    private void readOnline(MicrosoftLogin.Session session) {
        if (disposed) return;
        if (session == null) { render(null, "微软登录未完成，请核对客户端 ID、回调地址和授权。"); return; }
        try {
            login.access(session, token -> {
                if (disposed) return;
                if (token == null) { render(null, "登录已失效，请重新登录。"); return; }
                background(() -> {
                    login.save(session);
                    try {
                        List<DeviceList.Device> list = DeviceList.merge(GraphDirectory.read(token, session.appFolder));
                        return (Runnable) () -> render(list, "");
                    } catch (IOException safe) {
                        String reason = safe.getMessage();
                        return (Runnable) () -> render(null, reason == null ? "无法读取设备目录。" : reason);
                    }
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
