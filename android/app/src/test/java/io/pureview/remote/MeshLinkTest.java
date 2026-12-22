package io.pureview.remote;

import java.io.BufferedReader;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.BindException;
import java.net.ConnectException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.SSLPeerUnverifiedException;
import javax.net.ssl.SSLSocket;
import okhttp3.tls.HandshakeCertificates;
import okhttp3.tls.HeldCertificate;
import org.junit.After;
import org.junit.Test;
import static org.junit.Assert.*;

public final class MeshLinkTest {
    private static final String MESH = "https://10.126.126.1:8443/" + PairingTest.SECURITY + "&mesh=1";
    private static final String PASSWORD = "Windows✓示例🎧!!9";
    private static final File FAKE = new File("libeasytier_core.so");
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final StubProcess child = new StubProcess();
    private final Pairing target = Pairing.parse(MESH);
    private MeshLink link;

    private static final class StubProcess extends Process {
        volatile boolean stopped;
        @Override public int exitValue() {
            if (!stopped) throw new IllegalThreadStateException();
            return 0;
        }
        @Override public void destroy() { stopped = true; }
        @Override public int waitFor() { return exitValue(); }
        @Override public OutputStream getOutputStream() { throw new UnsupportedOperationException(); }
        @Override public InputStream getErrorStream() { throw new UnsupportedOperationException(); }
        @Override public InputStream getInputStream() { throw new UnsupportedOperationException(); }
    }

    @After public void cleanup() {
        if (link != null) link.close();
        worker.shutdownNow();
    }

    private int localPort(ProcessBuilder builder, Pairing pc) {
        String route = builder.environment().get("ET_PORT_FORWARD");
        String prefix = "tcp://127.0.0.1:";
        assertTrue(route.startsWith(prefix));
        int port = Integer.parseInt(route.substring(prefix.length(), route.indexOf('/', prefix.length())));
        assertTrue(port > 0 && port <= 65535);
        String expected = prefix + port + "/10.126.126.1:" + pc.port;
        if (pc.port < 65535) expected += ",udp://127.0.0.1:" + port + "/10.126.126.1:" + (pc.port + 1);
        assertEquals(expected, route);
        return port;
    }

    @Test public void holdsBothReservationsOnOneLoopbackPort() throws Exception {
        try (ServerSocket tcp = new ServerSocket(); DatagramSocket udp = new DatagramSocket(null);
             ServerSocket otherTcp = new ServerSocket(); DatagramSocket otherUdp = new DatagramSocket(null)) {
            int port = MeshLink.reserve(tcp, udp);
            InetSocketAddress expected = new InetSocketAddress("127.0.0.1", port);
            assertEquals(expected, tcp.getLocalSocketAddress());
            assertEquals(expected, udp.getLocalSocketAddress());
            assertThrows(BindException.class, () -> otherTcp.bind(expected));
            assertThrows(BindException.class, () -> otherUdp.bind(expected));
        }
    }

    @Test public void customPcPortsAndNoUdpOverflowAt65535() throws Exception {
        for (int port : new int[]{9443, 65534, 65535}) {
            Pairing pc = Pairing.parse(MESH.replace(":8443/", ":" + port + "/"));
            link = new MeshLink(pc, FAKE, null, builder -> {
                localPort(builder, pc);
                throw new IOException("test stop");
            });
            assertThrows(IOException.class, () -> link.start("pin", "123456"));
        }
    }

