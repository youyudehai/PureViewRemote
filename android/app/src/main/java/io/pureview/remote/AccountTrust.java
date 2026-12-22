package io.pureview.remote;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import javax.crypto.Cipher;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;
import org.bouncycastle.crypto.params.Ed25519PrivateKeyParameters;
import org.bouncycastle.util.encoders.Hex;
import org.json.JSONObject;

/** A single pinned account handshake. Only the public enrollment and an opaque
 * Keystore ciphertext can outlive the worker preparing a first connection. */
final class AccountTrust {
    final String deviceId, version, sealed;
    final String publicKey, signature;

    private AccountTrust(String id, String version, String sealed, String publicKey, String signature) {
        this.deviceId = id;
        this.version = version;
        this.sealed = sealed;
        this.publicKey = publicKey;
        this.signature = signature;
    }

    // AppAuth preserves the original random authorization request state through
    // token refresh, but generates a new one on every interactive account switch.
    private static byte[] binding(String client, String state, String did) throws GeneralSecurityException {
        if (!MicrosoftLogin.validClientId(client) || state == null || state.isEmpty()
                || did == null || !did.matches("(?!PV)[A-Z0-9]{4,32}")) throw new GeneralSecurityException();
        return ("PureViewRemote/android-trust/v1|" + client + "|" + state + "|" + did)
                .getBytes(StandardCharsets.UTF_8);
    }

    static AccountTrust prepare(AccountAccess.Grant grant, String client, String state, String version,
                                SecretKey key) throws GeneralSecurityException {
        Pairing pc = grant.pc;
        String did = pc.deviceId;
        if (!AuthProof.validAccount(pc, grant.seed + grant.meshSecret)) throw new GeneralSecurityException();
        byte[] seed = new byte[32];
        byte[] once = Hex.decodeStrict(grant.seed);
        byte[] plain = null;
        try {
            new SecureRandom().nextBytes(seed);
            byte[] pub = new Ed25519PrivateKeyParameters(seed, 0).generatePublicKey().getEncoded();
            String trustKey = AuthProof.hex(pub, pub.length);
            String proof = AuthProof.signBytes(once, "PureViewRemote/trust/v1|" + did + "|" + trustKey);

            // Never persist the single-use seed, Microsoft credentials or a QR token here.
            byte[] route = (grant.meshSecret + "|" + pc.port + "|" + pc.pin).getBytes(StandardCharsets.US_ASCII);
            plain = Arrays.copyOf(seed, seed.length + route.length);
            System.arraycopy(route, 0, plain, seed.length, route.length);
            Arrays.fill(route, (byte) 0);
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.ENCRYPT_MODE, key);
            cipher.updateAAD(binding(client, state, did));
            String blob = Base64.getEncoder().encodeToString(cipher.getIV()) + "."
                    + Base64.getEncoder().encodeToString(cipher.doFinal(plain));
            return new AccountTrust(did, version, blob, trustKey, proof);
        } finally {
            Arrays.fill(once, (byte) 0);
            Arrays.fill(seed, (byte) 0);
            if (plain != null) Arrays.fill(plain, (byte) 0);
        }
    }

    static AccountTrust resume(String id, String version, String sealed) {
        return new AccountTrust(id, version, sealed, null, null);
    }

    boolean resuming() { return publicKey == null; }

    // A speculative route never materializes the signing seed as a String.
    static final class Route {
        final Pairing pc;
        final String secret;

        Route(Pairing pc, String secret) {
            this.pc = pc;
            this.secret = secret;
        }
    }

    private interface Reader<T> {
        T read(Pairing pc, String meshSecret, byte[] plain);
    }

    Route route(String client, String state, SecretKey key, Pairing known, Pairing cloud)
            throws GeneralSecurityException, AccountAccess.Failure {
        return unseal(client, state, key, known, cloud, (pc, secret, plain) -> new Route(pc, secret));
    }

    AccountAccess.Grant open(String client, String state, SecretKey key, Pairing known, Pairing cloud)
            throws GeneralSecurityException, AccountAccess.Failure {
        return unseal(client, state, key, known, cloud,
                (pc, secret, plain) -> new AccountAccess.Grant(pc, AuthProof.hex(plain, 32), secret));
    }

    private <T> T unseal(String client, String state, SecretKey key, Pairing known, Pairing cloud,
                         Reader<T> reader) throws GeneralSecurityException, AccountAccess.Failure {
        if (!resuming() || sealed == null || sealed.length() > 256) throw new GeneralSecurityException();
        String[] parts = sealed.split("\\.", -1);
        if (parts.length != 2) throw new GeneralSecurityException();
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(128, Base64.getDecoder().decode(parts[0])));
        cipher.updateAAD(binding(client, state, deviceId));
        byte[] plain = cipher.doFinal(Base64.getDecoder().decode(parts[1]));
        try {
            if (plain.length < 32) throw new GeneralSecurityException();
            String[] fields = new String(plain, 32, plain.length - 32, StandardCharsets.US_ASCII).split("\\|", -1);
            if (fields.length != 3 || !fields[0].matches("[0-9a-f]{24}")) throw new GeneralSecurityException();
            Pairing pc = Pairing.mesh(deviceId, Integer.parseInt(fields[1]), fields[2]);
            if (pc.port > 65534 || !matches(pc, known) || !matches(pc, cloud))
                throw new AccountAccess.Failure("电脑证书或设备信息已变更。请先核对电脑身份，再重新配对。");
            return reader.read(pc, fields[0], plain);
        } finally {
            Arrays.fill(plain, (byte) 0);
        }
    }

    private static boolean matches(Pairing pc, Pairing other) {
        return other == null || (pc.deviceId.equals(other.deviceId) && pc.pin.equals(other.pin));
    }

    boolean accepted(JSONObject msg) {
        return !resuming() && "auth_ok".equals(msg.opt("type")) && Boolean.TRUE.equals(msg.opt("account_trust"));
    }

    boolean rejected(JSONObject msg) {
        return resuming() && "auth_fail".equals(msg.opt("type")) && "invalid_credentials".equals(msg.opt("code"));
    }
}
