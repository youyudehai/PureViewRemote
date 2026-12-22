package io.pureview.remote;

import android.content.Context;
import java.io.File;
import java.io.IOException;
import java.net.BindException;
import java.net.ConnectException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.SocketTimeoutException;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.function.Consumer;
import java.util.function.IntConsumer;
import javax.net.ssl.SSLPeerUnverifiedException;
import javax.net.ssl.SSLSocket;
import okhttp3.OkHttpClient;

/** One foreground connection. No TUN, system routes, remote listeners or RPC portal. */
public final class MeshLink implements AutoCloseable {
    private static final String PEERS = "udp://183.230.36.171:11010,tcp://183.230.36.171:11010";
    private static final String LOCAL = "127.0.0.1";
    private static final String STUN = "stun.chat.bilibili.com:3478,stun.hitv.com:3478,"
            + "stun.miwifi.com:3478,stun.douyucdn.cn:18000";
    private final Pairing target;
    private final String deviceId;
    private final int remotePort;
    private final File executable;
    private final File workingDir;
    private final Launcher launcher;
    private final CountDownLatch cancelled = new CountDownLatch(1);
    private Process process;
    private Socket probing;
    private boolean started;
    private int forwarderPort;

    public MeshLink(Context context, Pairing pairing) {
        this(pairing, new File(context.getApplicationInfo().nativeLibraryDir, "libeasytier_core.so"),
                context.getCacheDir(), ProcessBuilder::start);
    }

    MeshLink(Context context, DeviceCode code) {
        this(code, new File(context.getApplicationInfo().nativeLibraryDir, "libeasytier_core.so"),
                context.getCacheDir(), ProcessBuilder::start);
    }

    // Tests supply a stand-in process without starting EasyTier or contacting any peers.
    interface Launcher { Process launch(ProcessBuilder builder) throws IOException; }

    MeshLink(Pairing pairing, File executable, File workingDir, Launcher launcher) {
        if (!pairing.mesh || !Pairing.MESH_SERVER.equals(pairing.host) || !pairing.token.isEmpty()) {
            throw new IllegalArgumentException("请扫描电脑端跨网二维码。");
        }
        this.target = pairing;
        this.deviceId = pairing.deviceId;
        this.remotePort = pairing.port;
        this.executable = executable;
        this.workingDir = workingDir;
        this.launcher = launcher;
    }

    MeshLink(DeviceCode code, File executable, File workingDir, Launcher launcher) {
        this.target = null;
        this.deviceId = code.id;
        this.remotePort = code.port;
        this.executable = executable;
        this.workingDir = workingDir;
        this.launcher = launcher;
    }

    private static String digest(String text, int bytes) throws GeneralSecurityException {
        byte[] encoded = text.getBytes(StandardCharsets.UTF_8);
        try {
            return AuthProof.hex(MessageDigest.getInstance("SHA-256").digest(encoded), bytes);
        } finally {
            Arrays.fill(encoded, (byte)0);
        }
    }

    private String networkId() {
        return deviceId.startsWith("PV") ? deviceId.substring(2) : deviceId;
    }

    private String deriveSecret(String mode, String secret) throws GeneralSecurityException {
        if ("account".equals(mode)) {
            if (!AuthProof.validAccount(target, secret)) {
                throw new IllegalArgumentException("本次账号授权无效，请刷新设备列表后重试。");
            }
            // The host already derived this value. The signing seed stays in the app.
            return secret.substring(64);
        }
        String pin;
        if ("password".equals(mode)) {
            pin = AuthProof.meshPin(deviceId, secret);
        } else if ("pin".equals(mode) && secret != null && !secret.trim().isEmpty() && secret.length() <= 256) {
            pin = secret.trim();
        } else {
            throw new IllegalArgumentException("请输入授权码或连接密码。");
        }
        return digest("pureview-et-sec-v2:" + networkId() + ":" + pin, 12);
    }

