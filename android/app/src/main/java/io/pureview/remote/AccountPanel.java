package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Intent;
import android.content.res.ColorStateList;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.view.View;
import android.view.ContextThemeWrapper;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.TextView;
import android.widget.Toast;

import java.io.IOException;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.function.Consumer;

import static io.pureview.remote.HomeDevice.Method;
import static io.pureview.remote.AccountPage.Section;

/** User-selected documents and Graph are independent sources, never implicitly mixed. */
final class AccountPanel {
    private static final int PICK = 9181;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Runnable timeout = this::checkExpiry;
    private final MainActivity ui;
    private final LocalDirectory local;
    private final MicrosoftLogin login;
    final DevicePreconnect preconnect;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private AccountPage page;
    private String progressNote = "", accountNote = "";
    private HomeTheme theme;
    private LinearLayout body;
    private boolean busy, disposed, checkingRedirect;
    private String nextRedirect;
    private Connection connection;
    private List<DeviceList.Device> catalog = Collections.emptyList();
    private String catalogVersion = "";
    private boolean fileCatalog, appCatalog, loading;

    // Poll only while the device list is visible. Presence work must never
    // occupy the serial login / connection worker or write back a stale login.
    private final ExecutorService observer = Executors.newSingleThreadExecutor();
    private final Runnable checkStatus = this::pollPresence;
    private DevicePresence signals = new DevicePresence();
    private Future<?> pendingStatus;
    private long nextStatus, sampledAt;
    private int pollId, misses;
    private boolean foreground;

    DevicePresence.State presence(String id) {
        if (fileCatalog || !validCatalog() || SystemClock.elapsedRealtime() - sampledAt > 150_000)
            return DevicePresence.State.UNKNOWN;
        return signals.state(id, System.currentTimeMillis() / 1000);
    }

    private void cancelPresence() {
        pollId++;
        if (pendingStatus != null) pendingStatus.cancel(true);
        pendingStatus = null;
    }

    private void acceptPresence(DevicePresence result) {
        signals = result == null ? new DevicePresence() : result;
        sampledAt = SystemClock.elapsedRealtime();
        misses = result == null ? Math.min(3, misses + 1) : 0;
        nextStatus = sampledAt + (30_000L << misses);
    }

    private void pollPresence() {
        main.removeCallbacks(checkStatus);
        if (!foreground || disposed) return;
        main.postDelayed(checkStatus, 10_000);
        if (!busy && open() && page.section() == Section.INFO && !login.waiting()) ui.profile().sync(false);
        if (!ui.atHome() || busy || connection != null || pendingStatus != null || fileCatalog
                || catalog.isEmpty() || !validCatalog() || login.waiting()
                || SystemClock.elapsedRealtime() < nextStatus) return;
        String version = catalogVersion;
        int ticket = ++pollId;
        pendingStatus = observer.submit(() -> {
            DevicePresence result = null;
            boolean needsLogin = false;
            try {
                MicrosoftLogin.Session session = login.load();
                // The normal account workflow owns token rotation. This reader
                // uses the existing encrypted grant without saving anything.
                if (session.matchesProfile() && version.equals(login.sessionVersion())) {
                    needsLogin = session.state.getNeedsTokenRefresh();
                    if (!needsLogin && !Thread.currentThread().isInterrupted())
                        result = GraphDirectory.presence(session.state.getAccessToken(),
                                session.appFolder, GraphDirectory.client());
                }
            } catch (Exception ignored) {
                // A presence outage must not block connecting by any method.
            }
            DevicePresence snapshot = result;
            boolean renew = needsLogin;
            main.post(() -> {
                if (ticket != pollId || disposed) return;
                pendingStatus = null;
                if (!ui.atHome() || !foreground || busy || login.waiting()
                        || !version.equals(catalogVersion) || !validCatalog()) return;
                acceptPresence(snapshot);
                ui.updateDevices();
                if (renew) refresh();
            });
        });
    }

    AccountPanel(MainActivity ui) {
        this.ui = ui;
        local = new LocalDirectory(ui);
        login = new MicrosoftLogin(ui);
        preconnect = new DevicePreconnect(ui, login, main);
        ui.profile().bind(login, false);
    }

