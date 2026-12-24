package io.pureview.remote;

import java.io.IOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.Socket;
import java.net.SocketAddress;
import java.nio.ByteBuffer;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.ArrayDeque;
import java.util.Base64;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionStage;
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
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/** Single use, authenticated WSS connection. The PC accepts both input and ACKs on /ws. */
public final class RemoteSession implements AutoCloseable {
    public interface Listener {
        void onStatus(String text);
        void onAuthenticated();
        default void onTrustResult(AccountTrust result) {}
        default void onInitialVideo(JSONObject config) {}
        default void onVideoState(JSONObject config, JSONObject runtime) {}
        default void onCursor(float x, float y, boolean embedded) {}
        void onStream(JSONObject stream);
        void onVideo(byte[] packet);
        void onClosed(String safeMessage);
    }

    private enum Phase { NEW, OPENING, CHALLENGE, SIGNING, AUTH, ACTIVE, CLOSED }

    private final Pairing target;
    private final Listener listener;
    private final WebSocket.Factory transport;
    private final int loopbackPort;
    private final MeshLink forwarder;
    private ScheduledFuture<?> handshakeDeadline;
    private OkHttpClient meshClient;
    private WebSocket.Factory filesFactory;
    private String filesToken;
    private boolean filesV2;
    final FilePacing.Media fileMedia = new FilePacing.Media();
    private FileTransfer transfer;
    private boolean peerVerified;
    private int openingFailures;
    private final ScheduledThreadPoolExecutor timers = new ScheduledThreadPoolExecutor(1, job -> {
        Thread th = new Thread(job, "PureView-WSS");
        th.setDaemon(true);
        return th;
    });

    private volatile Phase phase = Phase.NEW;
    private volatile WebSocket socket;
    private final CompletableFuture<Void> drained = new CompletableFuture<>();
    private WebSocket closingSocket;
    private volatile boolean retryTrust;
    private AuthProof auth;
    private ScheduledFuture<?> deadline;
    private final RoundTrips probes = new RoundTrips();
    private volatile MobileVideoLink mobile;
    private volatile int generation = -1;
    private volatile boolean nativeWss;
    private volatile long wssReceived, wssDropped;
    private volatile String fallbackReason = "";
    private boolean offerSeen;
    private final MobileRecovery recovery = new MobileRecovery();
    private final MobileFlow flow = new MobileFlow();
    private final VideoOverlap overlap = new VideoOverlap();
    private boolean compareEnabled, choosing, udpEnded, awaitKey, fallbackPending;
    private int activeCodec = -1;
    private long compareUntil;
    private String compareId;
    private volatile VideoOverlap.Trial wssTrial;
    private VideoPath candidate;
    private String restoredId;
    private long lastKeyRequest = Long.MIN_VALUE;

    public RemoteSession(Pairing target, Listener listener) {
        this(target, listener, null);
    }

    /** Connect via this app's local forwarder. IP SAN validation still uses target.host. */
    public RemoteSession(Pairing target, Listener listener, int loopbackPort) {
        this(target, listener, loopbackPort, null);
    }

    RemoteSession(Pairing target, Listener listener, int loopbackPort, MeshLink forwarder) {
        if (!target.mesh || loopbackPort <= 0 || loopbackPort > 65535
                || (forwarder != null && !forwarder.forwarding(target, loopbackPort))) {
            throw new IllegalArgumentException("请使用跨网配对链接和有效的本机端口。");
        }
        this.target = target;
        this.listener = listener;
        this.loopbackPort = loopbackPort;
        this.forwarder = forwarder;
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
        this.forwarder = null;
        timers.setRemoveOnCancelPolicy(true);
    }

    public void connect(String mode, String secret) { connect(mode, secret, null); }