    @Test public void matchesWindowsMeshAndKeepsSecretsOutOfCommandLine() {
        for (String mode : new String[]{"pin", "password"}) {
            String value = mode.equals("pin") ? "123456" : PASSWORD;
            link = new MeshLink(target, FAKE, null, builder -> {
                Map<String, String> env = builder.environment();
                assertEquals("pv2-2bd62fccce1bc4", env.get("ET_NETWORK_NAME"));
                assertEquals(mode.equals("pin") ? "be6c7d4bd2a4603b1522116b" : "2100767f31f92315b7164f6d",
                        env.get("ET_NETWORK_SECRET"));
                assertEquals("udp://183.230.36.171:11010,tcp://183.230.36.171:11010", env.get("ET_PEERS"));
                assertFalse(env.containsKey("ET_RPC_PORTAL"));
                assertFalse(env.containsKey("ET_LISTENERS"));
                assertEquals("1", env.get("PUREVIEW_PARENT_PIPE"));
                assertEquals(ProcessBuilder.Redirect.PIPE, builder.redirectInput());
                assertFalse(env.containsValue(value));
                localPort(builder, target);
                String local = env.get("ET_IPV4");
                assertTrue(local.startsWith("10.126.126.") && local.endsWith("/24"));
                int octet = Integer.parseInt(local.split("[./]")[3]);
                assertTrue(octet >= 2 && octet <= 254);
                String cli = String.join(" ", builder.command());
                for (String sensitive : new String[]{value, target.deviceId, env.get("ET_NETWORK_NAME"),
                        env.get("ET_NETWORK_SECRET"), env.get("ET_PORT_FORWARD"), "183.230.36.171"}) {
                    assertFalse(cli.contains(sensitive));
                }
                assertEquals(new File("/dev/null"), builder.redirectOutput().file());
                assertTrue(builder.redirectErrorStream());
                for (String flag : new String[]{"--no-tun", "--use-smoltcp", "--no-listener",
                        "--private-mode=true", "--disable-encryption=false", "--disable-upnp=true"}) {
                    assertTrue(builder.command().contains(flag));
                }
                throw new IOException("Untrusted diagnostic " + value);
            });
            IOException failure = assertThrows(IOException.class, () -> link.start(mode, value));
            assertFalse(failure.getMessage().contains(value));
            assertNull(failure.getCause());
        }
    }

    @Test public void rejectsLanAndInvalidAuthBeforeLaunching() {
        MeshLink.Launcher unexpected = builder -> { throw new AssertionError("must not launch"); };
        assertThrows(IllegalArgumentException.class, () -> new MeshLink(
                Pairing.parse(PairingTest.LINK), FAKE, null, unexpected));
        link = new MeshLink(target, FAKE, null, unexpected);
        assertThrows(IllegalArgumentException.class, () -> link.start("token", PairingTest.TOKEN));
        link = new MeshLink(target, FAKE, null, unexpected);
        link.close();
        assertThrows(InterruptedException.class, () -> link.start("pin", "123456"));
    }

    private static final String GRANT = "ab".repeat(32) + "cd".repeat(12);

    @Test public void trustedForwarderCanFinishBeforeSurfaceAndDoesNotOpenTls() throws Exception {
        try (ServerSocket server = new ServerSocket()) {
            CountDownLatch launched = new CountDownLatch(1);
            link = new MeshLink(target, FAKE, null, builder -> {
                server.bind(new InetSocketAddress("127.0.0.1", localPort(builder, target)));
                assertEquals(GRANT.substring(64), builder.environment().get("ET_NETWORK_SECRET"));
                assertFalse(builder.environment().toString().contains(GRANT.substring(0, 64)));
                launched.countDown();
                return child;
            });
            AccountTrust trust = AccountTrust.resume(target.deviceId, "test", "sealed");
            MeshLink.Opening opening = link.prepareTrusted(trust, GRANT);
            assertTrue(launched.await(4, TimeUnit.SECONDS));
            server.setSoTimeout(150);
            assertThrows(java.net.SocketTimeoutException.class, server::accept);
            CompletableFuture<Integer> port = new CompletableFuture<>();
            opening.whenReady(port::complete);
            assertSame(link, opening.link());
            assertEquals(server.getLocalPort(), (int) port.get(3, TimeUnit.SECONDS));
            assertTrue(link.forwarding(target, server.getLocalPort()));
            opening.link().close();
            assertTrue(child.stopped);
            assertFalse(link.forwarding(target, server.getLocalPort()));
        }
    }