    private boolean open() { return !disposed && page != null; }

    private void ensurePage() {
        if (open() || disposed || connection != null) return;
        theme = ui.theme();
        page = new AccountPage(ui);
        ui.mountAccount(page);
    }

    void leavePage() {
        page = null;
        body = null;
    }

    void show() {
        if (disposed || connection != null) return;
        ensurePage();
        if (busy) progress(progressNote);
        else if (login.waiting()) waiting("");
        else render("");
    }

    void profileChanged() {
        if (open() && page.section() == Section.INFO) information(accountNote);
    }

    void recreatePage() {
        if (!open()) return;
        Section previous = page.section();
        leavePage();
        ensurePage();
        if (busy || login.waiting()) show();
        else if (previous == Section.CONFIGURE) configure();
        else if (previous == Section.REMOVE) remove();
        else information(accountNote);
    }

    boolean back() {
        if (!open() || (page.section() != Section.CONFIGURE && page.section() != Section.REMOVE)) return false;
        show();
        return true;
    }

    void reselect() {
        if (open() && !back()) page.smoothScrollTo(0, 0);
    }

    boolean linked() { return login.enabled() || local.enabled(); }
    boolean loading() { return loading; }
    boolean waitingForLogin() { return login.waiting(); }

    private boolean validCatalog() {
        if (fileCatalog) return !login.enabled() && local.enabled();
        return !catalogVersion.isEmpty() && login.enabled() && appCatalog == login.appFolder()
                && catalogVersion.equals(login.sessionVersion());
    }

    List<HomeDevice> rows(RecentPairings recent) {
        boolean valid = !login.waiting() && validCatalog();
        return HomeDevice.rows(valid ? catalog : Collections.emptyList(), recent,
                valid && !fileCatalog && current(catalogVersion));
    }

    void prepareRecent(RecentPairings history, List<HomeDevice> rows) {
        if (!disposed && !busy && !open() && ui.deviceListVisible() && current(catalogVersion)) {
            HomeDevice candidate = DevicePreconnect.recent(history, rows, this::hasTrust);
            if (candidate != null && presence(candidate.id) != DevicePresence.State.OFFLINE) {
                preconnect.visit(candidate, catalogVersion);
            }
        }
    }

    private void clearCatalog() {
        preconnect.leave();
        cancelPresence();
        acceptPresence(null);
        catalog = Collections.emptyList();
        catalogVersion = "";
        fileCatalog = appCatalog = false;
        ui.updateDevices();
    }

    /** First paint is always the device list. No dialogs for a passive refresh. */
    void start() {
        if (login.waiting()) waiting("");
        else if (linked()) refresh();
    }

    void resumed() {
        foreground = true;
        pollPresence();
        if (disposed || busy || login.waiting()) return;
        if ((fileCatalog || !catalogVersion.isEmpty()) && !validCatalog()) {
            clearCatalog();
            if (linked()) refresh();
        }
    }

    void stopped() {
        foreground = false;
        main.removeCallbacks(checkStatus);
        cancelPresence();
        if (connection != null) connection.dismiss();
    }

    /** Only the bundled app-folder profile can skip the settings screen. A custom ID,
     * broader Windows directory scope, or account replacement needs explicit review. */
    static boolean directLogin(String saved, boolean appFolder, String bundled, boolean signedIn) {
        return !signedIn && MicrosoftLogin.validClientId(bundled)
                && MicrosoftLogin.preferredClientId(saved, bundled).equalsIgnoreCase(bundled)
                && MicrosoftLogin.preferredAppFolder(saved, appFolder);
    }

    void signIn() {
        if (login.waiting()) { show(); return; }
        String bundled = BuildConfig.MICROSOFT_CLIENT_ID;
        if (!busy && directLogin(login.clientId(), login.appFolder(), bundled, login.enabled())) {
            authorize(bundled, true, MicrosoftLogin.Prompt.CHOOSE);
            return;
        }
        ensurePage();
        if (busy) progress();
        else configure();
    }

    private void authorize(String id, boolean appFolder, MicrosoftLogin.Prompt prompt) {
        startBrowser(() -> login.browser(id, appFolder, prompt), false);
    }

