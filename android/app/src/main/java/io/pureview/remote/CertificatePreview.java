package io.pureview.remote;

import java.io.IOException;
import java.net.InetAddress;
import java.net.Socket;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Collection;
import java.util.List;
import javax.net.ssl.KeyManager;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLPeerUnverifiedException;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/** Read a candidate SPKI for comparison with the PC. This connection never authenticates the peer. */
final class CertificatePreview {
    private static final String SERVER_AUTH = "1.3.6.1.5.5.7.3.1";
    private static final Base64.Encoder URL = Base64.getUrlEncoder().withoutPadding();
    private static final String HEX = "0123456789ABCDEF";

    private CertificatePreview() {}

    /** Consume the connected local forwarder socket. Only a new, pinned WSS connection may sign in. */
    static String probe(Socket connected, int targetPort) throws IOException {
        if (connected == null || connected.isClosed() || !connected.isConnected())
            throw new IOException("本机转发连接未就绪。");
        InetAddress peer = connected.getInetAddress();
        if (connected instanceof SSLSocket || targetPort < 1 || targetPort > 65535
                || peer == null || !"127.0.0.1".equals(peer.getHostAddress())
                || !connected.getLocalAddress().isLoopbackAddress())
            throw new SSLPeerUnverifiedException("请使用内置组网的本机转发。");

        PreviewTrust preview = new PreviewTrust();
        try {
            // A fresh context prevents session resumption, and an empty key
            // manager array precludes sending client credentials.
            SSLContext context = SSLContext.getInstance("TLS");
            context.init(new KeyManager[0], new TrustManager[]{preview}, null);
            int timeout = connected.getSoTimeout();
            try (SSLSocket tls = (SSLSocket)context.getSocketFactory()
                    .createSocket(connected, Pairing.MESH_SERVER, targetPort, true)) {
                // Match the host's minimum version without enabling protocols
                // disabled by the phone's TLS provider.
                List<String> protocols = new ArrayList<>();
                for (String protocol : tls.getEnabledProtocols()) {
                    if ("TLSv1.2".equals(protocol) || "TLSv1.3".equals(protocol)) protocols.add(protocol);
                }
                if (protocols.isEmpty()) throw new IOException("设备不支持所需的 TLS 版本。");
                tls.setEnabledProtocols(protocols.toArray(new String[0]));
                tls.setSoTimeout(timeout > 0 ? Math.min(timeout, 2200) : 2200);
                tls.startHandshake();
            }
        } catch (IOException | GeneralSecurityException | RuntimeException failure) {
            // Conscrypt and JSSE wrap a trust rejection differently. Only this
            // invocation's trust callback can produce a valid candidate.
            if (preview.pin != null) return preview.pin;
            if (preview.examined || certificateFailure(failure))
                throw new SSLPeerUnverifiedException("电脑证书无效，请检查系统时间和设备。");
            if (failure instanceof IOException) throw (IOException)failure;
            throw new IOException("暂时无法读取电脑证书。", failure);
        }
        // Never use a successful or resumed session as a source of trust.
        throw new SSLPeerUnverifiedException("未能安全读取电脑证书。");
    }

    private static boolean certificateFailure(Throwable cause) {
        // A malformed certificate can be rejected by the provider before the callback.
        for (int n = 0; n < 12 && cause != null; n++, cause = cause.getCause()) {
            if (cause instanceof CertificateException) return true;
        }
        return false;
    }

    private static final class PreviewTrust implements X509TrustManager {
        volatile boolean examined;
        volatile String pin;

        @Override public void checkServerTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            examined = true;
            pin = null;
            try {
                if (chain == null || chain.length != 1 || chain[0] == null) throw new CertificateException();
                X509Certificate leaf = chain[0];
                leaf.checkValidity();
                if (!leaf.getSubjectX500Principal().equals(leaf.getIssuerX500Principal())
                        || leaf.getBasicConstraints() >= 0 || leaf.hasUnsupportedCriticalExtension()
                        || !hasServerUsage(leaf) || !hasMeshAddress(leaf)) throw new CertificateException();
                leaf.verify(leaf.getPublicKey());
                byte[] digest = MessageDigest.getInstance("SHA-256").digest(leaf.getPublicKey().getEncoded());
                pin = URL.encodeToString(digest);
            } catch (GeneralSecurityException | RuntimeException invalid) {
                throw new CertificateException("Invalid preview certificate", invalid);
            }
            // Even a well-formed self-signed certificate is untrusted. The
            // user still needs to compare the code with the intended computer.
            throw new CertificateException("Preview only");
        }

        @Override public void checkClientTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            throw new CertificateException();
        }

        @Override public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
    }

    private static boolean hasServerUsage(X509Certificate leaf) throws CertificateException {
        boolean[] usage = leaf.getKeyUsage();
        if (usage != null && (usage.length == 0 || !usage[0] || (usage.length > 5 && usage[5]))) return false;
        List<String> purposes = leaf.getExtendedKeyUsage();
        return purposes == null || purposes.contains(SERVER_AUTH);
    }

    private static boolean hasMeshAddress(X509Certificate leaf) throws CertificateException {
        Collection<List<?>> names = leaf.getSubjectAlternativeNames();
        if (names == null) return false;
        for (List<?> entry : names) {
            if (entry.size() == 2 && Integer.valueOf(7).equals(entry.get(0))
                    && Pairing.MESH_SERVER.equals(entry.get(1))) return true;
        }
        return false;
    }

    /** Display the first 64 bits. The subsequent connection pins all 256 bits. */
    static String safetyCode(String canonicalBase64UrlPin) {
        if (canonicalBase64UrlPin == null || !canonicalBase64UrlPin.matches("[A-Za-z0-9_-]{43}"))
            throw new IllegalArgumentException("证书指纹无效。");
        byte[] digest = Base64.getUrlDecoder().decode(canonicalBase64UrlPin);
        if (digest.length != 32 || !URL.encodeToString(digest).equals(canonicalBase64UrlPin))
            throw new IllegalArgumentException("证书指纹无效。");
        StringBuilder code = new StringBuilder(19);
        for (int i = 0; i < 8; i++) {
            if (i != 0 && i % 2 == 0) code.append(' ');
            code.append(HEX.charAt((digest[i] >>> 4) & 15)).append(HEX.charAt(digest[i] & 15));
        }
        return code.toString();
    }
}