    @Test public void surfaceCanBecomeReadyWhileTrustedLaunchIsBlockedAndCancelIt() throws Exception {
        CountDownLatch starting = new CountDownLatch(1), resume = new CountDownLatch(1);
        link = new MeshLink(target, FAKE, null, builder -> {
            starting.countDown();
            try { assertTrue(resume.await(4, TimeUnit.SECONDS)); }
            catch (InterruptedException e) { throw new IOException(e); }
            return child;
        });
        AccountTrust trust = AccountTrust.resume(target.deviceId, "test", "sealed");
        MeshLink.Opening opening = link.prepareTrusted(trust, GRANT);
        assertTrue(starting.await(3, TimeUnit.SECONDS));
        CompletableFuture<Integer> port = new CompletableFuture<>();
        opening.whenReady(port::complete);
        assertFalse(port.isDone());
        link.close();
        resume.countDown();
        assertEquals(0, (int) port.get(3, TimeUnit.SECONDS));
        assertTrue(child.stopped);
    }

    @Test public void earlyLaunchRequiresMatchingVerifiedAccountInput() {
        link = new MeshLink(target, FAKE, null, builder -> { throw new AssertionError("must not launch"); });
        AccountTrust here = AccountTrust.resume(target.deviceId, "test", "sealed");
        AccountTrust elsewhere = AccountTrust.resume("87654321", "test", "sealed");
        assertThrows(IllegalArgumentException.class, () -> link.prepareTrusted(null, GRANT));
        assertThrows(IllegalArgumentException.class, () -> link.prepareTrusted(elsewhere, GRANT));
        assertThrows(IllegalArgumentException.class, () -> link.prepareTrusted(here, "123456"));
    }

    @Test public void failedEarlyLaunchCannotSupplyAUsablePort() throws Exception {
        link = new MeshLink(target, FAKE, null, builder -> { throw new IOException("synthetic"); });
        AccountTrust trust = AccountTrust.resume(target.deviceId, "test", "sealed");
        CompletableFuture<Integer> port = new CompletableFuture<>();
        link.prepareTrusted(trust, GRANT).whenReady(port::complete);
        assertEquals(0, (int) port.get(3, TimeUnit.SECONDS));
        assertFalse(link.forwarding(target, 0));
    }

    @Test public void cancelsDuringProcessStartup() throws Exception {
        CountDownLatch starting = new CountDownLatch(1), resume = new CountDownLatch(1);
        link = new MeshLink(target, FAKE, null, builder -> {
            starting.countDown();
            try { assertTrue(resume.await(4, TimeUnit.SECONDS)); }
            catch (InterruptedException e) { throw new IOException(e); }
            return child;
        });
        Future<Integer> startup = worker.submit(() -> link.start("pin", "123456"));
        assertTrue(starting.await(4, TimeUnit.SECONDS));
        link.close();
        resume.countDown();
        cancelled(startup);
    }

    private void cancelled(Future<Integer> startup) {
        ExecutionException failure = assertThrows(ExecutionException.class, () -> startup.get(2, TimeUnit.SECONDS));
        assertTrue(failure.getCause() instanceof InterruptedException);
        assertTrue(child.stopped);
    }

    private Future<Integer> localProbe(Pairing pairing, ServerSocket listener) throws Exception {
        listener.setSoTimeout(5000);
        CountDownLatch bound = new CountDownLatch(1);
        link = new MeshLink(pairing, FAKE, null, builder -> {
            listener.bind(new InetSocketAddress("127.0.0.1", localPort(builder, pairing)));
            bound.countDown();
            return child;
        });
        Future<Integer> startup = worker.submit(() -> link.start("pin", "123456"));
        assertTrue(bound.await(5, TimeUnit.SECONDS));
        return startup;
    }

    @Test public void waitsForTlsAndCancelsBlockedHandshake() throws Exception {
        try (ServerSocket local = new ServerSocket()) {
            Future<Integer> startup = localProbe(target, local);
            try (Socket peer = local.accept()) {
                peer.setSoTimeout(4000);
                assertEquals(22, peer.getInputStream().read()); // TLS ClientHello
                // UDP packets on the very same loopback port must neither
                // replace nor satisfy the independent TLS verification.
                InetSocketAddress endpoint = (InetSocketAddress) local.getLocalSocketAddress();
                try (DatagramSocket video = new DatagramSocket(endpoint);
                     DatagramSocket client = new DatagramSocket(new InetSocketAddress("127.0.0.1", 0))) {
                    byte[] bytes = {1, 2, 3};
                    client.send(new DatagramPacket(bytes, bytes.length, endpoint));
                    video.setSoTimeout(1000);
                    DatagramPacket packet = new DatagramPacket(new byte[bytes.length], bytes.length);
                    video.receive(packet);
                    assertArrayEquals(bytes, packet.getData());
                    assertEquals(client.getLocalSocketAddress(), packet.getSocketAddress());
                }
                assertFalse(startup.isDone());
                link.close();
                cancelled(startup);
            }
        }
    }