    synchronized void connect(String mode, String secret, AccountTrust trust) {
        if (phase != Phase.NEW) throw new IllegalStateException("请新建连接");
        auth = new AuthProof(target, mode, secret, trust);
        phase = Phase.OPENING;
        if (forwarder == null) timeout(15, "连接超时，请检查电脑地址和网络。");
        else timeout(30, "组网超时，请检查电脑端跨网服务、连接凭据和网络。");
        timers.execute(() -> {
            try {
                Request request = new Request.Builder()
                        .url("wss://" + target.host + ":" + target.port + "/ws").build();
                if (forwarder != null) {
                    // Keep OkHttp's default SAN verifier and the same pinned trust
                    // manager. Record success before OkHttp writes its HTTP upgrade.
                    OkHttpClient pinned = client(target, loopbackPort);
                    // File WSS uses the very same pin, SAN, host and loopback forwarding.
                    // Only the main socket owns the initial retry handshake callback.
                    filesFactory = pinned;
                    meshClient = pinned.newBuilder().hostnameVerifier((name, session) ->
                            pinned.hostnameVerifier().verify(name, session) && verified()).build();
                    openMesh(request);
                } else {
                    WebSocket.Factory factory = transport != null ? transport : client(target, loopbackPort);
                    synchronized (this) {
                        if (phase == Phase.OPENING) {
                            filesFactory = factory;
                            socket = factory.newWebSocket(request, incoming);
                        }
                    }
                }
            } catch (GeneralSecurityException | RuntimeException failure) {
                finish("无法建立安全连接，请检查系统时间和网络。");
            }
        });
    }

    // Only a paired, not-yet-verified EasyTier route can retry. Neither
    // HTTP upgrade nor any authentication message is ever replayed.
    private synchronized void openMesh(Request request) {
        if (phase != Phase.OPENING || peerVerified) return;
        if (!forwarder.forwarding(target, loopbackPort)) {
            finish("内置组网已停止，请重新连接。");
            return;
        }
        try {
            WebSocket attempt = meshClient.newWebSocket(request, incoming);
            socket = attempt;
            // Local TCP can accept before a route exists. Bound that wait
            // without shortening the subsequent upgrade or user authorization.
            handshakeDeadline = timers.schedule(() -> {
                synchronized (RemoteSession.this) {
                    if (phase == Phase.OPENING && socket == attempt && !peerVerified) attempt.cancel();
                }
            }, 2200, TimeUnit.MILLISECONDS);
        } catch (RuntimeException unavailable) {
            finish("无法启动安全连接，请重新连接。");
        }
    }

    private synchronized boolean verified() {
        if (phase != Phase.OPENING || socket == null || !forwarder.forwarding(target, loopbackPort)) return false;
        peerVerified = true;
        handshakeDeadline.cancel(false);
        timeout(15, "连接超时，请检查电脑地址和网络。");
        return true;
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
                // Hosts normally disable deflate. Also avoid OkHttp's concurrent
                // deflater shutdown during an interrupted upload to an older peer.
                .minWebSocketMessageToCompress(Long.MAX_VALUE)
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
                    if (forwarder != null && (!peerVerified || !forwarder.forwarding(target, loopbackPort))) {
                        finish("跨网连接已停止，请重新连接。");
                        return;
                    }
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
            if (phase != Phase.ACTIVE || ws != socket || mobile != null && wssTrial == null
                    || data.size() <= 18 || data.getByte(0) != 1) return;
            if (data.size() > 16 * 1024 * 1024) { finish("视频帧过大，请降低画质后重试。"); return; }
            // ACK the network-order frame number before submitting to the decoder.
            send(new byte[]{0x14, data.getByte(2), data.getByte(3), data.getByte(4), data.getByte(5)});
            byte[] packet = data.toByteArray();
            synchronized (RemoteSession.this) {
                if (phase != Phase.ACTIVE) return;
                if (mobile != null) {
                    if (wssTrial != null) sampleWss(packet);
                    return;
                }
                wssReceived++;
                present(packet);
            }
        }

        @Override public void onClosing(WebSocket ws, int code, String reason) {
            ws.close(1000, null);
            finish("电脑已关闭连接。");
        }

        @Override public void onClosed(WebSocket ws, int code, String reason) {
            if (drainComplete(ws)) return;
            finish("连接已关闭。");
        }