    private void startBrowser(Callable<Intent> request, boolean choose) {
        if (busy || disposed) return;
        ensurePage();
        progress("正在准备微软登录…");
        background(request, browser -> {
            waiting("");
            try {
                ui.startActivity(choose ? Intent.createChooser(browser, "选择浏览器重新登录") : browser);
            } catch (RuntimeException unavailable) {
                waiting("无法启动浏览器，请选择其他浏览器。");
            }
        }, "无法安全保存登录请求，请确认手机安全存储可用后重试。");
    }

    private void waiting(String note) {
        busy = false;
        if (disposed) return;
        main.removeCallbacks(timeout);
        long remaining = login.remaining();
        if (remaining <= 0) { checkExpiry(); return; }
        main.postDelayed(timeout, remaining);
        ui.updateDevices();
        if (!open()) return;
        page.begin(Section.WAITING, "等待微软登录", null);
        body = page.card();
        if (!note.isEmpty()) paragraph(note, theme.warning);
        paragraph("请在浏览器完成登录，选择打开 PureView。", theme.ink);
        paragraph("无法返回时，可改用 Chrome 或三星浏览器。", theme.muted);
        action("换个浏览器登录", () -> startBrowser(login::retryBrowser, true));
        action("取消本次登录", () -> stopWaiting("已取消本次微软登录。"));
    }

    private void checkExpiry() {
        if (disposed || busy || !login.waiting()) return;
        if (login.remaining() > 0) waiting("");
        else stopWaiting("本次登录已超时，请重新登录。");
    }

    private void stopWaiting(String message) {
        main.removeCallbacks(timeout);
        progress("正在结束本次登录…");
        background(() -> { login.cancelPending(); return true; },
                done -> render(message), "无法清除本次登录请求，请稍后重试。");
    }

    boolean redirect(String url) {
        // Browser lifecycle events and result codes are not OAuth responses.
        if (disposed || !login.waiting() || url == null || url.length() > 32768) return false;
        if (checkingRedirect) {
            // A late response from the old browser can precede the new one.
            // Keep one more result only until this check finishes.
            nextRedirect = url;
            return true;
        }
        if (busy) return false;
        checkingRedirect = true;
        main.removeCallbacks(timeout);
        if (ui.atHome()) ensurePage();
        progress("正在核对微软登录结果…");
        background(() -> login.consume(url), exchange -> {
            checkingRedirect = false;
            String queued = nextRedirect;
            nextRedirect = null;
            if (exchange.response == null && login.waiting() && queued != null) {
                busy = false;
                if (redirect(queued)) return;
            }
            if (exchange.response == null) {
                if (login.waiting()) waiting(exchange.message);
                else render(exchange.message);
                return;
            }
            progress("正在完成微软授权…");
            try {
                login.complete(exchange, (session, error) -> {
                    if (disposed) return;
                    if (session == null) render(error);
                    else {
                        progress();
                        readOnline(session, true);
                    }
                });
            } catch (RuntimeException badResponse) {
                render("已收到登录回调，无法完成验证，请重新登录。");
            }
        }, "无法核对本次登录信息，请重新登录。");
        return true;
    }

    private void signInOptions() {
        ui.add(body, ui.button("登录微软账号", theme.primary, 0xffffffff, this::signIn), 10);
        paragraph("同一账号可同步资料并直接连接已开启被控服务的电脑。", theme.muted);
    }

    private void paragraph(String text, int color) {
        ui.add(body, ui.label(text, 14, color, false), 10);
    }

    private void action(String label, Runnable task) {
        ui.add(body, ui.button(label, theme.tint, theme.ink, task), 10);
    }

    // Only a successful Graph read of this exact app-folder session supplies a version.
    private boolean current(String version) {
        return !version.isEmpty() && login.enabled() && login.appFolder() && !login.waiting()
                && version.equals(login.sessionVersion());
    }

    private void loaded(List<DeviceList.Device> devices, String version, boolean closeSettings) {
        loaded(devices, version, closeSettings, new DevicePresence());
    }