    @Test public void probeVerifiesComputerAndSendsNoApplicationBytes() throws Exception {
        probe(true, true);
    }

    @Test public void firstContactIsPreviewOnlyAndCannotOverrideAKnownPin() throws Exception {
        link = new MeshLink(target, FAKE, null, builder -> { throw new AssertionError(); });
        assertThrows(IllegalStateException.class, () -> link.preview("pin", "123456"));
        HeldCertificate cert = new HeldCertificate.Builder().commonName("PureView")
                .addSubjectAlternativeName(Pairing.MESH_SERVER).build();
        HandshakeCertificates credentials = new HandshakeCertificates.Builder().heldCertificate(cert).build();
        String pin = Base64.getUrlEncoder().withoutPadding().encodeToString(
                MessageDigest.getInstance("SHA-256").digest(cert.certificate().getPublicKey().getEncoded()));
        try (ServerSocket server = credentials.sslContext().getServerSocketFactory().createServerSocket()) {
            CountDownLatch ready = new CountDownLatch(1);
            DeviceCode code = DeviceCode.parse(target.deviceId, "");
            link = new MeshLink(code, FAKE, null, builder -> {
                server.bind(new InetSocketAddress("127.0.0.1", localPort(builder, target)));
                ready.countDown();
                return child;
            });
            assertThrows(IllegalStateException.class, () -> link.start("pin", "123456"));
            assertThrows(IllegalStateException.class, () -> link.openForwarder("pin", "123456"));
            Future<MeshLink.Preview> result = worker.submit(() -> link.preview("pin", "123456"));
            assertTrue(ready.await(4, TimeUnit.SECONDS));
            server.setSoTimeout(4000);
            try (SSLSocket socket = (SSLSocket)server.accept()) {
                socket.setSoTimeout(4000);
                assertThrows(IOException.class, socket::startHandshake);
            }
            MeshLink.Preview preview = result.get(4, TimeUnit.SECONDS);
            assertEquals(server.getLocalPort(), preview.localPort);
            assertEquals(pin, preview.candidatePin);
            assertFalse(child.stopped);
            link.close();
            assertTrue(child.stopped);
        }
    }

    @Test public void refusesDifferentPublicKeyOrAddress() throws Exception {
        probe(false, true);
        probe(true, false);
    }

    @Test public void onlyShortensRetriesForRefusedLoopbackSockets() {
        int[] delays = {50, 100, 200, 400, 400};
        for (int i = 0; i < delays.length; i++) {
            assertEquals(delays[i], MeshLink.retryDelay(new ConnectException(), i));
            assertEquals(400, MeshLink.retryDelay(new IOException(), i));
        }
    }

    private static final class Events implements RemoteSession.Listener {
        final CountDownLatch closed = new CountDownLatch(1);
        String reason;
        @Override public void onStatus(String text) {}
        @Override public void onAuthenticated() { fail("No authorization was granted"); }
        @Override public void onStream(org.json.JSONObject stream) {}
        @Override public void onVideo(byte[] data) {}
        @Override public void onClosed(String text) { reason = text; closed.countDown(); }
    }

    @Test public void pairedTlsCarriesUpgradeAndDoesNotRetryHttpFailure() throws Exception {
        paired(true, true, false);
    }

    @Test public void retriesAfterLocalListenerAcceptsButRouteStallsBeforeTls() throws Exception {
        paired(true, true, true);
    }

    @Test public void pairedWssFailsImmediatelyOnBadPinOrAddress() throws Exception {
        paired(false, true, false);
        paired(true, false, false);
    }