        @Override public void onFailure(WebSocket ws, Throwable error, Response response) {
            if (drainComplete(ws)) return;
            boolean invalidPeer = MeshLink.certificateError(error);
            synchronized (RemoteSession.this) {
                if (phase == Phase.CLOSED || socket != ws) return;
                if (forwarder != null && phase == Phase.OPENING && !peerVerified && response == null
                        && error instanceof IOException && !invalidPeer) {
                    handshakeDeadline.cancel(false);
                    socket = null;
                    int delay = MeshLink.retryDelay(error, openingFailures++);
                    timers.schedule(() -> openMesh(ws.request()), delay, TimeUnit.MILLISECONDS);
                    return;
                }
            }
            finish(invalidPeer || error instanceof SSLException
                    ? "证书或地址验证失败，请检查手机时间并重新扫描电脑二维码。"
                    : "无法连接电脑，请确认被控服务已开启，手机可访问该地址。");
        }
    };

    private void handle(WebSocket ws, JSONObject msg) throws JSONException, GeneralSecurityException {
        String type = msg.getString("type");
        if ("auth_fail".equals(type)) {
            AuthProof proof = auth;
            AccountTrust invalid = proof == null ? null : proof.trustResult(msg);
            if (invalid != null) {
                listener.onTrustResult(invalid);
                finish("电脑未接受本机的快连凭据，请重新验证同账号。");
                return;
            }
            if (proof != null && proof.isAccount() && "account_unavailable".equals(msg.opt("code"))) {
                retryTrust = proof.canRetryTrust(msg);
                finish("电脑暂时无法验证同账号连接，请稍后重试。");
                return;
            }
            finish(proof != null && proof.isAccount()
                    ? "账号授权无效或已过期。请确认手机和电脑已登录同一微软个人账号，并确认电脑的被控服务正在运行。"
                    : "连接未获授权，请检查凭据或在电脑端确认。");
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
            synchronized (this) {
                if (phase != Phase.AUTH || auth.isAccount()) throw new GeneralSecurityException();
            }
            listener.onStatus("请在被控电脑上确认本次连接。");
        } else if ("auth_ok".equals(type)) {
            AccountTrust enrolled;
            synchronized (this) {
                if (phase != Phase.AUTH) throw new GeneralSecurityException();
                enrolled = auth.trustResult(msg);
                Object token = msg.opt("files_token");
                if (token instanceof String value && value.matches("[0-9a-f]{64}")) filesToken = value;
                filesV2 = Integer.valueOf(2).equals(msg.opt("files_v"));
                auth.close();
                auth = null;
                phase = Phase.ACTIVE;
                deadline.cancel(false);
                timers.scheduleWithFixedDelay(this::ping, 1, 1, TimeUnit.SECONDS);
            }
            if (enrolled != null) listener.onTrustResult(enrolled);
            JSONObject config = msg.optJSONObject("video_config");
            if (config != null) listener.onInitialVideo(config);
            listener.onAuthenticated();
        } else if (phase == Phase.ACTIVE) {
            if ("mobile_cursor".equals(type)) {
                // Treat bad optional telemetry as absent. Never move the pointer on
                // behalf of the PC or accept coordinates before authentication.
                Object x = msg.opt("x"), y = msg.opt("y"), embedded = msg.opt("embedded");
                if (x instanceof Number && y instanceof Number && embedded instanceof Boolean) {
                    double nx = ((Number) x).doubleValue(), ny = ((Number) y).doubleValue();
                    if (nx >= 0 && nx <= 1 && ny >= 0 && ny <= 1)
                        listener.onCursor((float) nx, (float) ny, (Boolean) embedded);
                }
            } else if ("mobile_offer".equals(type)) {
                openVideo(msg);
            } else if ("mobile_compare_begin".equals(type) || "mobile_compare_end".equals(type)
                    || "mobile_chosen_wss".equals(type)) {
                comparison(type, msg);
            } else if ("mobile_retry_offer".equals(type)) {
                trialOffer(msg);
            } else if ("mobile_abort".equals(type)) {
                abortPromotion(msg.optString("id"));
            } else if ("mobile_init".equals(type)) {
                configureVideo(msg);
            } else if ("mobile_wss".equals(type)) {
                synchronized (this) {
                    noteFallback();
                    stopVideo();
                    fallbackPending = true;
                }
                listener.onStatus(fallbackReason + "，正在切换到 WSS…");
            } else if ("video_init".equals(type)) {
                configureWss(msg);
            } else if ("config_updated".equals(type)) {
                report(msg);
            } else if ("pong".equals(type)) {
                long sent = msg.optLong("t", -1);
                if (probes.reply(sent, millis())) {
                    // Cumulative host discards, not TCP packet loss. Ignore
                    // malformed or backwards counters and unsolicited pongs.
                    long dropped = msg.optLong("dropped", -1);
                    MobileVideoLink link = mobile;
                    if (link != null && msg.has("mobile_last_id"))
                        link.hostSent(msg.optLong("mobile_last_id", 0), sent);
                    if (mobile == null && dropped > wssDropped && dropped <= Integer.MAX_VALUE)
                        wssDropped = dropped;
                    if (msg.has("runtime") || msg.has("cur_mbps")) report(msg);
                }
            }
        }
    }

    synchronized boolean filesEnabled() {
        return phase == Phase.ACTIVE && filesToken != null && filesFactory != null
                && (forwarder == null || forwarder.forwarding(target, loopbackPort));
    }

    String fileScope() { return target.pin + "\0" + target.deviceId; }

    synchronized boolean filesResumable() { return filesEnabled() && filesV2; }

    FileTransfer newTransfer() throws IOException { return newTransfer(null); }

    synchronized FileTransfer newTransfer(String sender) throws IOException {
        if (!filesEnabled() || (transfer != null && !transfer.closed())) throw new IOException();
        Request request = new Request.Builder().url("wss://" + target.host + ":" + target.port + "/ws/files").build();
        transfer = new FileTransfer(filesFactory, request, filesToken, filesV2, fileMedia, sender);
        return transfer;
    }

    public boolean isUdpVideo() { return generation >= 0; }
    boolean isNativeWss() { return nativeWss && mobile == null; }
    String fallbackReason() { return fallbackReason; }

    synchronized String recoveryStatus() {
        long now = millis();
        String state = recovery.status(now, candidate != null);
        if (wssTrial != null) return "\n正在比较 WSS · 继续播放 UDP";
        if (compareEnabled && flow.prefersWss() && mobile == null && !flow.enableUdpProbe(now))
            state = "根据画面流畅度保留 WSS";
        if (compareEnabled && flow.quietSeconds(now) > 0)
            state = (mobile == null ? "WSS" : "已自动恢复 UDP") + " · " + flow.quietSeconds(now) + " 秒后重新评估";
        if (state.isEmpty() && !fallbackReason.isEmpty()) state = "已切换到 WSS";
        if (state.isEmpty()) return "";
        return "\n" + (fallbackReason.isEmpty() ? "" : fallbackReason + " · ") + state;
    }
    public long rttMs() { return probes.read(millis()); }
    long adaptiveRttMs() { return probes.take(millis()); }

    // A delayed pong can arrive several probes later on a congested relay.
    // Don't keep showing the last fast measurement during a long stall.
    static final class RoundTrips {
        private final ArrayDeque<Long> pending = new ArrayDeque<>();
        private long lastReply, rtt;
        private boolean fresh;

        synchronized void sent(long now) {
            if (pending.size() == 12) pending.removeFirst();
            pending.addLast(now);
        }

        synchronized boolean reply(long sent, long now) {
            if (sent > now || !pending.contains(sent)) return false;
            while (!pending.isEmpty() && pending.peekFirst() <= sent) pending.removeFirst();
            lastReply = now;
            fresh = true;
            rtt = Math.max(1, now - sent);
            return true;
        }

        synchronized long read(long now) { return now - lastReply < 3000 ? rtt : 0; }

        // A UI tick may reuse the displayed RTT, but it is not another probe.
        synchronized long take(long now) {
            if (!fresh) return 0;
            fresh = false;
            return now - lastReply <= 1500 ? rtt : 0;
        }
    }
    public long lostFrames() {
        MobileVideoLink link = mobile;
        return link == null ? wssDropped : link.lostFrames();
    }
    public long receivedFrames() {
        MobileVideoLink link = mobile;
        return link == null ? wssReceived : link.receivedFrames();
    }
    long repairedFrames() {
        MobileVideoLink link = mobile;
        return link == null ? 0 : link.repairedFrames();
    }

    private void report(JSONObject msg) throws JSONException {
        JSONObject config = msg.optJSONObject("video_config");
        if (config == null && "pong".equals(msg.optString("type")) && msg.opt("cur_mbps") instanceof Number) {
            double current = msg.optDouble("cur_mbps");
            if (current >= 2 && current <= 120 && current == (int) current)
                config = new JSONObject().put("bitrate_mbps", (int) current);
        }
        JSONObject runtime = msg.optJSONObject("runtime");
        if (runtime == null) runtime = new JSONObject();
        if (msg.has("hot_bitrate")) runtime.put("hot_bitrate", msg.optBoolean("hot_bitrate"));
        listener.onVideoState(config == null ? new JSONObject() : config, runtime);
    }

    // The render thread supplies counts of distinct texture updates. Never
    // substitute socket receive FPS for what the user actually saw.
    synchronized void playback(boolean udp, long elapsed, long received, long lost, int shown,
                               int maxGapMs, int decodeMs, int targetFps) {
        if (phase != Phase.ACTIVE || !compareEnabled || udp != isUdpVideo()) return;
        long now = millis();
        if (flow.sample(now, elapsed, received, lost, shown, maxGapMs, decodeMs, targetFps)
                && udp && wssTrial == null && now >= compareUntil && flow.compareWss(now)) {
            compareUntil = now + 3000;
            try {
                sendJson(new JSONObject().put("type", "mobile_compare").put("generation", generation));
            } catch (JSONException invalid) {
                compareUntil = 0;
            }
        }
    }

    private void present(byte[] frame) {
        if (awaitKey && (frame[1] & 1) == 0) return;
        awaitKey = false;
        if (!overlap.deliver(frame)) return;
        if (compareEnabled)
            flow.arrival(millis(), ByteBuffer.wrap(frame).getInt(6) & 0xffffffffL);
        listener.onVideo(frame);
    }

    private void join(VideoOverlap.Trial trial) {
        int key = trial.keyIndex();
        if (trial.failed || key < 0 || !overlap.join(trial.packets.get(key))) {
            // The live stream advanced to another GOP before the reply.
            // Never feed the decoder an old reference or mismatched deltas.
            overlap.reset();
            awaitKey = true;
            requestKeyFrame();
        } else {
            for (int i = key; i < trial.packets.size(); i++) present(trial.packets.get(i));
        }
        trial.packets.clear();
    }

    private void clearComparison() {
        compareUntil = 0;
        wssTrial = null;
        compareId = null;
        choosing = udpEnded = false;
    }

    private void sampleWss(byte[] frame) {
        long now = millis();
        wssTrial.add(frame, now);
        if (choosing || !wssTrial.failed && !wssTrial.ready()) return;
        choosing = !wssTrial.failed && flow.better(now, wssTrial.fps(), wssTrial.gap())
                && overlap.canJoin(wssTrial.packets.get(wssTrial.keyIndex()));
        try {
            sendJson(new JSONObject().put("type", choosing ? "mobile_choose_wss" : "mobile_keep_udp")
                    .put("id", compareId));
        } catch (JSONException invalid) {
            choosing = false;
        }
        if (!choosing) clearComparison();
    }

    private synchronized void comparison(String type, JSONObject msg) {
        if (phase != Phase.ACTIVE || !compareEnabled || !isUdpVideo()) return;
        String id = msg.optString("id");
        int gen = msg.optInt("generation", -1);
        if ("mobile_compare_begin".equals(type)) {
            if (compareUntil == 0 || millis() >= compareUntil || wssTrial != null
                    || gen != generation || !id.matches("[0-9a-f]{16}")) return;
            compareUntil = 0;
            compareId = id;
            wssTrial = new VideoOverlap.Trial();
        } else if (id.equals(compareId)) {
            if ("mobile_compare_end".equals(type)) {
                boolean interrupted = udpEnded;
                clearComparison();
                if (interrupted) fallback();
            } else if (choosing && gen == generation && msg.optInt("codec_id", -1) == activeCodec) {
                // The host has committed. No stream reset, second decoder or
                // login. The original UDP source remained visible until now.
                VideoOverlap.Trial winner = wssTrial;
                clearComparison();
                generation = -1;
                mobile.close();
                mobile = null;
                nativeWss = true;
                restoredId = null;
                long now = millis();
                flow.switched(now, false, true);
                recovery.arm(gen, activeCodec, now);
                fallbackReason = "UDP 画面持续卡顿";
                join(winner);
            }
        }
    }

    private synchronized void configureWss(JSONObject msg) throws JSONException {
        if (phase != Phase.ACTIVE) return;
        stopVideo();
        JSONObject stream = msg.getJSONObject("stream");
        nativeWss = stream.optBoolean("annex_b");
        int gen = msg.optInt("generation", -1), codec = msg.optInt("codec_id", -1);
        if (nativeWss && msg.optInt("mobile_recovery") == 1 && stream.optInt("stream_gen", -1) == gen
                && (codec == 0 ? "avc1" : "hvc1").equals(stream.optString("codec"))) {
            recovery.arm(gen, codec, millis());
            compareEnabled = msg.optInt("mobile_compare") == 1;
            activeCodec = codec;
            // Reconfiguration (resolution, HDR, etc.) on WSS is not a
            // second outage and must not extend the anti-flap timer.
            if (compareEnabled && fallbackPending) flow.switched(millis(), false, false);
        }
        fallbackPending = false;
        report(msg);
        listener.onStream(stream);
    }

    // One initial offer. Subsequent offers require a pending request on this
    // same pinned socket, with matching WSS codec and stream generation.
    private synchronized void openVideo(JSONObject offer) {
        if (phase != Phase.ACTIVE || offerSeen || nativeWss) return;
        offerSeen = true;
        try {
            VideoPath initial = new VideoPath(offer);
            mobile = initial.link;
            mobile.start();
        } catch (JSONException | RuntimeException invalid) {
            fallback();
        }
    }

    private synchronized void retryVideo(long now) throws JSONException {
        if (phase == Phase.ACTIVE && mobile == null && candidate == null
                && (!compareEnabled || flow.enableUdpProbe(now)) && recovery.request(now))
            sendJson(new JSONObject().put("type", "mobile_retry"));
    }

    private synchronized void trialOffer(JSONObject offer) {
        if (phase != Phase.ACTIVE || mobile != null || candidate != null
                || !recovery.accept(offer.optInt("generation", -1), offer.optInt("codec_id", -1), millis()))
            return;
        try {
            candidate = new VideoPath(offer);
            candidate.link.start();
        } catch (JSONException | RuntimeException invalid) {
            if (candidate != null) candidate.link.close();
            candidate = null;
        }
    }

    private synchronized void abortPromotion(String id) {
        if (phase != Phase.ACTIVE || !id.equals(restoredId)) return;
        recovery.aborted(millis());
        if (compareEnabled) flow.switched(millis(), false, true);
        overlap.reset();
        awaitKey = true;
        restoredId = null;
        generation = -1;
        mobile.close();
        mobile = null;
        requestKeyFrame();
    }

    private final class VideoPath implements MobileVideoLink.Listener {
        final MobileVideoLink link;
        final String id;
        final int gen, codec;
        final VideoOverlap.Trial trial = new VideoOverlap.Trial();

        VideoPath(JSONObject offer) throws JSONException {
            if (target.port >= 65535) throw new JSONException("视频端口不可用");
            id = offer.getString("id");
            gen = offer.optInt("generation", -1);
            codec = offer.optInt("codec_id", -1);
            // Always use the verified peer or the app's local forwarder.
            link = new MobileVideoLink(target.mesh ? "127.0.0.1" : target.host,
                    target.mesh ? loopbackPort : target.port + 1, offer, this);
        }

        @Override public void ready() {
            synchronized (RemoteSession.this) {
                if (candidate == this) link.configure(gen, codec, true);
                // The initial path waits for mobile_init on WSS.
            }
        }

        private boolean signal(String type) {
            try { return sendJson(new JSONObject().put("type", type).put("id", id)); }
            catch (JSONException invalid) { return false; }
        }

        @Override public void video(byte[] frame, int streamGen) {
            synchronized (RemoteSession.this) {
                if (phase != Phase.ACTIVE) return;
                if (candidate == this) {
                    long now = millis();
                    trial.add(frame, now);
                    boolean soft = flow.prefersWss();
                    if (trial.failed || compareEnabled && (link.lostFrames() > 0 || !flow.enableUdpProbe(now))) {
                        cancelTrial();
                        return;
                    }
                    if (compareEnabled && !trial.ready()) return;
                    if (compareEnabled && soft && !flow.better(now, trial.fps(), trial.gap())) {
                        cancelTrial();
                        return;
                    }
                    int key = trial.keyIndex();
                    if (key < 0 || !overlap.canJoin(trial.packets.get(key))) {
                        cancelTrial();
                        return;
                    }
                    if (!recovery.promote(streamGen, now) || !signal("mobile_promote")) return;
                    candidate = null;
                    mobile = link;
                    generation = streamGen;
                    restoredId = id;
                    fallbackReason = "";
                    if (compareEnabled) flow.switched(now, true, soft);
                    join(trial);
                    return;
                }
                if (link == mobile && streamGen == generation) present(frame);
            }
        }

        private void cancelTrial() {
            candidate = null;
            link.close();
            signal("mobile_cancel");
        }

        @Override public void requestKey() {
            synchronized (RemoteSession.this) {
                if (mobile == link && isUdpVideo()) requestKeyFrame();
            }
        }

        @Override public void repair(VideoDatagrams.Repair request, int streamGen) {
            synchronized (RemoteSession.this) {
                if (phase != Phase.ACTIVE || mobile != link || generation != streamGen) return;
                try {
                    sendJson(new JSONObject().put("type", "mobile_nack")
                            .put("id", request.id).put("parts", new JSONArray(request.parts)));
                } catch (JSONException ignored) {
                    // The IDR and WSS recovery paths remain independent.
                }
            }
        }

        @Override public void failed() {
            synchronized (RemoteSession.this) {
                if (candidate == this) {
                    candidate = null;
                    signal("mobile_cancel");
                } else if (mobile == link) {
                    if (choosing) udpEnded = true;
                    else fallback();
                }
            }
        }
    }

    private synchronized void configureVideo(JSONObject msg) throws JSONException {
        if (phase != Phase.ACTIVE || mobile == null) return;
        int gen = msg.optInt("generation", -1), codec = msg.optInt("codec_id", -1);
        JSONObject stream = msg.optJSONObject("stream");
        if (gen < 0 || gen > 255 || (codec != 0 && codec != 1) || stream == null
                || !stream.optBoolean("annex_b")
                || !(codec == 0 ? "avc1" : "hvc1").equals(stream.optString("codec"))) {
            fallback();
            return;
        }
        clearComparison();
        overlap.reset();
        flow.resetSamples();
        compareEnabled = msg.optInt("mobile_compare") == 1;
        fallbackPending = false;
        activeCodec = codec;
        generation = gen;
        stream.put("stream_gen", gen);
        // Accept fragments while the decoder is being prepared. The video
        // callback takes this session lock, so it cannot overtake onStream.
        mobile.configure(gen, codec, msg.optInt("mobile_nack") == 1);
        report(msg);
        listener.onStream(stream);
    }

    private synchronized void stopVideo() {
        recovery.disable();
        clearComparison();
        flow.resetSamples();
        overlap.reset();
        awaitKey = compareEnabled = false;
        activeCodec = -1;
        restoredId = null;
        if (candidate != null) candidate.link.close();
        candidate = null;
        generation = -1;
        MobileVideoLink link = mobile;
        mobile = null;
        if (link != null) link.close();
    }

    private void noteFallback() {
        if (!fallbackReason.isEmpty()) return;
        fallbackReason = generation < 0 ? "UDP 通道未建立"
                : receivedFrames() == 0 ? "UDP 未收到完整首帧" : "UDP 画面中断";
    }

    private void fallback() {
        noteFallback();
        stopVideo();
        if (phase == Phase.ACTIVE && !socket.send("{\"type\":\"mobile_fallback\"}"))
            finish("无法恢复视频连接。");
    }

    private static long millis() { return System.nanoTime() / 1_000_000L; }

    private void ping() {
        try {
            long pingAt = millis(), rtt = rttMs();
            probes.sent(pingAt);
            JSONObject ping = new JSONObject().put("type", "ping").put("t", pingAt);
            if (rtt > 0) ping.put("rtt", rtt);
            sendJson(ping);
            retryVideo(pingAt);
        } catch (JSONException invalid) {
            finish("连接状态检查失败。");
        }
    }

    public synchronized void send(byte[] packet) {
        if (phase == Phase.ACTIVE && !socket.send(ByteString.of(packet))) finish("网络繁忙，连接已结束。");
    }

    public synchronized boolean sendJson(JSONObject message) {
        if (phase != Phase.ACTIVE) return false;
        if (socket.send(message.toString())) return true;
        finish("网络繁忙，连接已结束。");
        return false;
    }

    /** Share a cooldown between manual and automatic recovery. Never restart the host encoder. */
    public synchronized void requestKeyFrame() {
        long now = millis();
        if (phase != Phase.ACTIVE
                || (lastKeyRequest != Long.MIN_VALUE && now - lastKeyRequest < 500)) return;
        lastKeyRequest = now;
        if (!socket.send("{\"type\":\"request_keyframe\"}")) finish("网络繁忙，连接已结束。");
    }

    // OkHttp queues the close frame. Destroying EasyTier immediately would
    // strand the host's active account lease until its dead-peer timeout.
    private synchronized boolean drainComplete(WebSocket ws) {
        if (ws != closingSocket) return false;
        closingSocket = null;
        drained.complete(null);
        return true;
    }

    private void finish(String message) {
        synchronized (this) {
            if (phase == Phase.CLOSED) return;
            boolean active = phase == Phase.ACTIVE;
            phase = Phase.CLOSED;
            filesToken = null;
            filesV2 = false;
            filesFactory = null;
            if (transfer != null) transfer.close();
            transfer = null;
            stopVideo();
            if (auth != null) auth.close();
            auth = null;
            if (deadline != null) deadline.cancel(false);
            if (handshakeDeadline != null) handshakeDeadline.cancel(false);
            WebSocket ws = socket;
            socket = null;
            if (ws != null) {
                if (active) {
                    ws.send("{\"type\":\"release_all\"}");
                    ws.send("{\"type\":\"mobile_disconnect\"}");
                }
                if (active && ws.close(1000, null)) {
                    closingSocket = ws;
                    timers.schedule(() -> {
                        if (!drained.isDone()) {
                            ws.cancel();
                            drainComplete(ws);
                        }
                    }, 1500, TimeUnit.MILLISECONDS);
                } else {
                    ws.cancel();
                }
            }
            if (closingSocket == null) drained.complete(null);
            timers.shutdown();
        }
        listener.onClosed(message);
    }

    @Override public void close() {
        finish("已断开连接。");
    }

    CompletionStage<Void> closeAndDrain() {
        close();
        return drained;
    }

    boolean canRetryTrust() { return retryTrust; }
}
