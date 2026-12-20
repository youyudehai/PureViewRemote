package io.pureview.remote;

import java.io.IOException;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Proxy;
import java.net.ServerSocket;
import java.net.Socket;
import java.security.MessageDigest;
import java.security.cert.X509Certificate;
import java.util.Base64;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;
import javax.net.ssl.SSLPeerUnverifiedException;
import javax.net.ssl.SSLSocket;
import okhttp3.tls.HandshakeCertificates;
import okhttp3.tls.HeldCertificate;
import org.junit.Test;
import static org.junit.Assert.*;

public final class CertificatePreviewTest {
    private static InetAddress local() throws IOException {
        return InetAddress.getByAddress(new byte[]{127, 0, 0, 1});
    }

    private static HeldCertificate.Builder identity() {
        return new HeldCertificate.Builder().ecdsa256().commonName("PureView Remote")
                .addSubjectAlternativeName("localhost").addSubjectAlternativeName("127.0.0.1")
                .addSubjectAlternativeName(Pairing.MESH_SERVER);
    }

    private static String preview(HeldCertificate cert, X509Certificate... chain) throws Exception {
        HandshakeCertificates server = new HandshakeCertificates.Builder().heldCertificate(cert, chain).build();
        try (ServerSocket listener = server.sslContext().getServerSocketFactory().createServerSocket(0, 1, local());
             Socket forwarder = new Socket(Proxy.NO_PROXY)) {
            forwarder.connect(new InetSocketAddress(local(), listener.getLocalPort()), 1000);
            forwarder.setSoTimeout(2200);
            try (SSLSocket pc = (SSLSocket)listener.accept()) {
                pc.setSoTimeout(4000);
                FutureTask<Void> handshake = new FutureTask<>(() -> {
                    // The PC must never complete the handshake, even on a valid preview.
                    assertThrows(IOException.class, pc::startHandshake);
                    return null;
                });
                Thread worker = new Thread(handshake, "PreviewTest-PC");
                worker.setDaemon(true);
                worker.start();
                try {
                    return CertificatePreview.probe(forwarder, 8443);
                } finally {
                    handshake.get(5, TimeUnit.SECONDS);
                    assertTrue(forwarder.isClosed());
                }
            }
        }
    }

    @Test public void readsOnlyCandidateFromAbortedHandshake() throws Exception {
        HeldCertificate pc = identity().build();
        byte[] spki = pc.certificate().getPublicKey().getEncoded();
        String expected = Base64.getUrlEncoder().withoutPadding()
                .encodeToString(MessageDigest.getInstance("SHA-256").digest(spki));
        assertEquals(expected, preview(pc));
        assertNotEquals(expected, preview(identity().build()));
    }

    @Test public void commonNameAndForwarderAddressCannotReplaceMeshIpSan() {
        for (String alternative : new String[]{"127.0.0.1", "10.126.126.10", "localhost", null}) {
            HeldCertificate.Builder pc = new HeldCertificate.Builder().commonName(Pairing.MESH_SERVER);
            if (alternative != null) pc.addSubjectAlternativeName(alternative);
            HeldCertificate cert = pc.build();
            assertThrows(SSLPeerUnverifiedException.class, () -> preview(cert));
        }
    }

    @Test public void rejectsExpiredFutureAndCaCertificates() {
        long now = System.currentTimeMillis();
        for (HeldCertificate cert : new HeldCertificate[]{
                identity().validityInterval(now - 86400000, now - 3600000).build(),
                identity().validityInterval(now + 3600000, now + 86400000).build(),
                identity().certificateAuthority(0).build()}) {
            assertThrows(SSLPeerUnverifiedException.class, () -> preview(cert));
        }
    }

    @Test public void rejectsChainsAndSelfIssuedCertificateWithAnotherSigner() {
        HeldCertificate issuer = new HeldCertificate.Builder().commonName("PureView Remote")
                .certificateAuthority(1).build();
        HeldCertificate leaf = identity().signedBy(issuer).build();
        assertEquals(leaf.certificate().getIssuerX500Principal(), leaf.certificate().getSubjectX500Principal());
        assertThrows(SSLPeerUnverifiedException.class, () -> preview(leaf, issuer.certificate()));
        assertThrows(SSLPeerUnverifiedException.class, () -> preview(leaf));
    }

    @Test public void forwarderHangupBeforeCertificateRemainsRetryable() throws Exception {
        try (ServerSocket listener = new ServerSocket(0, 1, local());
             Socket forwarder = new Socket(Proxy.NO_PROXY)) {
            forwarder.connect(new InetSocketAddress(local(), listener.getLocalPort()), 1000);
            listener.accept().close();
            IOException absent = assertThrows(IOException.class, () -> CertificatePreview.probe(forwarder, 8443));
            assertFalse(absent instanceof SSLPeerUnverifiedException);
        }
    }

    @Test public void refusesOffDeviceSocketsBeforeWritingAnything() throws Exception {
        InetAddress other = InetAddress.getByAddress(new byte[]{(byte)192, 0, 2, 1});
        try (Socket disconnected = new Socket(Proxy.NO_PROXY);
             Socket foreign = new Socket(Proxy.NO_PROXY) {
                 @Override public boolean isConnected() { return true; }
                 @Override public InetAddress getInetAddress() { return other; }
             }) {
            assertThrows(IOException.class, () -> CertificatePreview.probe(disconnected, 8443));
            assertThrows(SSLPeerUnverifiedException.class, () -> CertificatePreview.probe(foreign, 8443));
        }
    }

    @Test public void codeIsGroupedUppercaseAndRequiresCanonicalFullDigest() {
        byte[] bytes = new byte[32];
        System.arraycopy(new byte[]{0, 31, -6, -69, -54, -2, -115, 4}, 0, bytes, 0, 8);
        String pin = Base64.getUrlEncoder().withoutPadding().encodeToString(bytes);
        assertEquals("001F FABB CAFE 8D04", CertificatePreview.safetyCode(pin));
        for (String bad : new String[]{null, "", " " + pin, pin + "=", pin.substring(0, 42),
                pin.substring(0, 42) + "B", pin.substring(0, 42) + "/", pin + "AA"}) {
            assertThrows(IllegalArgumentException.class, () -> CertificatePreview.safetyCode(bad));
        }
    }
}