    private void paired(boolean pinOk, boolean addressOk, boolean stall) throws Exception {
        HeldCertificate cert = new HeldCertificate.Builder().commonName("Test")
                .addSubjectAlternativeName(addressOk ? target.host : "127.0.0.1").build();
        HandshakeCertificates credentials = new HandshakeCertificates.Builder().heldCertificate(cert).build();
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(cert.certificate().getPublicKey().getEncoded());
        String pin = Base64.getUrlEncoder().withoutPadding().encodeToString(digest);
        Pairing pc = pinOk ? Pairing.parse(MESH.replace(PairingTest.DIGEST, pin)) : target;
        child.stopped = false;
        Events events = new Events();
        try (ServerSocket server = credentials.sslContext().getServerSocketFactory().createServerSocket()) {
            link = new MeshLink(pc, FAKE, null, builder -> {
                server.bind(new InetSocketAddress("127.0.0.1", localPort(builder, pc)));
                return child;
            });
            int port = link.openForwarder("pin", "123456");
            assertTrue(link.forwarding(pc, port));
            assertThrows(IllegalArgumentException.class, () -> new RemoteSession(pc, events, port - 1, link));
            server.setSoTimeout(5000);
            try (RemoteSession session = new RemoteSession(pc, events, port, link)) {
                session.connect("pin", "123456");
                // The first socket can sit in EasyTier before the route is ready.
                try (Socket waiting = stall ? server.accept() : null;
                     SSLSocket peer = (SSLSocket) server.accept()) {
                    peer.setSoTimeout(4000);
                    try {
                        peer.startHandshake();
                        BufferedReader request = new BufferedReader(new InputStreamReader(
                                peer.getInputStream(), StandardCharsets.US_ASCII));
                        if (pinOk && addressOk) {
                            assertEquals("GET /ws HTTP/1.1", request.readLine());
                            boolean host = false;
                            String header;
                            while (!(header = request.readLine()).isEmpty()) {
                                if (header.equalsIgnoreCase("Host: " + pc.host + ":" + pc.port)) host = true;
                            }
                            assertTrue(host);
                            peer.getOutputStream().write(("HTTP/1.1 403 Forbidden\r\n"
                                    + "Content-Length: 0\r\n\r\n").getBytes(StandardCharsets.US_ASCII));
                            peer.getOutputStream().flush();
                        } else {
                            assertNull(request.readLine());
                        }
                    } catch (IOException rejected) {
                        if (pinOk && addressOk) throw rejected;
                    }
                }
                assertTrue(events.closed.await(3, TimeUnit.SECONDS));
                assertEquals(!pinOk || !addressOk, events.reason.contains("证书"));
            } finally {
                link.close();
            }
            assertFalse(link.forwarding(pc, port));
        }
    }

    private void probe(boolean pinOk, boolean addressOk) throws Exception {
        HeldCertificate cert = new HeldCertificate.Builder().commonName("Test")
                .addSubjectAlternativeName(addressOk ? target.host : "127.0.0.1").build();
        HandshakeCertificates credentials = new HandshakeCertificates.Builder().heldCertificate(cert).build();
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(cert.certificate().getPublicKey().getEncoded());
        String pin = Base64.getUrlEncoder().withoutPadding().encodeToString(digest);
        Pairing pc = pinOk ? Pairing.parse(MESH.replace(PairingTest.DIGEST, pin)) : target;
        child.stopped = false;
        try (ServerSocket listener = credentials.sslContext().getServerSocketFactory().createServerSocket()) {
            Future<Integer> startup = localProbe(pc, listener);
            try (SSLSocket peer = (SSLSocket) listener.accept()) {
                assertEquals(InetAddress.getByName("127.0.0.1"), peer.getInetAddress());
                peer.setSoTimeout(4000);
                try {
                    peer.startHandshake();
                    assertEquals(-1, peer.getInputStream().read());
                } catch (IOException rejected) {
                    if (pinOk && addressOk) throw rejected;
                }
            }
            if (pinOk && addressOk) {
                assertEquals(Integer.valueOf(listener.getLocalPort()), startup.get(4, TimeUnit.SECONDS));
                assertFalse(child.stopped);
                assertThrows(IllegalStateException.class, () -> link.start("pin", "123456"));
                link.close();
            } else {
                ExecutionException ex = assertThrows(ExecutionException.class, () -> startup.get(4, TimeUnit.SECONDS));
                assertTrue(ex.getCause() instanceof SSLPeerUnverifiedException);
            }
            assertTrue(child.stopped);
        }
    }

