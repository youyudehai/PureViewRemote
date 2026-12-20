package io.pureview.remote;

import java.io.IOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.Socket;
import java.net.SocketAddress;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.Base64;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.ScheduledThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import javax.net.SocketFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLException;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;
import org.json.JSONException;
import org.json.JSONObject;

/** Single use, authenticated WSS connection. The PC accepts both input and ACKs on /ws. */
public final class RemoteSession implements AutoCloseable {
    public interface Listener {
        void onStatus(String text);
        void onAuthenticated();
        default void onInitialVideo(JSONObject config) {}
        void onStream(JSONObject stream);
        void onVideo(byte[] packet);
        void onClosed(String safeMessage);
    }

    private enum Phase { NEW, OPENING, CHALLENGE, SIGNING, AUTH, ACTIVE, CLOSED }

    private final Pairing target;
    private final Listener listener;
    private final WebSocket.Factory transport;
    private final int loopbackPort;
    private final ScheduledThreadPoolExecutor timers = new ScheduledThreadPoolExecutor(1, job -> {
        Thread th = new Thread(job, "PureView-WSS");
        th.setDaemon(true);
        return th;
    });

    private volatile Phase phase = Phase.NEW;
    private volatile WebSocket socket;
    private AuthProof auth;
    private ScheduledFuture<?> deadline;
    private volatile long pingAt;
    private volatile long rtt = 35;
    private long lastKeyRequest = Long.MIN_VALUE;

    public RemoteSession(Pairing target, Listener listener) {
        this(target, listener, null);
    }

    /** Connect via this app's local forwarder. IP SAN validation still uses target.host. */
    public RemoteSession(Pairing target, Listener listener, int loopbackPort) {
        if (!target.mesh || loopbackPort <= 0 || loopbackPort > 65535) {
            throw new IllegalArgumentException("请使用跨网配对链接和有效的本机端口。");
        }
        this.target = target;
        this.listener = listener;
        this.loopbackPort = loopbackPort;
        this.transport = null;
        timers.setRemoveOnCancelPolicy(true);
    }

    // In-memory transport for local protocol tests, never supplied by a scanned link.
    RemoteSession(Pairing target, Listener listener, WebSocket.Factory transport) {
        if (target.mesh) throw new IllegalArgumentException("请先连接内置组网。");
        this.target = target;
        this.listener = listener;
        this.transport = transport;
        this.loopbackPort = 0;
        timers.setRemoveOnCancelPolicy(true);
    }

    public synchronized void connect(String mode, String secret) {
        if (phase != Phase.NEW) throw new IllegalStateException("请新建连接");
        auth = new AuthProof(target, mode, secret);
        phase = Phase.OPENING;
        timeout(15, "连接超时，请检查电脑地址和网络。");
        timers.execute(() -> {
            try {
                WebSocket.Factory factory = transport != null ? transport : client(target, loopbackPort);
                Request request = new Request.Builder()
                        .url("wss://" + target.host + ":" + target.port + "/ws").build();
                synchronized (this) {
                    if (phase == Phase.OPENING) socket = factory.newWebSocket(request, incoming);
                }
            } catch (GeneralSecurityException | RuntimeException failure) {
                finish("无法建立安全连接，请检查系统时间和网络。");
            }
        });
    }

    // The generated Windows certificate is self-signed. Accept that exact leaf
    // public key only. OkHttp separately checks the address against the SAN.
    static final class PinnedTrust implements X509TrustManager {
        private final byte[] spki;

        PinnedTrust(Pairing target) {
            spki = Base64.getUrlDecoder().decode(target.pin);
        }

        @Override public void checkServerTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            if (chain == null || chain.length == 0 || chain[0] == null) throw new CertificateException();
            chain[0].checkValidity();
            try {
                byte[] digest = MessageDigest.getInstance("SHA-256").digest(chain[0].getPublicKey().getEncoded());
                if (!MessageDigest.isEqual(spki, digest)) throw new CertificateException("证书指纹不匹配");
            } catch (java.security.NoSuchAlgorithmException unexpected) {
                throw new CertificateException(unexpected);
            }
        }

        @Override public void checkClientTrusted(X509Certificate[] chain, String type) throws CertificateException {
            throw new CertificateException();
        }