    private ProcessBuilder command(String meshSecret, int port) throws GeneralSecurityException {
        ProcessBuilder builder = new ProcessBuilder(executable.getAbsolutePath(),
                "--no-tun", "--use-smoltcp", "--no-listener", "--private-mode=true",
                "--disable-encryption=false", "--disable-p2p=false", "--disable-upnp=true",
                "--disable-udp-hole-punching=false", "--disable-tcp-hole-punching=false",
                "--bind-device=false", "--hostname", "PV-Android", "--default-protocol", "udp",
                "--console-log-level", "off", "--file-log-level", "off");
        builder.directory(workingDir).redirectInput(ProcessBuilder.Redirect.PIPE)
                .redirectErrorStream(true).redirectOutput(new File("/dev/null"));
        Map<String, String> env = builder.environment();
        env.keySet().removeIf(key -> key.startsWith("ET_"));
        // The packaged core exits on stdin EOF if Android kills the Activity process.
        env.put("PUREVIEW_PARENT_PIPE", "1");
        // Match pairing.py without putting passwords, mesh secrets or routing
        // parameters in the command line, a file or application diagnostics.
        env.put("ET_NETWORK_NAME", "pv2-" + digest("pureview-et-net-v2:" + networkId(), 7));
        env.put("ET_NETWORK_SECRET", meshSecret);
        env.put("ET_PEERS", PEERS);
        env.put("ET_STUN_SERVERS", STUN);
        env.put("ET_IPV4", "10.126.126." + (2 + new SecureRandom().nextInt(253)) + "/24");
        // EasyTier 2.6.4 accepts a comma-delimited list. Keep the WSS route
        // alive while probing and playing video on the adjacent PC UDP port.
        String path = LOCAL + ":" + port + "/" + Pairing.MESH_SERVER + ":";
        String routes = "tcp://" + path + remotePort;
        if (remotePort < 65535) routes += ",udp://" + path + (remotePort + 1);
        env.put("ET_PORT_FORWARD", routes);
        return builder;
    }

    static int reserve(ServerSocket tcp, DatagramSocket udp) throws IOException {
        tcp.bind(new InetSocketAddress(LOCAL, 0));
        if (udp != null) udp.bind(tcp.getLocalSocketAddress());
        return tcp.getLocalPort();
    }

    /** Run on a worker. A listening loopback socket alone is not evidence that the PC is reachable. */
    public int start(String mode, String secret) throws IOException, GeneralSecurityException, InterruptedException {
        if (target == null) throw new IllegalStateException("首次配对需要核对电脑身份。");
        return launch(mode, secret, true).localPort;
    }

    /**
     * Start the local route for a known computer. This does NOT verify or
     * establish reachability. RemoteSession owns the one pinned TLS handshake.
     */
    int openForwarder(String mode, String secret)
            throws IOException, GeneralSecurityException, InterruptedException {
        if (target == null) throw new IllegalStateException("首次配对需要核对电脑身份。");
        return launch(mode, secret, false).localPort;
    }

    /**
     * A single foreground fast reconnect. Launch the forwarder while Android
     * builds the controls and creates the video surface. Never send a login
     * until the surface owner accepts the result and verifies the pinned PC.
     */
    final class Opening {
        private final CompletableFuture<Integer> port = new CompletableFuture<>();
        private volatile boolean claimed;
        private Opening(String meshSecret, Consumer<Boolean> probe) {
            new Thread(() -> {
                int number;
                try {
                    number = launch(() -> meshSecret, false).localPort;
                } catch (Exception failure) {
                    port.complete(0);
                    return;
                }
                port.complete(number);
                if (probe != null && !claimed) probe.accept(reachable(number));
            }, "PureView-Link").start();
        }