    @Test public void preconnectSendsOnlyHelloAndHandsOffOneAlreadyRunningProcess() throws Exception {
        try (DatagramSocket listener = new DatagramSocket(null); ServerSocket tcp = new ServerSocket()) {
            String secret = GRANT.substring(64);
            link = new MeshLink(target, FAKE, null, builder -> {
                int port = localPort(builder, target);
                assertEquals(secret, builder.environment().get("ET_NETWORK_SECRET"));
                assertFalse(builder.environment().toString().contains(GRANT.substring(0, 64)));
                assertFalse(builder.command().contains(secret));
                listener.bind(new InetSocketAddress("127.0.0.1", port));
                tcp.bind(listener.getLocalSocketAddress());
                return child;
            });
            CompletableFuture<Boolean> ready = new CompletableFuture<>();
            MeshLink.Opening opening = link.preconnect(new AccountTrust.Route(target, secret), ready::complete);
            CompletableFuture<Integer> port = new CompletableFuture<>();
            opening.whenReady(port::complete);
            assertTrue(port.get(3, TimeUnit.SECONDS) > 0);
            listener.setSoTimeout(2500);
            DatagramPacket request = new DatagramPacket(new byte[100], 100);
            for (int i = 0; i < 2; i++) {
                listener.receive(request);
                assertEquals(3, request.getLength());
                assertArrayEquals(new byte[]{'P', 'V', 5}, java.util.Arrays.copyOf(request.getData(), 3));
                assertFalse(ready.isDone());
                listener.send(new DatagramPacket(new byte[]{'P', 'V', (byte) 0x87, 0}, 4-i,
                        request.getSocketAddress()));
            }
            assertTrue(ready.get(3, TimeUnit.SECONDS));
            tcp.setSoTimeout(100);
            assertThrows(java.net.SocketTimeoutException.class, tcp::accept);
            assertNull(opening.claim(Pairing.mesh("12340000", target.port, target.pin)));
            assertNull(opening.claim(Pairing.mesh(target.deviceId, target.port + 1, target.pin)));
            assertNull(opening.claim(Pairing.mesh(target.deviceId, target.port, "B" + "A".repeat(42))));
            assertSame(target, opening.claim(Pairing.parse(MESH)));
            assertNull(opening.claim(target));
            assertTrue(opening.link().forwarding(opening.pairing(), port.get()));
            opening.link().close();
            assertTrue(child.stopped);
        }
    }

    @Test public void userCanAdoptInFlightForwarderBeforeProcessLaunchReturns() throws Exception {
        CountDownLatch running = new CountDownLatch(1), allow = new CountDownLatch(1);
        link = new MeshLink(target, FAKE, null, builder -> {
            running.countDown();
            try { assertTrue(allow.await(3, TimeUnit.SECONDS)); }
            catch (InterruptedException interrupted) { throw new IOException(interrupted); }
            return child;
        });
        CompletableFuture<Boolean> ready = new CompletableFuture<>();
        MeshLink.Opening opening = link.preconnect(new AccountTrust.Route(target, GRANT.substring(64)), ready::complete);
        assertTrue(running.await(3, TimeUnit.SECONDS));
        assertSame(target, opening.claim(Pairing.parse(MESH)));
        allow.countDown();
        CompletableFuture<Integer> port = new CompletableFuture<>();
        opening.whenReady(port::complete);
        assertTrue(link.forwarding(target, port.get(3, TimeUnit.SECONDS)));
        assertFalse(ready.isDone());
    }

    @Test public void discardedOrExitedSpeculationCannotBeAdopted() throws Exception {
        for (boolean cancelled : new boolean[]{true, false}) {
            child.stopped = false;
            link = new MeshLink(target, FAKE, null, builder -> child);
            MeshLink.Opening opening = link.preconnect(new AccountTrust.Route(target, GRANT.substring(64)), ok -> {});
            CompletableFuture<Integer> port = new CompletableFuture<>();
            opening.whenReady(port::complete);
            assertTrue(port.get(3, TimeUnit.SECONDS) > 0);
            if (cancelled) link.close(); else child.destroy();
            assertNull(opening.claim(target));
            link.close();
        }
    }
}
