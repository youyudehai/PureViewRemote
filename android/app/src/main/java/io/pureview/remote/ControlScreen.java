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
import android.view.WindowManager;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.Locale;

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
    private final TextView title, status, direct, pad, shortcuts, editLayout, zoom, hdr;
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
    private boolean trackpad, quick;
    private Runnable begin;
    private final Runnable openingDeadline = this::openingLate;
    private final Runnable videoDeadline = this::videoLate;
    private final Runnable statsTick = this::showStats;
    private long statsStartMs, previousTexture = Long.MIN_VALUE;
    private int updates;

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
            public void hide() { hidePad(); }
            public void keyboard() { releaseInput(); typeText(); }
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

        deck.label("画面显示");
        LinearLayout display = deck.choices();
        fitButton(display, "智能", TouchController.AUTO);
        fitButton(display, "铺满屏幕", TouchController.FILL);
        fitButton(display, "完整画面", TouchController.FIT);
        fitButton(display, "拉伸", TouchController.STRETCH);
        highlightFit();

        deck.label("操作方式");
        LinearLayout pointers = deck.choices();
        direct = deck.button(pointers, "直接触控", () -> pointer(false));
        pad = deck.button(pointers, "触控板", () -> pointer(true));
        shortcuts = deck.button(pointers, "快捷操作", this::togglePad);
        shortcuts.setEnabled(false);
        highlightPointer();

        deck.label("常用工具");
        LinearLayout video = deck.row();
        deck.tool(video, "画质", R.drawable.remote_quality, this::quality);
        hdr = deck.tool(video, "HDR", R.drawable.remote_hdr, this::hdrSettings);
        zoom = deck.tool(video, "缩放", R.drawable.remote_zoom, () -> zoom(!zoomMode));
        deck.tool(video, "复位", R.drawable.remote_reset, this::resetZoom);

        deck.label("键盘与鼠标");
        LinearLayout shortcuts = deck.row();
        deck.button(shortcuts, "键盘", this::typeText);
        deck.button(shortcuts, "右键", input::rightClick);
        deck.button(shortcuts, "Esc", () -> input.key("Escape"));
        deck.button(shortcuts, "退格", () -> input.key("Backspace"));
        deck.button(shortcuts, "回车", () -> input.key("Enter"));
        LinearLayout more = deck.choices();
        editLayout = deck.button(more, "编辑布局", this::editPad);
        editLayout.setEnabled(false);
        deck.button(more, "指针大小", this::cursorSize);
        deck.button(more, "详情", this::details);
        deck.button(more, "操作说明", this::help);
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
        deck.showPad(on);
        highlightPointer();
    }

    private void hidePad() {
        if (quick) {
            showPad(false);
            rememberInput();
        }
    }

    private void enableInput(boolean playing) {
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
    }

    private void fitButton(LinearLayout row, String text, int mode) {
        fitButtons[mode] = deck.button(row, text, () -> {
            resetZoom();
            input.setFitMode(mode);
            SessionPreferences.rememberDisplay(ui, landscape, mode);
            highlightFit();
            if (mode == TouchController.FILL) {
                Toast.makeText(ui, "边缘被裁切时，可用「缩放」平移或切换到「完整画面」。", Toast.LENGTH_SHORT).show();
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

    @Override public void onStatus(String text) { active(() -> message(text)); }

    @Override public void onInitialVideo(JSONObject config) {
        initialVideo = config;
        active(() -> {
            video.update(config, null);
            input.setEmbedded(video.config.optBoolean("draw_mouse"));
        });
    }

    @Override public void onVideoState(JSONObject config, JSONObject runtime) {
        active(() -> {
            video.update(config, runtime);
            input.setEmbedded(video.config.optBoolean("draw_mouse"));
            JSONObject monitor = video.runtime.optJSONObject("monitor");
            if (monitor != null) input.setDesktopSize(monitor.optInt("width"), monitor.optInt("height"));
            refreshHdr();
            if (video.hint()) {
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
        active(this::applyPreset);
    }

    // Decide once per connection. Stream reconfiguration, rotation, reconnect
    // of the video transport and decoder retries must not undo manual changes.
    private void applyPreset() {
        if (presetConsidered || socket == null || metadata == null) return;
        presetConsidered = true;
        Mode preferred = defaults.qualityFor(ui, pc.deviceId);
        if (!preferred.needsPreset()) return;
        if (video.runtime.optInt("viewer_count", -1) != 1) {
            Toast.makeText(ui, "未确认独享画面，保留当前画质。", Toast.LENGTH_SHORT).show();
            return;
        }
        changeQuality(preferred, true);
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
        return socket != null && MobileBitrate.eligible(socket.isUdpVideo(),
                video.runtime.optBoolean("hot_bitrate"), video.runtime.optInt("viewer_count"));
    }

    private String bitrateState() {
        String name = selected.label;
        if (!selected.adaptive()) return name;
        if (!smartAllowed()) return name + " · 调码暂停（需独享 UDP 热调）";
        return name + " · 动态调码中";
    }

    private void details() {
        if (socket == null || player == null || !authenticated) return;
        String codec = video.config.optString("codec", "—").toUpperCase(Locale.ROOT);
        String info = sourceTitle() + " · " + (pc.mesh ? "跨网" : "局域网") + " · " + codec
                + "\n" + metrics + "\n" + player.decoderLabel()
                + (firstFrameMs < 0 ? "" : "\n" + (trust != null && trust.resuming() ? "信任快连 · " : "")
                        + "连接到首帧 " + firstFrameMs + " ms")
                + "\n\n" + video.hdr(elapsedRealtime())
                + " · " + (video.runtime.optBoolean("native_nvenc") ? "原生 NVENC" : "普通编码")
                + "\n" + bitrateState() + " · " + video.config.optInt("bitrate_mbps") + " Mbps"
                + "\n\nFPS 按手机实际画面更新统计。解码耗时从手机收齐一帧起算，不含网络。"
                + "\n丢帧率按接收端可见的缺帧估算，WSS 无法统计发送前丢弃的画面。";
        ui.present(new AlertDialog.Builder(ui).setTitle("画面详情").setMessage(info)
                .setPositiveButton("关闭", null).create());
    }

    // Count texture updates actually consumed by the UI, not network ACKs or codec submissions.
    private void showStats() {
        VideoPlayer current = player;
        if (!ui.active(this) || current == null || socket == null) return;
        long now = elapsedRealtime();
        long elapsed = Math.max(1, now - statsStartMs);
        long fps = Math.round(updates * 1000.0 / elapsed);
        long received = socket.receivedFrames(), lost = socket.lostFrames();
        long count = Math.max(0, received - receivedAtTick), gaps = Math.max(0, lost - lostAtTick);
        receivedAtTick = received;
        lostAtTick = lost;
        long rtt = socket.rttMs();
        String latency = rtt > 0 ? rtt + " ms" : "—";
        String loss = socket.isUdpVideo() && count + gaps > 0
                ? String.format(Locale.ROOT, "%.1f%%", gaps * 100.0 / (count + gaps)) : "—";
        int delay = updates == 0 ? -1 : current.receiveToDecodeMs();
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
            if (rate > 0) {
                try { socket.sendJson(MobileQuality.automaticRate(rate)); }
                catch (JSONException impossible) { throw new IllegalStateException(impossible); }
            }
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
            stage.removeCallbacks(videoDeadline);
            stage.removeCallbacks(statsTick);
            updates = 0;
            statsStartMs = elapsedRealtime();
            receivedAtTick = socket.receivedFrames();
            lostAtTick = socket.lostFrames();
            stage.postDelayed(statsTick, 1_000);
            status.setVisibility(View.GONE);
            enableInput(true);
            screen.setOnTouchListener(input);
        });
    }

    @Override public void onVideoError(String text) {
        active(() -> {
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
        zoom.setText(enabled ? "完成缩放" : "缩放");
        deck.selected(zoom, enabled);
        if (enabled) Toast.makeText(ui, "双指缩放，单指平移。点「完成缩放」后操作电脑。", Toast.LENGTH_SHORT).show();
    }

    private void resetZoom() {
        zoomMode = false;
        input.resetZoom();
        zoom.setText("缩放");
        deck.selected(zoom, false);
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
                .setMessage("轻点点击，长按右键，双指上下滚动。直接触控时单指滑动可拖拽。触控板模式下，单指滑动只移动鼠标。"
                        + "\n\n智能模式优先铺满，裁切过多时显示完整画面。铺满屏幕会等比裁边，拉伸可能改变比例。"
                        + "\n\n点「缩放」后双指缩放、单指平移查看边缘，再点「完成缩放」操作电脑。点「复位」恢复当前显示模式的初始比例。"
                        + "\n\n触控板从指针原位移动，直接触控会定位到手指下方。快捷操作会显示虚拟鼠标。点「编辑布局」可分别拖动三个控件并调整大小和不透明度。按住左键，用另一指滑动可拖动窗口。滑动滚轮可滚动页面。桌面和任务视图分别发送 Win+D 和 Win+Tab。\n\n拖动侧边按钮可换边。返回依次收起面板和快捷操作，全部收起后再返回或切到后台会断开连接。")
                .setPositiveButton("知道了", null).create());
    }

    private void typeText() {
        EditText text = ui.field("发送文字到电脑当前输入位置", false, 2048);
        text.setMaxLines(4);
        AlertDialog dialog = new AlertDialog.Builder(ui).setTitle("键盘输入").setView(text)
                .setPositiveButton("发送", (d, which) -> input.text(text.getText().toString()))
                .setNegativeButton("取消", null).create();
        text.requestFocus();
        dialog.getWindow().setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE);
        ui.present(dialog);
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
                .setMessage(video.hdr(elapsedRealtime()) + "\n\n电脑开启 HDR 且画面过亮时可转换为 SDR。仅当前会话生效，同机观看者共享画面，切换时可能短暂停帧。")
                .setPositiveButton(action, (d, which) -> {
                    if (socket == null) return;
                    try {
                        JSONObject patch = video.toggleHdr(elapsedRealtime());
                        if (patch != null) socket.sendJson(patch);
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
                if (preset) patch.put("mobile_preset", true);
                if (!socket.sendJson(patch)) return;
                selected = mode;
                adaptive.reset(elapsedRealtime(), patch.optInt("bitrate_mbps"));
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
        if (stamp != previousTexture || stamp == 0) updates++;
        previousTexture = stamp;
    }
    @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture texture) {
        if (!restoreAfterPicker && !pauseForFiles()) active(() -> ui.disconnect(this, "画面窗口已关闭。"));
        return true;
    }

    void close() {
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
        if (socket != null) socket.close();
        if (link != null) link.close();
        if (player != null) player.close();
        if (surface != null) surface.release();
        socket = null;
        player = null;
    }
}
