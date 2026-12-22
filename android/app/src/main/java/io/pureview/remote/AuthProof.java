package io.pureview.remote;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.Arrays;
import javax.crypto.Mac;
import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.PBEKeySpec;
import javax.crypto.spec.SecretKeySpec;
import org.bouncycastle.crypto.params.Ed25519PrivateKeyParameters;
import org.bouncycastle.crypto.signers.Ed25519Signer;
import org.json.JSONException;
import org.json.JSONObject;

/** One login attempt, never a persistent credential store. Mirrors access_keys.py. */
final class AuthProof implements AutoCloseable {
    private final String deviceId;
    private final String mode;
    private char[] secret;
    private String publicKey;
    private boolean started;
    private final AccountTrust trust;

    /** Internal transfer between the verified account grant and one foreground session.
     * Never accept a pasted token, a LAN target or an unpinned first-contact preview. */
    static boolean validAccount(Pairing target, String value) {
        return target != null && target.mesh && target.token.isEmpty()
                && Pairing.MESH_SERVER.equals(target.host)
                && value != null && value.matches("[0-9a-f]{88}");
    }

    AuthProof(Pairing target, String mode, String value) {
        this(target, mode, value, null);
    }

    AuthProof(Pairing target, String mode, String value, AccountTrust trust) {
        if (trust != null && (!"account".equals(mode) || target == null || !trust.deviceId.equals(target.deviceId)))
            throw new IllegalArgumentException("请重新验证账号。");
        this.trust = trust;
        if ("account".equals(mode)) {
            if (!validAccount(target, value)) {
                throw new IllegalArgumentException("本次账号授权无效，请刷新设备列表后重试。");
            }
        } else if ("token".equals(mode)) {
            if (target.token.isEmpty() || !target.token.equals(value)) {
                throw new IllegalArgumentException("请重新扫描电脑端的配对二维码。");
            }
        } else if ("pin".equals(mode)) {
            if (value != null) value = value.trim();
        } else if (!"password".equals(mode)) {
            throw new IllegalArgumentException("请选择连接方式。");
        }
        if (value == null || value.isEmpty() || value.length() > 256) {
            throw new IllegalArgumentException("请检查授权码或连接密码。");
        }
        this.deviceId = target.deviceId;
        this.mode = mode;
        // Only the signing seed is needed for WSS. Never retain the mesh secret here.
        this.secret = new char[isAccount() ? 64 : value.length()];
        value.getChars(0, secret.length, secret, 0);
    }

    boolean isAccount() { return mode.equals("account"); }
    boolean canRetryTrust(JSONObject msg) {
        return trust != null && trust.resuming() && "auth_fail".equals(msg.opt("type"))
                && "account_unavailable".equals(msg.opt("code"));
    }

    AccountTrust trustResult(JSONObject msg) {
        return trust != null && (trust.accepted(msg) || trust.rejected(msg)) ? trust : null;
    }
    boolean requiresProof() { return isAccount() || mode.equals("password"); }

    private JSONObject request() throws JSONException {
        return new JSONObject().put("type", "auth").put("mode", "webcodecs").put("mobile_video", 1)
                .put("mobile_cursor", 1).put("mobile_annex_b", true).put("mobile_recovery", 1)
                .put("mobile_compare", 1).put("files_v", 1)
                .put("client_name", "PureView Android").put("audio", false);
    }

    private JSONObject proofRequest() throws JSONException {
        JSONObject result = request().put("proof_mode", mode);
        if (isAccount()) result.put("public_key", publicKey);
        if (trust != null && !trust.resuming())
            result.put("trust_key", trust.publicKey).put("trust_sig", trust.signature);
        return result;
    }

    synchronized JSONObject initial() throws JSONException {
        if (started || secret == null) throw new IllegalStateException();
        started = true;
        if (isAccount()) {
            byte[] raw = accountSeed(secret);
            try {
                byte[] key = new Ed25519PrivateKeyParameters(raw, 0).generatePublicKey().getEncoded();
                publicKey = hex(key, key.length);
            } finally {
                Arrays.fill(raw, (byte)0);
            }
        }
        if (requiresProof()) return proofRequest();
        // An attended PIN or QR login uses the existing host approval policy.
        // Same-account trust credentials never apply to this path.
        try {
            return request().put(mode, new String(secret));
        } finally {
            close();
        }
    }