    private void loaded(List<DeviceList.Device> devices, String version, boolean closeSettings, DevicePresence snapshot) {
        if (disposed) return;
        cancelPresence();
        acceptPresence(snapshot);
        catalog = devices;
        catalogVersion = version;
        fileCatalog = version.isEmpty();
        appCatalog = !fileCatalog && login.appFolder();
        ui.profile().bind(login, closeSettings);
        if (appCatalog) ui.profile().sync(true);
        // An explicit sign-in or file import changes the active account. Clear
        // any manual draft opened while the picker was away. A refresh stays put.
        if (closeSettings) ui.showDevices();
        render("");
    }

    private void render(String message) {
        if (disposed) return;
        checkingRedirect = false;
        nextRedirect = null;
        if (loading && !message.isEmpty()) acceptPresence(null);
        busy = loading = false;
        ui.profile().bind(login, false);
        if (open()) ui.profile().sync(false);
        ui.updateDevices();
        if (!open()) {
            ui.directoryMessage(message);
            return;
        }
        information(message);
    }

    private void information(String message) {
        accountNote = message;
        page.begin(Section.INFO, "账号信息", null);
        body = page.card();
        boolean online = login.enabled(), files = local.enabled();
        String path = online ? login.appFolder() ? "OneDrive 应用专属目录" : "Windows 同步目录"
                : files ? "已选 OneDrive 文件" : "";
        page.accountStatus(body, online, validCatalog(), path, catalog.size());
        if (!message.isEmpty()) paragraph(message, theme.warning);
        if (online) {
            if (!login.appFolder()) paragraph("同账号连接需使用应用专属目录。", theme.muted);
        } else signInOptions();

        LinearLayout actions = page.card();
        page.link(actions, R.drawable.home_account, online ? "切换账号与登录设置" : "高级登录设置", theme.ink, this::configure);
        if (!online) {
            page.link(actions, R.drawable.home_cloud, files ? "重新选择文件" : "导入 OneDrive 文件", theme.ink, this::pick);
            if (files) page.link(actions, R.drawable.home_logout, "取消关联", theme.warning, this::remove);
        }
        page.link(actions, R.drawable.home_info, "内置组网与开源许可", theme.ink, ui::license);
        if (online) page.link(actions, R.drawable.home_logout, "退出登录", theme.warning, this::remove);
    }