        @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
    }

    // Use the original host and port for TLS, the WebSocket request and the
    // HTTP Host field. Only the TCP connection is directed to the local relay.
    static final class LoopbackTransport extends SocketFactory {
        private final InetSocketAddress destination;
        LoopbackTransport(int port) { destination = new InetSocketAddress("127.0.0.1", port); }

        @Override public Socket createSocket() {
            return new Socket(Proxy.NO_PROXY) {
                @Override public void connect(SocketAddress ignored, int timeout) throws IOException {
                    super.connect(destination, timeout);
                }
            };
        }

        @Override public Socket createSocket(String host, int port) throws IOException { throw new IOException(); }
        @Override public Socket createSocket(InetAddress host, int port) throws IOException { throw new IOException(); }
        @Override public Socket createSocket(String host, int port, InetAddress local, int localPort)
                throws IOException { throw new IOException(); }
        @Override public Socket createSocket(InetAddress host, int port, InetAddress local, int localPort)
                throws IOException { throw new IOException(); }
    }

    static OkHttpClient client(Pairing target, int loopbackPort) throws GeneralSecurityException {
        if (target.mesh != (loopbackPort > 0) || loopbackPort < 0 || loopbackPort > 65535) {
            throw new GeneralSecurityException("组网方式不匹配。");
        }
        PinnedTrust trust = new PinnedTrust(target);
        SSLContext context = SSLContext.getInstance("TLS");
        context.init(null, new TrustManager[]{trust}, null);
        OkHttpClient.Builder builder = new OkHttpClient.Builder();
        if (loopbackPort != 0) builder.socketFactory(new LoopbackTransport(loopbackPort));
        return builder
                .sslSocketFactory(context.getSocketFactory(), trust)
                .proxy(Proxy.NO_PROXY)
                .followRedirects(false).followSslRedirects(false)
                .retryOnConnectionFailure(false)
                .connectTimeout(8, TimeUnit.SECONDS)
                .readTimeout(12, TimeUnit.SECONDS)
                .writeTimeout(8, TimeUnit.SECONDS)
                .pingInterval(10, TimeUnit.SECONDS)
                .build();
    }

    private void timeout(int seconds, String message) {
        if (deadline != null) deadline.cancel(false);
        deadline = timers.schedule(() -> finish(message), seconds, TimeUnit.SECONDS);
    }

    private final WebSocketListener incoming = new WebSocketListener() {
        @Override public void onOpen(WebSocket ws, Response response) {
            try {
                synchronized (RemoteSession.this) {
                    if (phase != Phase.OPENING || ws != socket) { ws.cancel(); return; }
                    phase = auth.requiresProof() ? Phase.CHALLENGE : Phase.AUTH;
                    timeout(55, "验证超时，请检查被控电脑是否收到请求。");
                    if (!ws.send(auth.initial().toString())) {
                        finish("无法发送验证请求。");
                        return;
                    }
                }
                listener.onStatus("正在验证连接…");
            } catch (JSONException | IllegalStateException invalid) {
                finish("无法开始验证，请重新连接。");
            }
        }

        @Override public void onMessage(WebSocket ws, String text) {
            if (phase == Phase.CLOSED || ws != socket) return;
            if (text.length() > 1024 * 1024) { finish("电脑返回的信息过大。"); return; }
            try {
                handle(ws, new JSONObject(text));
            } catch (JSONException | GeneralSecurityException | IllegalStateException invalid) {
                finish("无法验证电脑或读取画面信息，请检查设备码并重新配对。");
            }
        }

        @Override public void onMessage(WebSocket ws, ByteString data) {
            if (phase != Phase.ACTIVE || ws != socket || data.size() <= 18 || data.getByte(0) != 1) return;
            if (data.size() > 16 * 1024 * 1024) { finish("视频帧过大，请降低画质后重试。"); return; }
            // ACK the network-order frame number before submitting to the decoder.
            send(new byte[]{0x14, data.getByte(2), data.getByte(3), data.getByte(4), data.getByte(5)});
            if (phase == Phase.ACTIVE) listener.onVideo(data.toByteArray());
        }

        @Override public void onClosing(WebSocket ws, int code, String reason) {
            ws.close(1000, null);
            finish("电脑已关闭连接。");
        }

        @Override public void onClosed(WebSocket ws, int code, String reason) {
            finish("连接已关闭。");
        }

        @Override public void onFailure(WebSocket ws, Throwable error, Response response) {
            finish(error instanceof SSLException
                    ? "证书或地址验证失败，请检查手机时间并重新扫描电脑二维码。"
                    : "无法连接电脑，请确认被控服务已开启，手机可访问该地址。");
        }
    };

    private void handle(WebSocket ws, JSONObject msg) throws JSONException, GeneralSecurityException {
        String type = msg.getString("type");
        if ("auth_fail".equals(type)) {
            finish("连接未获授权，请检查凭据或在电脑端确认。");
        } else if ("auth_challenge".equals(type)) {
            AuthProof proof;
            synchronized (this) {
                if (phase != Phase.CHALLENGE) throw new GeneralSecurityException();
                phase = Phase.SIGNING;
                proof = auth;
            }
            // Derivation is on the socket reader, never the UI thread. Closing
            // while it runs invalidates this request before the response is sent.
            JSONObject result = proof.respond(msg);
            synchronized (this) {
                if (phase != Phase.SIGNING) return;
                if (!ws.send(result.toString())) throw new IllegalStateException();
                phase = Phase.AUTH;
            }
        } else if ("auth_pending".equals(type)) {
            if (phase != Phase.AUTH) throw new GeneralSecurityException();
            listener.onStatus("请在被控电脑上确认本次连接。");
        } else if ("auth_ok".equals(type)) {
            synchronized (this) {
                if (phase != Phase.AUTH) throw new GeneralSecurityException();
                auth.close();
                auth = null;
                phase = Phase.ACTIVE;
                deadline.cancel(false);
                timers.scheduleWithFixedDelay(this::ping, 1, 1, TimeUnit.SECONDS);
            }
            JSONObject config = msg.optJSONObject("video_config");
            if (config != null) listener.onInitialVideo(config);
            listener.onAuthenticated();
        } else if (phase == Phase.ACTIVE) {
            if ("video_init".equals(type)) {
                listener.onStream(msg.getJSONObject("stream"));
            } else if ("pong".equals(type)) {
                long sent = msg.optLong("t", -1);
                if (sent == pingAt) rtt = Math.max(0, Math.min(3000, millis() - sent));
            }
        }
    }

    private static long millis() { return System.nanoTime() / 1_000_000L; }

    private void ping() {
        try {
            pingAt = millis();
            sendJson(new JSONObject().put("type", "ping").put("t", pingAt).put("rtt", rtt));
        } catch (JSONException invalid) {
            finish("连接状态检查失败。");
        }
    }

    public synchronized void send(byte[] packet) {
        if (phase == Phase.ACTIVE && !socket.send(ByteString.of(packet))) finish("网络繁忙，连接已结束。");
    }

    public synchronized void sendJson(JSONObject message) {
        if (phase == Phase.ACTIVE && !socket.send(message.toString())) finish("网络繁忙，连接已结束。");
    }

    /** Share a cooldown between manual and automatic recovery. Never restart the host encoder. */
    public synchronized void requestKeyFrame() {
        long now = millis();
        if (phase != Phase.ACTIVE
                || (lastKeyRequest != Long.MIN_VALUE && now - lastKeyRequest < 1_500)) return;
        lastKeyRequest = now;
        if (!socket.send("{\"type\":\"request_keyframe\"}")) finish("网络繁忙，连接已结束。");
    }

    private void finish(String message) {
        synchronized (this) {
            if (phase == Phase.CLOSED) return;
            boolean active = phase == Phase.ACTIVE;
            phase = Phase.CLOSED;
            if (auth != null) auth.close();
            auth = null;
            if (deadline != null) deadline.cancel(false);
            WebSocket ws = socket;
            socket = null;
            if (ws != null) {
                if (active) ws.send("{\"type\":\"release_all\"}");
                if (active && ws.close(1000, null)) {
                    timers.schedule(ws::cancel, 1500, TimeUnit.MILLISECONDS);
                } else {
                    ws.cancel();
                }
            }
            timers.shutdown();
        }
        listener.onClosed(message);
    }

    @Override public void close() {
        finish("已断开连接。");
    }
}