        // Same unauthenticated, three-byte reachability check as Windows.
        // Never perform TLS, send a login or allocate a video session here.
        private boolean reachable(int number) {
            InetSocketAddress endpoint = new InetSocketAddress(LOCAL, number);
            try (DatagramSocket socket = new DatagramSocket(new InetSocketAddress(LOCAL, 0))) {
                socket.setSoTimeout(600);
                DatagramPacket hello = new DatagramPacket(new byte[]{'P', 'V', 5}, 3, endpoint);
                for (int i = 0; i < 8 && !claimed && forwarding(target, number); i++) {
                    socket.send(hello);
                    byte[] reply = new byte[4];
                    DatagramPacket packet = new DatagramPacket(reply, reply.length);
                    try {
                        socket.receive(packet);
                    } catch (SocketTimeoutException waiting) {
                        continue;
                    }
                    if (endpoint.equals(packet.getSocketAddress()) && packet.getLength() == 3
                            && reply[0] == 'P' && reply[1] == 'V' && reply[2] == (byte)0x87) return true;
                }
            } catch (IOException | SecurityException ignored) { /* User tap can start a fresh route. */ }
            return false;
        }

        // The click re-opens the sealed record independently. Return the exact
        // original object required by forwarding() after matching every field.
        Pairing claim(Pairing pc) {
            synchronized (MeshLink.this) {
                if (claimed || cancelled.getCount() == 0 || (process != null && !process.isAlive())
                        || pc == null || !pc.mesh || !pc.token.isEmpty() || !target.host.equals(pc.host)
                        || !target.deviceId.equals(pc.deviceId) || !target.pin.equals(pc.pin)
                        || target.port != pc.port) return null;
                claimed = true;
                return target;
            }
        }

        Pairing pairing() { return target; }

        MeshLink link() { return MeshLink.this; }

        void whenReady(IntConsumer consumer) {
            port.thenAccept(consumer::accept);
        }
    }

    Opening prepareTrusted(AccountTrust trust, String grant) {
        if (trust == null || !trust.resuming() || !deviceId.equals(trust.deviceId)
                || !AuthProof.validAccount(target, grant)) {
            throw new IllegalArgumentException("请重新验证同账号。");
        }
        return new Opening(grant.substring(64), null);
    }

    Opening preconnect(AccountTrust.Route route, Consumer<Boolean> probe) {
        if (target == null || route.pc != target || !route.secret.matches("[0-9a-f]{24}")
                || target.port > 65534 || probe == null) throw new IllegalArgumentException();
        return new Opening(route.secret, probe);
    }

    synchronized boolean forwarding(Pairing pc, int port) {
        return pc == target && port > 0 && forwarderPort == port && process != null
                && process.isAlive() && cancelled.getCount() != 0;
    }

    static final class Preview {
        final int localPort;
        final String candidatePin;
        Preview(int localPort, String candidatePin) {
            this.localPort = localPort;
            this.candidatePin = candidatePin;
        }
    }

    Preview preview(String mode, String secret) throws IOException, GeneralSecurityException, InterruptedException {
        if (target != null) throw new IllegalStateException("已配对电脑必须使用原证书验证。");
        return launch(mode, secret, true);
    }

    private interface RouteSecret {
        String derive() throws GeneralSecurityException;
    }

    private Preview launch(String mode, String secret, boolean probe)
            throws IOException, GeneralSecurityException, InterruptedException {
        return launch(() -> deriveSecret(mode, secret), probe);
    }

    private Preview launch(RouteSecret secret, boolean probe)
            throws IOException, GeneralSecurityException, InterruptedException {
        synchronized (this) {
            if (started) throw new IllegalStateException("请新建组网连接。");
            started = true;
        }
        boolean ready = false;
        try {
            checkCancelled();
            int port;
            ProcessBuilder builder;
            OkHttpClient client;
            // The OS allocates independent TCP and UDP port spaces. If the
            // chosen TCP number is busy on UDP, retry before deriving secrets.
            // Keep both sockets until the native forwarder is ready to launch.
            for (int attempt = 0; ; attempt++) {
                checkCancelled();
                try (ServerSocket tcp = new ServerSocket();
                     DatagramSocket udp = remotePort < 65535 ? new DatagramSocket(null) : null) {
                    port = reserve(tcp, udp);
                    builder = command(secret.derive(), port);
                    client = !probe || target == null ? null : RemoteSession.client(target, port);
                    break;
                } catch (BindException busy) {
                    if (attempt >= 7) throw busy;
                }
            }
            checkCancelled();
            Process child;
            try {
                child = launcher.launch(builder);
            } catch (IOException | SecurityException failure) {
                throw new IOException("无法启动内置组网，请检查应用是否完整安装。");
            } finally {
                builder.environment().keySet().removeIf(key -> key.startsWith("ET_"));
            }
            synchronized (this) {
                process = child;
                checkCancelled();
                if (!child.isAlive()) throw new IOException("内置组网已停止，请检查应用版本。");
                if (!probe) forwarderPort = port;
            }
            String candidate = probe ? awaitPeer(client, child, port) : null;
            checkCancelled();
            ready = true;
            return new Preview(port, candidate);
        } finally {
            if (!ready) close();
        }
    }

