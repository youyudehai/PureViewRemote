package io.pureview.remote;

import static io.pureview.remote.MainActivity.*;
import static android.os.SystemClock.elapsedRealtime;
import static io.pureview.remote.MobileQuality.Mode;

import android.app.AlertDialog;
import android.graphics.SurfaceTexture;
import android.view.DragEvent;
import android.view.Gravity;
import android.view.Surface;
import android.view.TextureView;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.Locale;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionStage;

/** One foreground session. Only the video and network workers see encoded frames. */
final class ControlScreen implements TextureView.SurfaceTextureListener, RemoteSession.Listener,
        VideoPlayer.Listener, TouchController.Listener {
    private final MainActivity ui;
    private final SessionPreferences defaults;
    private boolean presetConsidered;
    // pc is absent only during a first-time manual certificate preview.
    private Pairing pc;
    private final DeviceCode firstContact;
    private final AccountTrust trust;
    private final long startedAt;
    private long firstFrameMs = -1;
    private final TouchController input;
    private final FrameLayout stage;
    private final TextureView screen;
    private final TextView title, status, direct, pad, shortcuts, editLayout, zoom, hdr, pin;
    private final TextView[] fitButtons = new TextView[4];
    private final RemoteDeck deck;
    private boolean authenticated, restoreAfterPicker;
    private FilePanel files;
    private boolean displayLoaded, landscape;
    private final MobileVideoState video = new MobileVideoState();
    private final MobileBitrate adaptive = new MobileBitrate();
    private Mode selected = Mode.ORIGINAL;
    private int qualityTicket, firstWidth, firstHeight;
    private long receivedAtTick, lostAtTick;
    private boolean statsUdp;
    private String metrics = "等待画面统计";
    private boolean zoomMode;
    private Surface surface;
    private volatile VideoPlayer player;
    private volatile JSONObject metadata;
    private volatile JSONObject initialVideo;
    private final Object decoderLock = new Object();
    private volatile RemoteSession socket;
    private MeshLink link;
    private int videoWidth, videoHeight;
    private boolean trackpad, quick, pinnedKeys, playing;
    private Runnable begin;
    private final Runnable openingDeadline = this::openingLate;
    private final Runnable videoDeadline = this::videoLate;
    private final Runnable statsTick = this::showStats;
    private long statsStartMs, previousTexture = Long.MIN_VALUE;
    private int updates, longestGap;
    private long lastUpdate;

    ControlScreen(MainActivity ui, Pairing pc, DeviceCode firstContact, AccountTrust trust, long startedAt) {
        if ((pc == null) == (firstContact == null)) throw new IllegalArgumentException();
        this.ui = ui;
        defaults = SessionPreferences.read(ui);
        this.pc = pc;
        this.firstContact = firstContact;
        this.trust = trust;
        this.startedAt = startedAt;
        input = new TouchController(this);
        trackpad = defaults.trackpad;
        pinnedKeys = SessionPreferences.pinnedKeys(ui);
        input.setTrackpad(trackpad);
        stage = new FrameLayout(ui) {
            @Override protected void onMeasure(int width, int height) {
                // Use the incoming landscape size now. Waiting until onLayout
                // can leave the old TextureView bounds for the first touch.
                input.prepareMeasurement(MeasureSpec.getSize(width), MeasureSpec.getSize(height));
                super.onMeasure(width, height);
            }
        };
        screen = new TextureView(ui);
        String id = pc == null ? firstContact.id : pc.deviceId;
        deck = new RemoteDeck(ui, () -> {
            if (authenticated) releaseInput();
        }, () -> ui.disconnect(this, "已断开连接。"), this::openFiles);
        deck.installPad(new QuickPad.Actions() {
            public void hide() { hidePad(); pinKeys(false); }
            public void keyboard() { typeText(); }
            public void toggleMouse() { togglePad(); }
            public void desktop() { input.showDesktop(); }
            public void overview() { input.taskView(); }
            public void button(int id, boolean down) { input.padButton(id, down); }
            public void movePointer(boolean begin, float x, float y) { input.padMotion(begin, x, y); }
            public void wheel(int delta) { input.padWheel(delta); }
        });
        title = deck.summary;
        title.setText(HomeDevice.displayId(id) + (pc == null || pc.mesh ? "   ·   跨网" : "   ·   局域网"));
        status = ui.label("", 16, FADED, false);
        status.setPadding(ui.dp(24), ui.dp(8), ui.dp(24), ui.dp(8));
        status.setGravity(Gravity.CENTER);
        status.setBackground(ui.shape(0xf2101d38, 16));
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);

        deck.section("画面", R.drawable.home_devices);
        deck.label("显示比例");
        LinearLayout display = deck.choices();
        fitButton(display, "智能", TouchController.AUTO);
        fitButton(display, "铺满屏幕", TouchController.FILL);
        fitButton(display, "完整画面", TouchController.FIT);
        fitButton(display, "拉伸", TouchController.STRETCH);
        highlightFit();

        deck.label("视频与视野");
        LinearLayout video = deck.row();
        deck.tool(video, "画质", R.drawable.remote_quality, this::quality);
        hdr = deck.tool(video, "HDR", R.drawable.remote_hdr, this::hdrSettings);
        zoom = deck.tool(video, "平移", R.drawable.remote_pan, () -> zoom(!zoomMode));
        deck.tool(video, "复位", R.drawable.remote_reset, () -> {
            resetZoom();
            onViewport(null);
        });
        LinearLayout connection = deck.row();
        deck.tool(connection, "画面详情", R.drawable.remote_signal, this::details);
        deck.tool(connection, "重新同步", R.drawable.home_refresh, () -> changeQuality(Mode.RESYNC, false));
        TextView awake = deck.tool(connection, "屏幕常亮", R.drawable.remote_sun, null);
        deck.selected(awake, defaults.awake);
        awake.setOnClickListener(v -> {
            boolean keep = !stage.getKeepScreenOn();
            stage.setKeepScreenOn(keep);
            SessionPreferences.rememberAwake(ui, keep);
            deck.selected(awake, keep);
        });

        deck.section("操作", R.drawable.remote_pointer);
        deck.label("操作方式");
        LinearLayout pointers = deck.choices();
        direct = deck.button(pointers, "直接触控", () -> pointer(false));
        pad = deck.button(pointers, "触控板", () -> pointer(true));
        shortcuts = deck.button(pointers, "快捷操作", this::togglePad);
        shortcuts.setEnabled(false);
        highlightPointer();

        RemoteSettings.sensitivity(ui, deck.row(), WHITE, RemoteDeck.SKY, 0xff354e75, input::setSensitivity);

        deck.label("悬浮工具");
        LinearLayout more = deck.row();
        pin = deck.tool(more, "固定快捷栏", R.drawable.remote_pin, null);
        deck.selected(pin, pinnedKeys);
        pin.setOnClickListener(v -> pinKeys(!pinnedKeys));
        editLayout = deck.tool(more, "编辑布局", R.drawable.remote_layout, this::editPad);
        editLayout.setEnabled(false);
        deck.tool(more, "指针大小", R.drawable.remote_pointer, this::cursorSize);
        deck.tool(more, "操作说明", R.drawable.home_info, this::help);
        LinearLayout mouse = deck.row();
        deck.tool(mouse, "呼出键盘", R.drawable.remote_keys, this::typeText);
        deck.tool(mouse, "鼠标右键", R.drawable.remote_mouse, input::rightClick);

        deck.section("按键", R.drawable.remote_keys);
        deck.label("系统操作");
        LinearLayout windows = deck.row();
        deck.tool(windows, "键盘输入", R.drawable.remote_keys, this::typeText);
        deck.tool(windows, "显示桌面", R.drawable.home_devices, input::showDesktop);
        deck.tool(windows, "任务视图", R.drawable.remote_windows, input::taskView);
        deck.label("电脑端编辑");
        LinearLayout edit = deck.row();
        for (InputPackets.EditKey key : InputPackets.EditKey.values())
            deck.button(edit, key.label, () -> sendJson(key.packet()));
        LinearLayout keys = deck.row();
        deck.button(keys, "Esc", () -> input.key("Escape"));
        deck.button(keys, "Tab", () -> input.key("Tab"));
        deck.button(keys, "退格", () -> input.key("Backspace"));
        deck.button(keys, "回车", () -> input.key("Enter"));
    }

    void open(FrameLayout root, String method, String secret, MeshLink.Opening opening) {
        TextView dropCue = ui.label("松开发送到电脑", 16, WHITE, true);
        dropCue.setPadding(ui.dp(20), ui.dp(12), ui.dp(20), ui.dp(12));
        dropCue.setBackground(ui.shape(RemoteDeck.COBALT, 16));
        dropCue.setVisibility(View.GONE);
        stage.setOnDragListener((v, event) -> {
            int action = event.getAction();
            if (action == DragEvent.ACTION_DRAG_ENDED || action == DragEvent.ACTION_DRAG_EXITED
                    || action == DragEvent.ACTION_DROP) dropCue.setVisibility(View.GONE);
            if (!authenticated || socket == null || !socket.filesEnabled()) return false;
            if (action == DragEvent.ACTION_DROP && files == null) files = new FilePanel(ui, this, socket);
            boolean accepted = files == null ? event.getClipDescription() != null : files.drag(event);
            if (accepted && action == DragEvent.ACTION_DRAG_ENTERED) dropCue.setVisibility(View.VISIBLE);
            return accepted;
        });
        stage.setKeepScreenOn(defaults.awake);
        stage.setMotionEventSplittingEnabled(false);
        stage.setBackgroundColor(0xff03050a);
        if (opening == null) {
            begin = () -> connect(method, secret);
        } else {
            // Take ownership before attaching the Surface. A cancelled launch
            // must also stop a process that finished before the first layout.
            link = opening.link();
            begin = () -> opening.whenReady(port -> stage.post(() -> {
                if (!ui.active(this)) return;
                stage.removeCallbacks(openingDeadline);
                if (link.forwarding(pc, port)) authenticate(method, secret, port);
                else ui.connectionFailed(this, "跨网连接失败。请检查电脑端的被控服务和组网节点。");
            }));
        }
        screen.setSurfaceTextureListener(this);
        stage.addOnLayoutChangeListener((v,l,t,r,b,ol,ot,or,ob) -> fitVideo());
        stage.addView(screen, new FrameLayout.LayoutParams(FILL, FILL, Gravity.CENTER));
        input.attach(stage, screen);
        input.setCursorSize(SessionPreferences.cursorSize(ui));
        stage.addView(status, new FrameLayout.LayoutParams(WRAP, WRAP, Gravity.CENTER));
        stage.addView(deck, FILL, FILL);
        stage.addView(dropCue, new FrameLayout.LayoutParams(WRAP, WRAP, Gravity.CENTER));
        root.addView(new LandscapeFrame(stage, deck), FILL, FILL);
        if (opening != null) stage.postDelayed(openingDeadline, 12_000);
        message(pc == null ? "正在查找设备 " + firstContact.id + "…"
                : resuming() ? "信任设备快连中…" : pc.mesh ? "正在建立跨网连接…" : "正在连接局域网电脑…");
    }

    boolean dismissPanel() {
        if (deck.editing()) { deck.cancelEdit(); return true; }
        if (deck.dismiss()) return true;
        if (!quick) return false;
        hidePad();
        return true;
    }

    private void openFiles() {
        if (!authenticated || socket == null || !socket.filesEnabled()) {
            Toast.makeText(ui, "请升级电脑端，并开启安全连接和文件收发。", Toast.LENGTH_SHORT).show();
            return;
        }
        if (files == null) files = new FilePanel(ui, this, socket);
        files.show();
    }

    // The system document picker temporarily covers our Activity. Release the
    // decoder while it is hidden; a new Surface must not establish a new login.
    boolean pauseForFiles() {
        if (files == null || !files.picking()) return false;
        restoreAfterPicker = true;
        stage.removeCallbacks(statsTick);
        stage.removeCallbacks(videoDeadline);
        synchronized (decoderLock) {
            if (player != null) player.close();
            player = null;
        }
        if (surface != null) surface.release();
        surface = null;
        return true;
    }

    boolean fileResult(int request, int result, android.content.Intent data) {
        if (files == null || !files.result(request, result, data)) return false;
        if (restoreAfterPicker && ui.active(this) && screen.isAvailable())
            restoreVideo(screen.getSurfaceTexture());
        return true;
    }

    private void restoreVideo(SurfaceTexture texture) {
        if (texture == null || socket == null) return;
        restoreAfterPicker = false;
        surface = new Surface(texture);
        synchronized (decoderLock) {
            player = new VideoPlayer(surface, this);
            if (metadata != null) player.configure(metadata);
        }
        waitForVideo("正在恢复画面…");
        socket.requestKeyFrame();
    }

    private void cursorSize() {
        ui.present(new AlertDialog.Builder(ui).setTitle("指针大小")
                .setSingleChoiceItems(new String[]{"小", "中", "大"}, SessionPreferences.cursorSize(ui),
                        (dialog, index) -> {
                            dialog.dismiss();
                            if (!ui.active(this)) return;
                            SessionPreferences.rememberCursorSize(ui, index);
                            input.setCursorSize(index);
                            if (input.cursorEmbedded())
                                Toast.makeText(ui, "电脑已将鼠标合入视频，本次无法调整。", Toast.LENGTH_SHORT).show();
                        }).setNegativeButton("取消", null).create());
    }

    private void editPad() {
        if (!authenticated || !editLayout.isEnabled() || deck.editing()) return;
        boolean wasQuick = quick;
        releaseInput();
        if (zoomMode) zoom(false);
        showPad(true);
        deck.editLayout(() -> {
            rememberInput();
            Toast.makeText(ui, "布局已保存", Toast.LENGTH_SHORT).show();
        }, () -> showPad(wasQuick));
    }

    private void rememberInput() { SessionPreferences.rememberInput(ui, trackpad, quick); }

    private void togglePad() {
        if (!authenticated || !shortcuts.isEnabled()) return;
        if (zoomMode) zoom(false);
        showPad(!quick);
        rememberInput();
    }

    // Temporary decoder restarts must never persist an accidental mode change.
    private void showPad(boolean on) {
        if (on == quick) return;
        if (!on) releaseInput();
        quick = on;
        input.setTrackpad(quick || trackpad);
        redrawKeys();
        highlightPointer();
    }

    private void pinKeys(boolean pinned) {
        pinnedKeys = pinned;
        SessionPreferences.rememberPinnedKeys(ui, pinned);
        deck.selected(pin, pinned);
        redrawKeys();
    }

    private void redrawKeys() {
        boolean interactive = playing && !zoomMode;
        deck.showPad(interactive && quick, interactive && pinnedKeys);
    }

    private void hidePad() {
        if (quick) {
            showPad(false);
            rememberInput();
        }
    }

    private void enableInput(boolean playing) {
        this.playing = playing;
        if (!playing) {
            deck.cancelEdit();
            showPad(false);
        }
        shortcuts.setEnabled(playing);
        editLayout.setEnabled(playing);
        shortcuts.setAlpha(playing ? 1f : .5f);
        editLayout.setAlpha(playing ? 1f : .5f);
        input.setPlaying(playing);
        if (playing && !zoomMode && SessionPreferences.shortcuts(ui)) showPad(true);
        redrawKeys();
    }

    private void fitButton(LinearLayout row, String text, int mode) {
        fitButtons[mode] = deck.button(row, text, () -> {
            resetZoom();
            input.setFitMode(mode);
            SessionPreferences.rememberDisplay(ui, landscape, mode);
            onViewport(null);
            highlightFit();
            if (mode == TouchController.FILL) {
                Toast.makeText(ui, "双指捏合可缩小，点「平移」可查看边缘。", Toast.LENGTH_SHORT).show();
            }
        });
    }

    private void highlightFit() {
        for (int i = 0; i < fitButtons.length; i++) deck.selected(fitButtons[i], i == input.fitMode());
    }

    private void message(String text) {
        status.setText(text);
        status.setVisibility(View.VISIBLE);
    }

    private void active(Runnable task) {
        ui.runOnUiThread(() -> { if (ui.active(this)) task.run(); });
    }

    @Override public void onSurfaceTextureAvailable(SurfaceTexture texture, int w, int h) {
        if (!ui.active(this)) return;
        if (restoreAfterPicker && !files.picking()) { restoreVideo(texture); return; }
        if (begin == null) return;
        surface = new Surface(texture);
        player = new VideoPlayer(surface, this);
        if (resuming()) player.prepareDecoders();
        Runnable first = begin;
        begin = null;
        first.run();
    }

    private void connect(String method, String secret) {
        if (pc != null && !pc.mesh) {
            authenticate(method, secret, 0);
            return;
        }
        MeshLink mesh = firstContact == null ? new MeshLink(ui.getApplicationContext(), pc)
                : new MeshLink(ui.getApplicationContext(), firstContact);
        link = mesh;
        new Thread(() -> {
            try {
                if (firstContact != null) {
                    MeshLink.Preview result = mesh.preview(method, secret);
                    Pairing candidate = Pairing.mesh(firstContact.id, firstContact.port, result.candidatePin);
                    active(() -> confirmIdentity(candidate, result.localPort, method, secret));
                    return;
                }
                int port = mesh.openForwarder(method, secret);
                active(() -> authenticate(method, secret, port));
            } catch (javax.net.ssl.SSLPeerUnverifiedException mismatch) {
                active(() -> ui.disconnect(this, "电脑证书不匹配或无效，连接已停止。请核实设备和手机时间。电脑如更换了证书，请先向机主核实后重新配对。"));
            } catch (Exception failure) {
                active(() -> ui.connectionFailed(this,
                        "account".equals(method) ? "跨网连接失败。请检查电脑端的被控服务和组网节点。"
                                : "跨网连接失败。请核对设备码、授权码或连接密码、端口，并确认电脑已开启被控服务和默认组网节点。"));
            }
        }, "PureView-Link").start();
    }

    private void confirmIdentity(Pairing candidate, int port, String method, String secret) {
        if (pc != null || firstContact == null || !ui.active(this)) return;
        String code = CertificatePreview.safetyCode(candidate.pin);
        message("请核对电脑上的安全码");
        LinearLayout box = ui.stack(true);
        box.setPadding(ui.dp(22), 0, ui.dp(22), ui.dp(10));
        ui.add(box, ui.label("设备码  " + candidate.deviceId + "   ·   端口 " + candidate.port, 15, WHITE, true), 12);
        ui.add(box, ui.label("在电脑上打开「扫码 → 手机流量 · 内置组网」，逐组核对下方安全码。若无法核实，请取消连接。", 15, FADED, false), 10);
        TextView number = ui.label(code, 19, MINT, true);
        number.setTypeface(android.graphics.Typeface.MONOSPACE);
        number.setGravity(Gravity.CENTER);
        number.setBackground(ui.shape(BG, 12));
        number.setPadding(ui.dp(4), ui.dp(14), ui.dp(4), ui.dp(14));
        ui.add(box, number, 14);
        ui.add(box, ui.label("验证成功后才保存电脑身份，下次自动核对。此安全码无需输入。", 13, FADED, false), 10);
        Runnable cancel = () -> ui.disconnect(this, "已取消首次配对。");
        ui.add(box, ui.button("安全码一致，继续连接", PRIMARY, WHITE, () -> {
            if (!ui.active(this) || pc != null) return;
            ui.dismissDialog();
            pc = candidate;
            authenticate(method, secret, port);
        }), 16);
        ui.add(box, ui.button("取消", SURFACE, WHITE, cancel), 6);
        android.widget.ScrollView scroll = new android.widget.ScrollView(ui);
        scroll.addView(box);
        ui.present(new AlertDialog.Builder(ui).setTitle("首次连接 · 核对电脑身份")
                .setView(scroll).setOnCancelListener(d -> cancel.run()).create());
    }

    private void authenticate(String method, String secret, int port) {
        message("正在核验证书和设备…");
        try {
            socket = pc.mesh ? new RemoteSession(pc, this, port, firstContact == null ? link : null) : new RemoteSession(pc, this);
            socket.connect(method, secret, trust);
        } catch (IllegalArgumentException invalid) {
            ui.disconnect(this, "请重新配对并核对连接方式。");
        }
    }

    @Override public void onStatus(String text) {
        // A seamless handover has no second first-frame event to dismiss
        // the blocking startup banner. Keep live transport status in Details.
        active(() -> { if (!playing) message(text); });
    }

    @Override public void onInitialVideo(JSONObject config) {
        initialVideo = config;
        active(() -> {
            video.update(config, null);
            adaptive.reset(elapsedRealtime(), config.optInt("bitrate_mbps"));
            input.setEmbedded(video.config.optBoolean("draw_mouse"));
        });
    }

    @Override public void onVideoState(JSONObject config, JSONObject runtime) {
        active(() -> {
            video.update(config, runtime);
            startAdaptiveRate();
            input.setEmbedded(video.config.optBoolean("draw_mouse"));
            JSONObject monitor = video.runtime.optJSONObject("monitor");
            if (monitor != null) input.setDesktopSize(monitor.optInt("width"), monitor.optInt("height"));
            refreshHdr();
            if (video.hint() && !restoreHdr()) {
                Toast.makeText(ui, "已检测到 HDR，可在侧边菜单转为 SDR。", Toast.LENGTH_LONG).show();
            }
        });
    }

    private void openingLate() {
        // Don't leave a foreground forwarder running if Android never
        // supplies a Surface or process creation stalls.
        if (ui.active(this) && socket == null) ui.connectionFailed(this, "画面窗口或组网启动超时，请重试。");
    }

    private void videoLate() {
        if (ui.active(this)) message("还没有收到可显示的画面。请在「画质」中尝试兼容模式，或检查电脑端的屏幕采集。");
    }

    private void waitForVideo(String text) {
        if (statsStartMs > 0) releaseInput();
        message(text);
        stage.removeCallbacks(statsTick);
        if (videoWidth > 0) title.setText(sourceTitle());
        stage.removeCallbacks(videoDeadline);
        stage.postDelayed(videoDeadline, 12_000);
        enableInput(false);
        screen.setOnTouchListener(null);
    }

    private boolean resuming() { return trust != null && trust.resuming(); }

    @Override public void onTrustResult(AccountTrust result) {
        if (result == trust) active(() -> ui.trustResult(result));
    }

    @Override public void onAuthenticated() {
        active(() -> {
            ui.remember(pc);
            authenticated = true;
            deck.authenticated();
            waitForVideo("已连接，正在等待第一帧…");
        });
    }

    @Override public void onStream(JSONObject stream) {
        synchronized (decoderLock) {
            metadata = stream;
            VideoPlayer current = player;
            if (current == null) return;
            current.configure(stream);
        }
        active(() -> {
            applyPreset();
            // Loss before the first decoded frame matters too.
            startStats(true);
        });
    }

    // Decide once per connection. Stream reconfiguration, rotation, reconnect
    // of the video transport and decoder retries must not undo manual changes.
    private void applyPreset() {
        if (presetConsidered || socket == null || metadata == null) return;
        presetConsidered = true;
        Mode preferred = defaults.qualityFor(ui, pc.deviceId);
        if (!preferred.needsPreset()) {
            adaptive.reset(elapsedRealtime(), video.config.optInt("bitrate_mbps"), pc.mesh);
            startAdaptiveRate();
            if (restoreHdr()) {
                try { socket.sendJson(startupPatch(MobileQuality.settings())); }
                catch (JSONException impossible) { throw new IllegalStateException(impossible); }
            }
            return;
        }
        if (video.runtime.optInt("viewer_count", -1) != 1) {
            Toast.makeText(ui, "未确认独享画面，保留当前画质。", Toast.LENGTH_SHORT).show();
            return;
        }
        changeQuality(preferred, true);
    }

    private boolean restoreHdr() {
        return pc != null && video.canRestoreHdr()
                && SessionPreferences.convertHdr(ui, pc.deviceId, video.displayKey());
    }

    private JSONObject startupPatch(JSONObject patch) throws JSONException {
        patch.put("mobile_preset", true);
        if (restoreHdr()) video.mobileColor(patch).put("restore_hdr_monitor", video.monitor());
        return patch;
    }

    @Override public void onCursor(float x, float y, boolean embedded) {
        active(() -> input.onCursor(x, y, embedded));
    }

    @Override public void onVideo(byte[] packet) {
        VideoPlayer current = player;
        if (current != null) current.sample(packet);
    }

    @Override public void onClosed(String reason) {
        active(() -> ui.connectionFailed(this, reason));
    }

    @Override public void onVideoSize(int w, int h) {
        active(() -> {
            if (firstWidth == 0) {
                firstWidth = w;
                firstHeight = h;
            }
            if (w != videoWidth || h != videoHeight) resetZoom();
            videoWidth = w;
            videoHeight = h;
            title.setText(sourceTitle());
            fitVideo();
        });
    }

    private String sourceTitle() {
        return (socket != null && socket.isUdpVideo() ? "UDP" : "WSS")
                + " · " + videoWidth + "×" + videoHeight;
    }

    private boolean smartAllowed() {
        return socket != null && MobileBitrate.eligible(socket.isUdpVideo() || socket.isNativeWss(),
                video.runtime.optBoolean("hot_bitrate"), video.runtime.optInt("viewer_count"));
    }

    private void startAdaptiveRate() {
        if (selected.adaptive()) {
            sendAutomaticRate(adaptive.initialRate(elapsedRealtime(),
                    video.config.optInt("bitrate_mbps"), smartAllowed()));
        }
    }

    private void sendAutomaticRate(int rate) {
        if (rate <= 0 || socket == null) return;
        try { socket.sendJson(MobileQuality.automaticRate(rate)); }
        catch (JSONException impossible) { throw new IllegalStateException(impossible); }
    }

    private String bitrateState() {
        String name = selected.label;
        if (!selected.adaptive()) return name;
        if (!smartAllowed()) return name + " · 调码暂停（需独享并支持实时调码）";
        return name + " · 动态调码中";
    }

    private void details() {
        if (socket == null || player == null || !authenticated) return;
        String codec = video.config.optString("codec", "—").toUpperCase(Locale.ROOT);
        String info = sourceTitle() + " · " + (pc.mesh ? "跨网" : "局域网") + " · " + codec
                + socket.recoveryStatus()
                + "\n" + metrics + "\n" + player.decoderLabel()
                + (firstFrameMs < 0 ? "" : "\n" + (trust != null && trust.resuming() ? "信任快连 · " : "")
                        + "连接到首帧 " + firstFrameMs + " ms")
                + "\n\n" + video.hdr(elapsedRealtime())
                + " · " + (video.runtime.optBoolean("native_nvenc") ? "原生 NVENC" : "普通编码")
                + "\n" + bitrateState() + " · " + video.config.optInt("bitrate_mbps") + " Mbps"
                + "\n\nFPS 按手机实际画面更新统计。解码耗时从手机收齐一帧起算，不含网络。"
                + (socket.isUdpVideo() ? "\n丢帧率根据手机收到的画面序号估算。"
                        : "\nWSS 丢帧率按电脑因拥堵丢弃的帧数估算。");
        ui.present(new AlertDialog.Builder(ui).setTitle("画面详情").setMessage(info)
                .setPositiveButton("关闭", null).create());
    }

    private void startStats(boolean newStream) {
        if (socket == null || player == null || restoreAfterPicker) return;
        stage.removeCallbacks(statsTick);
        boolean udp = socket.isUdpVideo();
        if (newStream || statsUdp != udp) {
            metrics = "等待画面统计";
            if (videoWidth > 0) title.setText(sourceTitle());
            adaptive.newTransport();
        }
        updates = longestGap = 0;
        lastUpdate = statsStartMs = elapsedRealtime();
        statsUdp = udp;
        receivedAtTick = socket.receivedFrames();
        lostAtTick = socket.lostFrames();
        stage.postDelayed(statsTick, 1_000);
    }

    // Count texture updates actually consumed by the UI, not network ACKs or codec submissions.
    private void showStats() {
        VideoPlayer current = player;
        if (!ui.active(this) || current == null || socket == null) return;
        long now = elapsedRealtime();
        long elapsed = Math.max(1, now - statsStartMs);
        long fps = Math.round(updates * 1000.0 / elapsed);
        long received = socket.receivedFrames(), lost = socket.lostFrames();
        // A live WSS/UDP switch need not reconfigure the decoder. Never
        // subtract the two transports' independent cumulative counters.
        if (statsUdp != socket.isUdpVideo()) {
            startStats(true);
            return;
        }
        long count = Math.max(0, received - receivedAtTick), gaps = Math.max(0, lost - lostAtTick);
        receivedAtTick = received;
        lostAtTick = lost;
        long rtt = socket.rttMs();
        String latency = rtt > 0 ? rtt + " ms" : "—";
        String loss = count + gaps > 0
                ? String.format(Locale.ROOT, "%.1f%%", gaps * 100.0 / (count + gaps)) : "—";
        int delay = updates == 0 ? -1 : current.receiveToDecodeMs();
        int displayGap = Math.max(longestGap, (int)Math.min(5000, now - lastUpdate));
        longestGap = 0;
        socket.playback(statsUdp, elapsed, count, gaps, updates, displayGap, delay, video.config.optInt("fps", 60));
        socket.fileMedia.sample(System.nanoTime() / 1_000_000L, rtt, count, gaps, updates, delay);
        String decoding = delay < 0 ? "—" : delay + " ms";
        metrics = fps + " FPS · RTT " + latency + "\n丢帧 " + loss + " · 收帧到解码 " + decoding;
        if (defaults.stats) {
            title.setText(sourceTitle() + " · " + fps + " FPS · RTT " + latency
                    + "\n丢帧 " + loss + " · 解码 " + decoding + " · " + video.hdr(now));
        }
        if (selected.adaptive()) {
            int rate = adaptive.sample(now, elapsed, count, gaps, updates, socket.adaptiveRttMs(), delay,
                    video.config.optInt("bitrate_mbps"), smartAllowed(), socket.repairedFrames());
            sendAutomaticRate(rate);
        }
        statsStartMs = now;
        updates = 0;
        stage.postDelayed(statsTick, 1_000);
    }

    @Override public void onMissingKeyFrame() {
        RemoteSession current = socket;
        if (current != null) current.requestKeyFrame();
    }

    private void fitVideo() {
        if (stage.getWidth() <= 0 || stage.getHeight() <= 0) return;
        boolean wide = stage.getWidth() > stage.getHeight();
        if (!displayLoaded || landscape != wide) {
            displayLoaded = true;
            landscape = wide;
            int mode = SessionPreferences.displayMode(ui, landscape);
            if (input.fitMode() != mode) {
                resetZoom();
                input.setFitMode(mode);
                highlightFit();
            }
        }
        if (videoWidth > 0 && videoHeight > 0) input.fitVideo(videoWidth, videoHeight);
    }

    @Override public void onFirstFrame() {
        active(() -> {
            String display = video.confirmedDisplay();
            if (display != null && pc != null) SessionPreferences.rememberHdr(ui, pc.deviceId, display, true);
            stage.removeCallbacks(videoDeadline);
            startStats(false);
            status.setVisibility(View.GONE);
            enableInput(true);
            if (pc != null) input.restoreViewport(SessionPreferences.viewport(ui, pc.deviceId, landscape));
            screen.setOnTouchListener(input);
        });
    }

    @Override public void onVideoError(String text) {
        active(() -> {
            try {
                JSONObject patch = video.recoverHdr(metadata);
                if (patch != null && socket != null && socket.sendJson(patch)) {
                    ++qualityTicket;
                    waitForVideo(patch.has("width") ? "正在保留 SDR 校色，临时降低解码负载…"
                            : "正在保留 SDR 校色，用 H.264 恢复画面…");
                    return;
                }
            } catch (JSONException impossible) { throw new IllegalStateException(impossible); }
            stage.removeCallbacks(videoDeadline);
            stage.removeCallbacks(statsTick);
            if (videoWidth > 0) title.setText(sourceTitle());
            releaseInput();
            enableInput(false);
            screen.setOnTouchListener(null);
            message(text + "\n请点侧边按钮，在「画质」中切换至兼容模式。");
        });
    }

    private void zoom(boolean enabled) {
        if (enabled) hidePad();
        zoomMode = enabled;
        input.setZoomMode(enabled);
        redrawKeys();
        zoom.setText(enabled ? "结束平移" : "平移");
        deck.selected(zoom, enabled);
        if (enabled) Toast.makeText(ui, "单指平移，双指缩放。点「结束平移」继续操作电脑。", Toast.LENGTH_SHORT).show();
    }

    private void resetZoom() {
        zoomMode = false;
        input.resetZoom();
        redrawKeys();
        zoom.setText("平移");
        deck.selected(zoom, false);
    }

    @Override public void onViewport(String saved) {
        if (authenticated && pc != null)
            SessionPreferences.rememberViewport(ui, pc.deviceId, landscape, saved);
    }

    private void highlightPointer() {
        deck.selected(direct, !quick && !trackpad);
        deck.selected(pad, !quick && trackpad);
        deck.selected(shortcuts, quick);
    }

    private void pointer(boolean usePad) {
        showPad(false);
        if (zoomMode) zoom(false);
        trackpad = usePad;
        rememberInput();
        input.setTrackpad(trackpad);
        highlightPointer();
        Toast.makeText(ui, trackpad ? "单指移动鼠标，轻点点击" : "轻点点击，滑动拖拽", Toast.LENGTH_SHORT).show();
    }

    private void help() {
        ui.present(new AlertDialog.Builder(ui).setTitle("触控操作")
                .setMessage("双指张开或捏合即可连续缩放，双指同向上下滑动可滚动页面。轻点点击，长按右键。直接触控时单指滑动可拖拽，触控板模式下只移动鼠标。"
                        + "\n\n智能模式优先铺满，裁切过多时显示完整画面。铺满屏幕会等比裁边，拉伸可能改变比例。"
                        + "\n\n点「平移」后单指拖动画面查看边缘，再点「结束平移」操作电脑。点「复位」恢复当前显示模式的初始比例。"
                        + "\n\n点「操作 → 固定快捷栏」保留键盘、鼠标、桌面和任务视图。先点电脑输入框，再点键盘输入文字。点「发送」后文字才会传到电脑。"
                        + "\n\n「鼠标灵敏度」只调整触控板和快捷操作的指针移速。点「复位」恢复原速，电脑鼠标设置保持不变。"
                        + "\n\n点快捷栏「鼠标」可显示底部左右键和右侧滚轮。上下滑动滚轮或轻点两端可滚屏。按住左键，用另一指滑动可拖动窗口。点「编辑布局」可移动按键、调整大小和透明度。"
                        + "\n\n拖动设置按钮可换边。返回依次关闭面板和虚拟鼠标，再返回或切到后台会断开连接。")
                .setPositiveButton("知道了", null).create());
    }

    private void typeText() {
        if (!authenticated) return;
        releaseInput();
        RemoteKeyboard.show(ui, input);
    }

    private void refreshHdr() {
        boolean converting = video.converting();
        deck.selected(hdr, converting);
        String label = converting ? "HDR→SDR" : video.runtime.optBoolean("hdr_detected") ? "HDR 转换" : "HDR";
        if (!label.contentEquals(hdr.getText())) hdr.setText(label);
    }

    private void hdrSettings() {
        String action = video.toggleOff() ? "关闭转换" : "转为 SDR";
        ui.present(new AlertDialog.Builder(ui).setTitle("HDR 色彩")
                .setMessage(video.hdr(elapsedRealtime()) + "\n\n校色画面显示后，手机会记住这块屏幕的选择。下次单独连接且屏幕仍开启 HDR 时恢复。切换可能短暂停帧。")
                .setPositiveButton(action, (d, which) -> {
                    if (socket == null) return;
                    try {
                        JSONObject patch = video.toggleHdr(elapsedRealtime());
                        if (patch != null && socket.sendJson(patch)) {
                            boolean enable = "sdr".equals(patch.optString("hdr_mode"));
                            video.hdrSent(enable);
                            if (!enable && pc != null)
                                SessionPreferences.rememberHdr(ui, pc.deviceId, video.displayKey(), false);
                        }
                    } catch (JSONException impossible) { throw new IllegalStateException(impossible); }
                }).setNegativeButton("取消", null).create());
    }

    private void quality() {
        Mode[] choices = Mode.values();
        String[] presets = new String[choices.length];
        for (int i = 0; i < choices.length; i++) {
            presets[i] = (selected == choices[i] ? "✓ " : "") + choices[i].title;
        }
        AlertDialog picker = new AlertDialog.Builder(ui).setCustomTitle(RemoteSettings.qualityTitle(
                        ui, "画质", "手机记住这台电脑的画质，同机观看者共享当前画面。", WHITE, FADED))
                .setItems(presets, (d, which) -> changeQuality(choices[which], false))
                .setNegativeButton("取消", null).create();
        RemoteSettings.showQuality(ui, picker, RemoteDeck.INK, RemoteDeck.SKY);
    }

    private void changeQuality(Mode mode, boolean preset) {
        presetConsidered = true;
        if (socket == null || player == null) return;
        int ticket = ++qualityTicket;
        if (mode == Mode.RESYNC || mode == Mode.ORIGINAL) {
            apply(mode, null, false);
            return;
        }
        JSONObject display = video.runtime.optJSONObject("monitor");
        if (mode == Mode.OFFICE && (display == null
                || display.optInt("width") < 2 || display.optInt("height") < 2)) {
            Toast.makeText(ui, "未确认电脑屏幕尺寸，请稍后重试。", Toast.LENGTH_SHORT).show();
            return;
        }
        JSONObject meta = metadata;
        int w = firstWidth > 0 ? firstWidth : meta == null ? 0 : meta.optInt("width");
        int h = firstHeight > 0 ? firstHeight : meta == null ? 0 : meta.optInt("height");
        if (display != null && display.optInt("width") > 0 && display.optInt("height") > 0) {
            w = display.optInt("width");
            h = display.optInt("height");
        }
        if (w < 2 || h < 2) {
            Toast.makeText(ui, "正在等待电脑报告画面尺寸，请稍后重试。", Toast.LENGTH_SHORT).show();
            return;
        }
        JSONObject original = initialVideo == null ? video.config : initialVideo;
        player.choose(mode, w, h, original.optString("codec", "hevc"),
                original.optInt("bitrate_mbps", 15), plan -> {
                    if (!ui.active(this) || ticket != qualityTicket || socket == null) return;
                    if (preset && video.runtime.optInt("viewer_count") != 1) return;
                    if (plan == null) {
                        Toast.makeText(ui, "手机未报告该尺寸和帧率的硬解能力，请尝试较低档位或兼容模式。", Toast.LENGTH_LONG).show();
                        return;
                    }
                    apply(mode, plan, preset);
                });
    }

    private void apply(Mode mode, MobileQuality plan, boolean preset) {
        if (socket == null) return;
        try {
            // Manually retry the decoder even if the PC sees no settings change.
            boolean retry = !preset && (mode == Mode.RESYNC || status.isShown());
            if (retry) {
                synchronized (decoderLock) {
                    if (metadata != null && player != null) player.configure(metadata, true);
                }
                waitForVideo("正在同步画面…");
            }
            if (mode != Mode.RESYNC) {
                JSONObject patch = mode == Mode.ORIGINAL
                        ? MobileQuality.restore(initialVideo, false)
                        : plan.patch(false, initialVideo);
                // Pointer rendering is negotiated independently for this viewer.
                patch.remove("draw_mouse");
                if (preset) startupPatch(patch);
                else if (video.converting()) video.mobileColor(patch);
                if (!socket.sendJson(patch)) return;
                selected = mode;
                adaptive.reset(elapsedRealtime(), patch.optInt("bitrate_mbps"),
                        preset && mode.adaptive() && pc.mesh);
                if (!preset && authenticated) SessionPreferences.rememberQuality(ui, pc.deviceId, mode);
            }
            // A normal request makes the PC hold deltas until the next keyframe.
            // An encoder change already supplies an IDR; only request one on manual retry.
            if (retry) socket.requestKeyFrame();
        } catch (JSONException impossible) { throw new IllegalStateException(impossible); }
    }

    @Override public void send(byte[] data) { if (socket != null) socket.send(data); }
    @Override public void sendJson(JSONObject msg) { if (socket != null) socket.sendJson(msg); }
    void releaseInput() { deck.releaseButtons(); input.release(); }

    @Override public void onSurfaceTextureSizeChanged(SurfaceTexture t, int w, int h) {}
    @Override public void onSurfaceTextureUpdated(SurfaceTexture texture) {
        if (authenticated && firstFrameMs < 0) firstFrameMs = elapsedRealtime() - startedAt;
        long stamp = texture.getTimestamp();
        if (stamp != previousTexture || stamp == 0) {
            updates++;
            long now = elapsedRealtime();
            if (lastUpdate > 0) longestGap = Math.max(longestGap, (int)Math.min(5000, now - lastUpdate));
            lastUpdate = now;
        }
        previousTexture = stamp;
    }
    @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture texture) {
        if (!restoreAfterPicker && !pauseForFiles()) active(() -> ui.disconnect(this, "画面窗口已关闭。"));
        return true;
    }

    boolean accountSession() { return authenticated && trust != null; }

    boolean canRetryTrust() { return socket != null && socket.canRetryTrust(); }

    CompletionStage<Void> close() {
        stage.removeCallbacks(openingDeadline);
        stage.removeCallbacks(statsTick);
        stage.removeCallbacks(videoDeadline);
        begin = null;
        releaseInput();
        enableInput(false);
        stage.setOnDragListener(null);
        screen.setOnTouchListener(null);
        screen.setSurfaceTextureListener(null);
        if (files != null) files.close();
        CompletionStage<Void> ended = socket == null
                ? CompletableFuture.completedFuture(null) : socket.closeAndDrain();
        if (link != null) ended = ended.thenRun(link::close);
        link = null;
        if (player != null) player.close();
        if (surface != null) surface.release();
        socket = null;
        player = null;
        return ended;
    }
}