    private void fileOption() {
        action("导入 OneDrive 文件", this::pick);
        paragraph("在系统文件选择器中打开已登录的 OneDrive，进入 PureView Remote - Account，选中全部 .pvlist 和 .pvlink 文件。找不到 OneDrive 时，可先下载到手机。", theme.muted);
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

    /** An open chooser or manual form cannot outlive its corresponding device list. */
    boolean currentRow(HomeDevice row) {
        return !disposed && !login.waiting() && row.synced != null && validCatalog()
                && catalog.contains(row.synced);
    }

    boolean validOrigin(HomeDevice row) {
        return currentRow(row)
                && destination(row.id, ui.known(row.id), row.synced.pairing) != Destination.CONFLICT;
    }

    boolean hasTrust(HomeDevice row) { return row.account && login.hasTrust(row.id); }

    void forgetTrust(String did) {
        preconnect.stop();
        login.forgetTrust(did);
    }

    void trustResult(HomeDevice row, AccountTrust trust) {
        if (row != null && row.id.equals(trust.deviceId) && current(trust.version) && validOrigin(row))
            login.trustResult(trust);
    }

    void choose(HomeDevice row, Method choice) { choose(row, choice, false); }

    void reverify(HomeDevice row) { choose(row, Method.ACCOUNT, true); }

    private void choose(HomeDevice row, Method choice, boolean reverify) {
        if (disposed || open() || !ui.atHome()) return;
        if (busy && (!loading || row.synced != null)) {
            ui.directoryMessage("正在同步设备，请稍后再连接。");
            return;
        }
        if (login.waiting()) { show(); return; }
        DeviceList.Device device = row.synced;
        Pairing known = ui.known(row.id);
        if (device != null && (!validCatalog() || !catalog.contains(device))) {
            clearCatalog();
            ui.directoryMessage("登录状态已更改，请刷新设备列表。");
            return;
        }
        Pairing cloud = device == null ? null : device.pairing;
        if (row.conflict || destination(row.id, known, cloud) == Destination.CONFLICT) {
            ui.directoryMessage("电脑证书指纹已变更。请先在电脑旁核对身份，再移除旧配对并重新扫码。");
            return;
        }
        if (row.paired != (known != null) || !row.offers(choice)) {
            ui.directoryMessage("请先核对电脑身份并扫码配对，或刷新设备列表。");
            return;
        }
        if (choice != Method.ACCOUNT || reverify || !preconnect.targets(row.id)) preconnect.stop();
        if (choice == Method.ACCOUNT) {
            if (device == null || !current(catalogVersion)) {
                clearCatalog();
                ui.directoryMessage("登录状态已更改，请刷新设备列表。");
                return;
            }
            connection = new Connection(row, catalogVersion);
            connection.start(reverify);
            return;
        }
        // No Microsoft request on either manual path. An unfamiliar numeric
        // device takes the existing first-contact certificate preview route.
        if (known != null || row.id.matches("[0-9]{8}")) ui.prepareManual(row, choice, known);
        else if (cloud != null) ui.confirmLegacyPairing(row, choice, cloud);
    }

    /** A request belongs to a single visible panel and a single encrypted login.
     * Dismissing it must also invalidate late OAuth and Graph callbacks. */
    private final class Connection implements View.OnAttachStateChangeListener {
        private static final String SIGN_IN = "登录状态已更改或过期，请重新登录并刷新设备列表。";
        private final long startedAt = android.os.SystemClock.elapsedRealtime();
        private final HomeDevice row;
        private final DeviceList.Device device;
        private final Pairing known;
        private final LinearLayout owner = ui.stack(true);
        private final AlertDialog prompt;
        private final TextView state;
        private final Runnable deadline = () -> finish(null, AccountAccess.TIMEOUT);
        private volatile String version;
        private volatile boolean cancelled;
        private Future<?> task;

        Connection(HomeDevice row, String version) {
            this.row = row;
            this.device = row.synced;
            this.known = ui.known(device.id);
            this.version = version;
            owner.setPadding(ui.dp(22), ui.dp(22), ui.dp(22), ui.dp(6));
            TextView name = ui.label(device.label, 19, ui.theme().ink, true);
            name.setSingleLine();
            name.setEllipsize(android.text.TextUtils.TruncateAt.END);
            ui.add(owner, name, 0);
            android.widget.ProgressBar progress = new android.widget.ProgressBar(ui, null,
                    android.R.attr.progressBarStyleHorizontal);
            progress.setIndeterminate(true);
            progress.setIndeterminateTintList(ColorStateList.valueOf(ui.theme().accent));
            ui.add(owner, progress, 9);
            state = ui.label("正在连接…", 14, ui.theme().muted, false);
            ui.add(owner, state, 4);
            prompt = new AlertDialog.Builder(ui, ui.theme().dialogTheme)
                    .setView(owner).setNegativeButton("取消", null).create();
        }

        private boolean active() { return !cancelled && current(version); }

        void start(boolean reverify) {
            busy = true;
            ui.beginLandscape();
            owner.addOnAttachStateChangeListener(this);
            ui.present(prompt);
            main.postDelayed(deadline, AccountAccess.TIMEOUT_MS);
            task = worker.submit(() -> {
                try {
                    MicrosoftLogin.Session session = login.load();
                    if (!active() || !session.appFolder || !session.matchesProfile()) throw new IOException();
                    AccountTrust cached = reverify ? null : login.cached(device.id, version);
                    if (cached != null) {
                        AccountAccess.Grant grant = login.resume(session, cached, known, device.pairing);
                        if (grant != null) {
                            main.post(() -> finish(grant, cached, ""));
                            return;
                        }
                    }
                    main.post(() -> authorizeRequest(session));
                } catch (AccountAccess.Failure mismatch) {
                    main.post(() -> finish(null, mismatch.getMessage()));
                } catch (Exception invalid) {
                    main.post(() -> finish(null, SIGN_IN));
                }
            });
        }

        private void authorizeRequest(MicrosoftLogin.Session session) {
            if (!active() || !session.appFolder) { finish(null, SIGN_IN); return; }
            preconnect.stop();
            state.setText("正在通过 OneDrive 验证…");
            try {
                login.access(session, token -> {
                    if (!active() || token == null) { finish(null, SIGN_IN); return; }
                    task = worker.submit(() -> request(session, token));
                });
            } catch (RuntimeException invalid) {
                finish(null, SIGN_IN);
            }
        }

        private void request(MicrosoftLogin.Session session, String token) {
            try {
                if (!active()) { main.post(() -> finish(null, SIGN_IN)); return; }
                String previous = version;
                login.save(session, previous, false); // AppAuth may have rotated the refresh token.
                version = login.sessionVersion();
                main.post(() -> {
                    if (!disposed && previous.equals(catalogVersion) && current(version)) {
                        catalogVersion = version;
                        ui.updateDevices();
                    }
                });
                AccountMailbox box = new AccountMailbox(token, device.id);
                AccountAccess.Grant grant = AccountAccess.request(box, device.id, known, device.pairing, this::active);
                AccountTrust enrollment = login.prepare(session, grant, version);
                main.post(() -> finish(grant, enrollment, ""));
            } catch (AccountAccess.Failure safe) {
                main.post(() -> finish(null, safe.getMessage()));
            } catch (Exception unavailable) {
                main.post(() -> finish(null, "无法完成同账号连接，请检查 OneDrive 和电脑设置后重试。"));
            }
        }

        private void finish(AccountAccess.Grant grant, String message) { finish(grant, null, message); }

        private void finish(AccountAccess.Grant grant, AccountTrust trust, String message) {
            if (cancelled) return;
            stopRequest();
            try {
                if (!prompt.isShowing() || disposed || ui.isFinishing() || ui.isDestroyed()) return;
                prompt.dismiss();
                if (!current(version)) {
                    clearCatalog();
                    ui.directoryMessage(SIGN_IN);
                } else if (!validOrigin(row)) {
                    ui.directoryMessage("登录状态或电脑证书已更改，请重新核对设备。");
                } else if (grant == null) ui.accountUnavailable(row, message);
                else ui.fromAccount(row, grant.pc, grant.seed, grant.meshSecret, trust, startedAt);
            } finally {
                // If adopted, ownership has already moved to ControlScreen.
                preconnect.stop();
                ui.endLandscapeIfIdle();
            }
        }

        void dismiss() {
            cancel();
            if (prompt.isShowing()) prompt.dismiss();
        }

        void cancel() {
            if (cancelled) return;
            preconnect.stop();
            stopRequest();
            ui.endLandscapeIfIdle();
        }

        private void stopRequest() {
            cancelled = true;
            owner.removeOnAttachStateChangeListener(this);
            main.removeCallbacks(deadline);
            if (task != null) task.cancel(true);
            if (connection == this) {
                connection = null;
                busy = false;
            }
        }

        @Override public void onViewAttachedToWindow(View view) {}
        @Override public void onViewDetachedFromWindow(View view) { cancel(); }
    }

    void pick() {
        if (busy || disposed || login.waiting() || login.enabled()) return;
        try { ui.startActivityForResult(LocalDirectory.picker(), PICK); }
        catch (RuntimeException invalid) { render("无法打开系统文件选择器。"); }
    }

    private void configure() {
        if (!open() || busy) return;
        page.begin(Section.CONFIGURE, "高级登录设置", this::show);
        body = page.card();
        String saved = login.clientId();
        String preferred = MicrosoftLogin.preferredClientId(saved, BuildConfig.MICROSOFT_CLIENT_ID);
        boolean online = login.enabled();
        paragraph("请在系统浏览器的微软页面完成登录。更改应用或目录后需重新授权。", theme.muted);
        if (preferred.isEmpty()) {
            paragraph("此版本尚未配置登录。首次使用需在 Microsoft Entra 注册支持个人账号的应用，添加 Android 平台并填写下方公开 ID。无需客户端密钥。", theme.warning);
            if (!online) fileOption();
            registration();
        } else {
            paragraph(MicrosoftLogin.validClientId(saved) ? "已填入上次使用的公开客户端 ID 和目录。"
                    : "已填入内置客户端 ID。使用应用专属目录时，电脑端应登录同一应用。", theme.accent);
        }
        paragraph("应用程序（客户端）ID", theme.ink);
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
        TextView hint = ui.label("", 14, theme.muted, false);
        directory.setOnCheckedChangeListener((group, selected) -> hint.setText(app.isChecked()
                ? "适合 Windows 应用内登录，需要相同的应用 ID。手机读取设备、同步昵称和头像，选择同账号连接时会写入临时请求。"
                : "适合 Windows 自动识别的同步目录。微软的 Files.Read 授权可读取整个网盘，本应用仅访问 PureView Remote - Account。若只想授权指定文件，请用免注册方式。"));
        (MicrosoftLogin.preferredAppFolder(saved, login.appFolder()) ? app : normal).setChecked(true);
        ui.add(body, hint, 6);
        if (MicrosoftLogin.validClientId(BuildConfig.MICROSOFT_CLIENT_ID)) {
            action("使用内置应用和专属目录", () -> {
                id.setText(BuildConfig.MICROSOFT_CLIENT_ID);
                app.setChecked(true);
            });
        }
        CheckBox confirm = new CheckBox(new ContextThemeWrapper(ui, theme.dialogTheme));
        confirm.setButtonTintList(ColorStateList.valueOf(theme.accent));
        if (online) {
            confirm.setText("确认在新账号授权并成功读取目录后替换本机登录。取消或失败将保留原账号。");
            confirm.setTextColor(theme.ink);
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
        ui.add(body, ui.button("继续前往微软", theme.primary, 0xffffffff,
                () -> start.accept(MicrosoftLogin.Prompt.CHOOSE)), 14);
        action("用其他账号登录", () -> start.accept(MicrosoftLogin.Prompt.SIGN_IN));
        if (!preferred.isEmpty()) {
            if (!online) fileOption();
            registration();
        }
        action("返回账号信息", this::show);
    }

    private void registration() {
        paragraph("注册时选择「身份验证 → 添加平台 → Android」。\n包名  " + ui.getPackageName()
                + "\n签名哈希  " + ui.getString(R.string.login_signature)
                + "\n在应用概述中复制「应用程序（客户端）ID」。请仅使用自己的应用或受信任的 PureView 配置。", theme.muted);
        action("打开 Microsoft Entra 应用注册", () -> {
            try {
                ui.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(
                        "https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade")));
            } catch (RuntimeException unavailable) {
                Toast.makeText(ui, "请在浏览器中打开 entra.microsoft.com，进入「应用注册」。", Toast.LENGTH_LONG).show();
            }
        });
        LinearLayout copy = ui.stack(false);
        ui.share(copy, ui.button("复制签名哈希", theme.tint, theme.accent,
                () -> copyPublic("签名哈希", ui.getString(R.string.login_signature))));
        ui.share(copy, ui.button("复制回调地址", theme.tint, theme.accent,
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
        RadioButton button = new RadioButton(new ContextThemeWrapper(ui, theme.dialogTheme));
        button.setButtonTintList(ColorStateList.valueOf(theme.accent));
        button.setMinHeight(ui.dp(48));
        button.setId(android.view.View.generateViewId());
        button.setText(text);
        button.setTextColor(theme.ink);
        return button;
    }

    private void progress() { progress("正在读取设备目录…"); }

    private void progress(String message) {
        busy = true;
        progressNote = message;
        if (!open()) return;
        page.begin(Section.PROGRESS, "账号信息", null);
        body = page.card();
        paragraph(message, theme.accent);
    }

    private <T> void background(Callable<T> job, Consumer<T> done, String failure) {
        if (disposed) return;
        worker.submit(() -> {
            try {
                T result = job.call();
                ui.runOnUiThread(() -> { if (!disposed) done.accept(result); });
            } catch (Exception error) {
                ui.runOnUiThread(() -> render(failure));
            }
        });
    }

    private void remove() {
        if (!open() || busy) return;
        boolean online = login.enabled();
        page.begin(Section.REMOVE, online ? "退出微软账号？" : "取消文件关联？", this::show);
        body = page.card();
        if (online) {
            paragraph("将清除本机保存的微软登录凭据和设备快连密钥。你可以保留公开客户端 ID 和目录选项，方便下次登录。", theme.muted);
            if (local.enabled()) paragraph("原先选择的本地文件仍可从「我的设备」访问。", theme.muted);
            action("退出并保留公开配置", () -> removeSource(true, true));
            action("退出并清除登录配置", () -> removeSource(true, false));
        } else {
            paragraph("仅移除本应用的文件读取权限。OneDrive 文件不会被删除。", theme.muted);
            action("确认取消关联", () -> removeSource(false, false));
        }
        action("取消", this::show);
    }

    private void removeSource(boolean online, boolean keepConfiguration) {
        clearCatalog();
        progress("正在清除本机登录信息…");
        background(() -> {
            if (online) login.clear(keepConfiguration);
            else local.clear();
            return true;
        }, ok -> {
            ui.profile().bind(login, true);
            render("");
            if (linked()) refresh();
        }, "无法清除登录信息，请重试。");
    }

    void refresh() {
        if (disposed || busy || !linked()) return;
        if (login.waiting()) { show(); return; }
        preconnect.leave();
        progress();
        cancelPresence();
        loading = true;
        ui.directoryMessage("");
        ui.updateDevices();
        if (login.enabled()) {
            String version = login.sessionVersion();
            background(login::load, session -> {
                if (!version.equals(login.sessionVersion())) render("登录状态已更改，请刷新设备列表。");
                else readOnline(session, false);
            }, "登录已失效，请重新登录。");
        } else {
            background(local::refresh, list -> loaded(list, "", false),
                    "无法读取列表。请检查文件权限或重新选择全部设备文件。");
        }
    }

    boolean result(int request, int code, Intent data) {
        if (request != PICK) return false;
        ensurePage();
        if (code != Activity.RESULT_OK || data == null) {
            render("已取消选择文件。");
            return true;
        }
        progress();
        background(() -> local.attach(data), list -> loaded(list, "", true),
                "请选择完整的 .pvlist 和 .pvlink 文件。如果云盘不支持长期读取，请先下载到手机后再选择。");
        return true;
    }

    private void readOnline(MicrosoftLogin.Session session, boolean signingIn) {
        if (disposed) return;
        if (session == null) { render("微软登录未完成，请检查网络和授权，或核对高级登录设置。"); return; }
        String beforeAccess = login.sessionVersion();
        Runnable changed = () -> render("登录状态已更改，请刷新设备列表。");
        try {
            login.access(session, token -> {
                if (disposed) return;
                if (token == null) { render("登录已失效，请重新登录。"); return; }
                background(() -> {
                    // Refresh-token rotation belongs to the current account. A replacement
                    // account must also prove it can read the selected directory first.
                    if (!beforeAccess.equals(login.sessionVersion())) return changed;
                    if (!signingIn) login.save(session, beforeAccess, false);
                    String beforeRead = login.sessionVersion();
                    List<DeviceList.Device> list;
                    DevicePresence snapshot = new DevicePresence();
                    try {
                        list = DeviceList.merge(GraphDirectory.read(token, session.appFolder,
                                GraphDirectory.client(), snapshot));
                    } catch (IOException safe) {
                        String reason = safe.getMessage();
                        return (Runnable) () -> render(reason == null ? "无法读取设备目录。" : reason);
                    }
                    if (!beforeRead.equals(login.sessionVersion())) return changed;
                    if (signingIn) login.save(session, beforeRead, true);
                    String version = signingIn ? login.sessionVersion() : beforeRead;
                    return (Runnable) () -> {
                        if (!version.equals(login.sessionVersion())) changed.run();
                        else loaded(list, version, signingIn, snapshot);
                    };
                }, Runnable::run, "无法安全保存登录状态，请检查手机的安全存储。");
            });
        } catch (RuntimeException error) { render("无法读取登录状态，请重新登录。"); }
    }

    void close() {
        disposed = true;
        preconnect.stop();
        if (connection != null) connection.dismiss();
        leavePage();
        nextRedirect = null;
        main.removeCallbacks(timeout);
        main.removeCallbacks(checkStatus);
        cancelPresence();
        observer.shutdownNow();
        worker.shutdownNow();
        login.dispose();
    }
}
