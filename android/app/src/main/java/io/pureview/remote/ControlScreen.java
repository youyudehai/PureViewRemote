package io.pureview.remote;

import static io.pureview.remote.MainActivity.*;

import android.app.AlertDialog;
import android.graphics.SurfaceTexture;
import android.view.Gravity;
import android.view.Surface;
import android.view.TextureView;
import android.view.View;
import android.view.WindowManager;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.HorizontalScrollView;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

/** One foreground session. Only the video and network workers see encoded frames. */
final class ControlScreen implements TextureView.SurfaceTextureListener, RemoteSession.Listener,
        VideoPlayer.Listener, TouchController.Listener {
    private final MainActivity ui;
    private final Pairing pc;
    private final TouchController input;
    private final FrameLayout stage;
    private final TextureView screen;
    private final TextView title, status, pointer;
    private final LinearLayout tools;
    private Surface surface;
    private volatile VideoPlayer player;
    private volatile JSONObject metadata;
    private volatile JSONObject initialVideo;
    private final Object decoderLock = new Object();
    private volatile RemoteSession socket;
    private MeshLink link;
    private int videoWidth, videoHeight;
    private boolean trackpad;
    private Runnable begin;
    private final Runnable videoDeadline = this::videoLate;
    private final Runnable statsTick = this::showStats;
    private long statsStartMs, previousTexture = Long.MIN_VALUE;
    private int updates;

    ControlScreen(MainActivity ui, Pairing pc) {
        this.ui = ui;
        this.pc = pc;
        input = new TouchController(this);
        stage = new FrameLayout(ui);
        screen = new TextureView(ui);
        title = ui.label(pc.deviceId + (pc.mesh ? "   ·   跨网" : "   ·   局域网"), 13, WHITE, true);
        title.setMaxLines(2);
        status = ui.label("", 16, FADED, false);
        status.setPadding(ui.dp(24), ui.dp(8), ui.dp(24), ui.dp(8));
        status.setGravity(Gravity.CENTER);
        status.setBackground(ui.shape(0xe6151e32, 12));
        tools = ui.stack(false);
        pointer = ui.button("直接触控", SURFACE, MINT, this::togglePointer);
    }

    void open(FrameLayout root, String method, String secret) {
        LinearLayout page = ui.stack(true);
        page.setKeepScreenOn(true);
        LinearLayout bar = ui.stack(false);
        bar.setPadding(ui.dp(14), ui.dp(3), ui.dp(6), ui.dp(3));
        ui.share(bar, title);
        bar.addView(ui.button("断开", 0xff412131, 0xffff9d9d, () -> ui.disconnect(this, "已断开连接。")));
        ui.add(page, bar, 0);
        stage.setBackgroundColor(0xff03050a);
        begin = () -> connect(method, secret);
        screen.setSurfaceTextureListener(this);
        stage.addOnLayoutChangeListener((v,l,t,r,b,ol,ot,or,ob) -> fitVideo());
        stage.addView(screen, new FrameLayout.LayoutParams(FILL, FILL, Gravity.CENTER));
        stage.addView(status, new FrameLayout.LayoutParams(WRAP, WRAP, Gravity.CENTER));
        page.addView(stage, new LinearLayout.LayoutParams(FILL, 0, 1));

        HorizontalScrollView strip = new HorizontalScrollView(ui);
        strip.setHorizontalScrollBarEnabled(false);
        tools.setPadding(ui.dp(5), ui.dp(4), ui.dp(5), ui.dp(4));
        tools.addView(pointer);
        tool("键盘", this::typeText);
        tool("右键", input::rightClick);
        tool("画质", this::quality);
        tool("回车", () -> input.key("Enter"));
        tool("退格", () -> input.key("Backspace"));
        tool("Esc", () -> input.key("Escape"));
        tool("操作说明", this::help);
        strip.addView(tools);
        tools.setVisibility(View.GONE);
        ui.add(page, strip, 0);
        root.addView(page, FILL, FILL);
        message(pc.mesh ? "正在建立跨网连接…\n请保持电脑端被控服务开启。" : "正在连接局域网电脑…");
    }

    private void tool(String text, Runnable action) {
        TextView button = ui.button(text, PANEL, WHITE, action);
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(WRAP, WRAP);
        params.leftMargin = ui.dp(5);
        tools.addView(button, params);
    }

    private void message(String text) {
        status.setText(text);
        status.setVisibility(View.VISIBLE);
    }

    private void active(Runnable task) {
        ui.runOnUiThread(() -> { if (ui.active(this)) task.run(); });
    }

    @Override public void onSurfaceTextureAvailable(SurfaceTexture texture, int w, int h) {
        if (!ui.active(this) || begin == null) return;
        surface = new Surface(texture);
        player = new VideoPlayer(surface, this);
        Runnable first = begin;
        begin = null;
        first.run();
    }

    private void connect(String method, String secret) {
        if (!pc.mesh) {
            authenticate(method, secret, 0);
            return;
        }
        MeshLink mesh = new MeshLink(ui.getApplicationContext(), pc);
        link = mesh;
        new Thread(() -> {
            try {
                int port = mesh.start(method, secret);
                active(() -> authenticate(method, secret, port));
            } catch (javax.net.ssl.SSLPeerUnverifiedException mismatch) {
                active(() -> ui.disconnect(this, "证书验证失败，请检查手机时间并重新扫码。"));
            } catch (Exception failure) {
                active(() -> ui.disconnect(this,
                        "跨网连接失败。请检查连接密码或授权码、电脑上的组网服务和默认节点，确认手机允许使用流量后重试。"));
            }
        }, "PureView-Link").start();
    }

    private void authenticate(String method, String secret, int port) {
        message("正在核验证书和设备…");
        try {
            socket = pc.mesh ? new RemoteSession(pc, this, port) : new RemoteSession(pc, this);
            socket.connect(method, secret);
        } catch (IllegalArgumentException invalid) {
            ui.disconnect(this, "请重新配对并核对连接方式。");
        }
    }

    @Override public void onStatus(String text) { active(() -> message(text)); }

    @Override public void onInitialVideo(JSONObject config) { initialVideo = config; }

    private void videoLate() {
        if (ui.active(this)) message("还没有收到可显示的画面。请在「画质」中尝试兼容模式，或检查电脑端的屏幕采集。");
    }

    private void waitForVideo(String text) {
        message(text);
        stage.removeCallbacks(statsTick);
        if (videoWidth > 0) title.setText(sourceTitle());
        stage.removeCallbacks(videoDeadline);
        stage.postDelayed(videoDeadline, 12_000);
        screen.setOnTouchListener(null);
    }

    @Override public void onAuthenticated() {
        active(() -> {
            ui.remember(pc);
            tools.setVisibility(View.VISIBLE);
            waitForVideo("已连接，正在等待第一帧…");
        });
    }

    @Override public void onStream(JSONObject stream) {
        synchronized (decoderLock) {
            VideoPlayer current = player;
            if (current == null) return;
            metadata = stream;
            current.configure(stream);
        }
    }

    @Override public void onVideo(byte[] packet) {
        VideoPlayer current = player;
        if (current != null) current.sample(packet);
    }

    @Override public void onClosed(String reason) {
        active(() -> ui.disconnect(this, reason));
    }

    @Override public void onVideoSize(int w, int h) {
        active(() -> {
            videoWidth = w;
            videoHeight = h;
            title.setText(sourceTitle());
            fitVideo();
        });
    }

    private String sourceTitle() {
        return (pc.mesh ? "跨网" : "局域网") + "   ·   " + videoWidth + " × " + videoHeight;
    }

    // Count texture updates actually consumed by the UI, not network ACKs or codec submissions.
    private void showStats() {
        VideoPlayer current = player;
        if (!ui.active(this) || current == null) return;
        long now = android.os.SystemClock.elapsedRealtime();
        long fps = Math.round(updates * 1000.0 / Math.max(1, now - statsStartMs));
        int delay = updates == 0 ? -1 : current.receiveToDecodeMs();
        String summary = sourceTitle() + "\n" + fps + " FPS   ·   收帧到解码 "
                + (delay < 0 ? "—" : delay + " ms");
        title.setText(summary);
        statsStartMs = now;
        updates = 0;
        stage.postDelayed(statsTick, 1_000);
    }

    @Override public void onMissingKeyFrame() {
        RemoteSession current = socket;
        if (current != null) current.requestKeyFrame();
    }

    private void fitVideo() {
        if (videoWidth <= 0 || videoHeight <= 0 || stage.getWidth() <= 0 || stage.getHeight() <= 0) return;
        float ratio = Math.min(stage.getWidth() / (float) videoWidth, stage.getHeight() / (float) videoHeight);
        int width = Math.round(videoWidth * ratio);
        int height = Math.round(videoHeight * ratio);
        if (width != screen.getLayoutParams().width || height != screen.getLayoutParams().height) {
            screen.setLayoutParams(new FrameLayout.LayoutParams(width, height, Gravity.CENTER));
        }
    }

    @Override public void onFirstFrame() {
        active(() -> {
            stage.removeCallbacks(videoDeadline);
            stage.removeCallbacks(statsTick);
            updates = 0;
            statsStartMs = android.os.SystemClock.elapsedRealtime();
            stage.postDelayed(statsTick, 1_000);
            status.setVisibility(View.GONE);
            screen.setOnTouchListener(input);
        });
    }

    @Override public void onVideoError(String text) {
        active(() -> {
            stage.removeCallbacks(videoDeadline);
            stage.removeCallbacks(statsTick);
            if (videoWidth > 0) title.setText(sourceTitle());
            releaseInput();
            screen.setOnTouchListener(null);
            message(text + "\n请点下方「画质」切换至兼容模式。");
        });
    }

    private void togglePointer() {
        trackpad = !trackpad;
        input.setTrackpad(trackpad);
        pointer.setText(trackpad ? "触控板" : "直接触控");
        try {
            socket.sendJson(settings().put("draw_mouse", true));
        } catch (JSONException impossible) { throw new IllegalStateException(impossible); }
        Toast.makeText(ui, trackpad ? "单指移动鼠标，轻点点击" : "轻点点击，滑动拖拽", Toast.LENGTH_SHORT).show();
    }

    private void help() {
        ui.present(new AlertDialog.Builder(ui).setTitle("触控操作")
                .setMessage("轻点点击，长按右键，双指上下滚动。\n\n直接触控时单指滑动可拖拽。点「直接触控」切换到触控板，滑动只移动指针。\n\n左右滑动下方工具栏可查看更多按键。返回或切到后台将断开连接。")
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

    private JSONObject settings() throws JSONException {
        return new JSONObject().put("type", "set_video").put("persist", false);
    }

    private void quality() {
        String[] presets = {"被控端原画  ·  恢复初始编码", "兼容模式  ·  H.264  最高 720p / 30 fps", "重新同步画面"};
        ui.present(new AlertDialog.Builder(ui).setTitle("临时画质 · 同机观看者共享")
                .setItems(presets, (d, which) -> changeQuality(which))
                .setNegativeButton("取消", null).create());
    }

    private void changeQuality(int which) {
        JSONObject meta = metadata;
        try {
            // The PC only sends another video_init if an encoder setting changed.
            // Manually retry a failed decoder, never overwrite a newer init.
            if (which == 2 || status.isShown()) {
                synchronized (decoderLock) {
                    if (metadata != null && player != null) player.configure(metadata);
                }
                releaseInput();
                waitForVideo("正在同步画面…");
            }
            if (which < 2) {
                JSONObject patch = settings();
                int w = 0, h = 0;
                if (which == 1) {
                    w = meta == null ? 1280 : meta.optInt("width", 1280);
                    h = meta == null ? 720 : meta.optInt("height", 720);
                    float ratio = Math.min(1f, Math.min(1280f / Math.max(w,h), 720f / Math.min(w,h)));
                    w = Math.max(320, (int)(w * ratio) & ~1);
                    h = Math.max(240, (int)(h * ratio) & ~1);
                    patch.put("codec", "h264").put("chroma", "420").put("fps", 30)
                            .put("bitrate_mbps", 6).put("draw_mouse", true)
                            .put("gop_seconds", 1).put("auto_bitrate", false);
                } else if (initialVideo != null) {
                    for (String key : new String[]{"codec", "chroma", "fps", "bitrate_mbps",
                            "draw_mouse", "gop_seconds", "auto_bitrate"}) {
                        if (initialVideo.has(key)) patch.put(key, initialVideo.get(key));
                    }
                    if (trackpad) patch.put("draw_mouse", true);
                }
                socket.sendJson(patch.put("width", w).put("height", h));
            }
            socket.requestKeyFrame();
        } catch (JSONException impossible) { throw new IllegalStateException(impossible); }
    }

    @Override public void send(byte[] data) { if (socket != null) socket.send(data); }
    @Override public void sendJson(JSONObject msg) { if (socket != null) socket.sendJson(msg); }
    void releaseInput() { input.release(); }

    @Override public void onSurfaceTextureSizeChanged(SurfaceTexture t, int w, int h) {}
    @Override public void onSurfaceTextureUpdated(SurfaceTexture texture) {
        long stamp = texture.getTimestamp();
        if (stamp != previousTexture || stamp == 0) updates++;
        previousTexture = stamp;
    }
    @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture texture) {
        active(() -> ui.disconnect(this, "画面窗口已关闭。"));
        return true;
    }

    void close() {
        stage.removeCallbacks(statsTick);
        stage.removeCallbacks(videoDeadline);
        begin = null;
        releaseInput();
        screen.setOnTouchListener(null);
        screen.setSurfaceTextureListener(null);
        if (socket != null) socket.close();
        if (link != null) link.close();
        if (player != null) player.close();
        if (surface != null) surface.release();
        socket = null;
        player = null;
    }
}