    JSONObject respond(JSONObject challenge) throws GeneralSecurityException, JSONException {
        char[] material;
        synchronized (this) {
            if (!started || secret == null || !requiresProof()) throw new IllegalStateException();
            material = secret;
            secret = null;
        }
        try {
            Object nonce = challenge.opt("nonce");
            if (!"auth_challenge".equals(challenge.opt("type"))
                    || !mode.equals(challenge.opt("proof_mode"))
                    || !deviceId.equals(challenge.opt("device_id"))
                    || (isAccount() && (challenge.has("pin") || challenge.has("token") || challenge.has("signature")))
                    || (isAccount() && challenge.has("public_key") && !publicKey.equals(challenge.opt("public_key")))
                    || !(nonce instanceof String) || !((String)nonce).matches("[0-9a-f]{64}")) {
                throw new GeneralSecurityException("设备验证请求无效");
            }
            String signature = sign(material, (String)nonce);
            return proofRequest().put("nonce", nonce).put("signature", signature);
        } finally {
            Arrays.fill(material, '\0');
        }
    }

    private static byte[] accountSeed(char[] checkedHex) {
        byte[] raw = new byte[32];
        for (int i = 0; i < raw.length; i++) {
            raw[i] = (byte)((Character.digit(checkedHex[2 * i], 16) << 4)
                    | Character.digit(checkedHex[2 * i + 1], 16));
        }
        return raw;
    }

    private static byte[] seed(char[] password, String id) throws GeneralSecurityException {
        byte[] salt = ("PureViewRemote/password/v1/" + id).getBytes(StandardCharsets.UTF_8);
        PBEKeySpec spec = new PBEKeySpec(password, salt, 600_000, 256);
        try {
            return SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(spec).getEncoded();
        } finally {
            spec.clearPassword();
        }
    }

    static String hex(byte[] data, int count) {
        StringBuilder out = new StringBuilder(count * 2);
        for (int i = 0; i < count; i++) {
            out.append(Character.forDigit((data[i] >>> 4) & 15, 16));
            out.append(Character.forDigit(data[i] & 15, 16));
        }
        return out.toString();
    }

    /** Join the configured mesh. The host still requires independent WSS authentication. */
    static String meshPin(String deviceId, String password) throws GeneralSecurityException {
        if (deviceId == null || !deviceId.matches("[A-Z0-9]{4,32}")
                || password == null || password.isEmpty() || password.length() > 256) {
            throw new GeneralSecurityException("请检查设备码和连接密码。");
        }
        char[] chars = password.toCharArray();
        byte[] material = null;
        try {
            material = seed(chars, deviceId);
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(material, "HmacSHA256"));
            byte[] result = mac.doFinal("PureViewRemote/mesh/v1".getBytes(StandardCharsets.UTF_8));
            try {
                return hex(result, 8);
            } finally {
                Arrays.fill(result, (byte)0);
            }
        } finally {
            Arrays.fill(chars, '\0');
            if (material != null) Arrays.fill(material, (byte)0);
        }
    }

    private String sign(char[] material, String nonce) throws GeneralSecurityException {
        byte[] seed = isAccount() ? accountSeed(material) : seed(material, deviceId);
        try {
            return signBytes(seed, "PureViewRemote/v1|" + mode + "|" + deviceId + "|" + nonce);
        } finally {
            Arrays.fill(seed, (byte)0);
        }
    }

    static String signBytes(byte[] seed, String text) {
        Ed25519Signer signer = new Ed25519Signer();
        signer.init(true, new Ed25519PrivateKeyParameters(seed, 0));
        byte[] message = text.getBytes(StandardCharsets.UTF_8);
        signer.update(message, 0, message.length);
        byte[] signature = signer.generateSignature();
        return hex(signature, signature.length);
    }

    @Override public synchronized void close() {
        if (secret != null) Arrays.fill(secret, '\0');
        secret = null;
    }
}