    private void checkCancelled() throws InterruptedException {
        if (cancelled.getCount() == 0 || Thread.currentThread().isInterrupted()) {
            throw new InterruptedException("已取消组网。");
        }
    }

    private String awaitPeer(OkHttpClient client, Process child, int port) throws IOException, InterruptedException {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(30);
        int attempts = 0;
        while (System.nanoTime() < deadline) {
            checkCancelled();
            if (!child.isAlive()) throw new IOException("内置组网已停止，请检查应用版本。");
            int delay;
            try (Socket socket = new RemoteSession.LoopbackTransport(port).createSocket()) {
                synchronized (this) {
                    checkCancelled();
                    probing = socket;
                }
                // Same loopback-only TCP transport, exact leaf SPKI and IP SAN as WSS.
                // Complete just the TLS handshake. Never send HTTP or login data during probes.
                socket.connect(new InetSocketAddress(Pairing.MESH_SERVER, remotePort), 500);
                socket.setSoTimeout(2200);
                if (target == null) {
                    // Preview deliberately ends TLS before any application data.
                    String pin = CertificatePreview.probe(socket, remotePort);
                    checkCancelled();
                    if (!child.isAlive()) throw new IOException("内置组网已停止。");
                    return pin;
                }
                try (SSLSocket tls = (SSLSocket) client.sslSocketFactory()
                        .createSocket(socket, target.host, target.port, true)) {
                    tls.setSoTimeout(2200);
                    tls.startHandshake();
                    if (!client.hostnameVerifier().verify(target.host, tls.getSession())) {
                        throw new SSLPeerUnverifiedException("电脑地址不匹配。");
                    }
                }
                checkCancelled();
                if (child.isAlive()) return target.pin;
                throw new IOException("内置组网已停止。");
            } catch (IOException unavailable) {
                checkCancelled();
                // While the mesh is starting, the local forwarder may accept TCP
                // and immediately hang up (including during ClientHello).
                if (certificateError(unavailable))
                    throw new SSLPeerUnverifiedException("证书验证失败，请检查手机时间并重新扫码。");
                delay = retryDelay(unavailable, attempts++);
            } finally {
                synchronized (this) { probing = null; }
            }
            cancelled.await(delay, TimeUnit.MILLISECONDS);
        }
        throw new IOException("暂未连通电脑，请检查电脑端跨网服务、连接凭据和网络。");
    }

    // A refused loopback connection never crossed the network. Back off to
    // the original interval; never increase the rate of remote TLS probes.
    static int retryDelay(Throwable failure, int attempts) {
        return failure instanceof ConnectException ? 50 << Math.min(3, attempts) : 400;
    }

    static boolean certificateError(Throwable failure) {
        while (failure != null) {
            if (failure instanceof SSLPeerUnverifiedException
                    || failure instanceof java.security.cert.CertificateException
                    || failure instanceof java.security.cert.CertPathValidatorException) return true;
            failure = failure.getCause();
        }
        return false;
    }

    @Override public void close() {
        Process child;
        Socket socket;
        synchronized (this) {
            cancelled.countDown();
            child = process;
            process = null;
            socket = probing;
            probing = null;
        }
        if (child != null) child.destroyForcibly();
        if (socket != null) {
            try { socket.close(); } catch (IOException ignored) {}
        }
    }
}
