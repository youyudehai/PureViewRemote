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
    private boolean started;

    AuthProof(Pairing target, String mode, String value) {
        if ("token".equals(mode)) {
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
        this.secret = value.toCharArray();
    }

    boolean requiresProof() { return mode.equals("password"); }

    private JSONObject request() throws JSONException {
        return new JSONObject().put("type", "auth").put("mode", "webcodecs").put("mobile_video", 1)
                .put("client_name", "PureView Android").put("audio", false);
    }

    synchronized JSONObject initial() throws JSONException {
        if (started || secret == null) throw new IllegalStateException();
        started = true;
        if (requiresProof()) return request().put("proof_mode", "password");
        // An attended PIN or QR login uses the existing host approval policy.
        // There is no durable Android device identity to offer for long-term trust.
        try {
            return request().put(mode, new String(secret));
        } finally {
            close();
        }
    }

    JSONObject respond(JSONObject challenge) throws GeneralSecurityException, JSONException {
        char[] password;
        synchronized (this) {
            if (!started || secret == null || !requiresProof()) throw new IllegalStateException();
            password = secret;
            secret = null;
        }
        try {
            Object nonce = challenge.opt("nonce");
            if (!"auth_challenge".equals(challenge.opt("type"))
                    || !"password".equals(challenge.opt("proof_mode"))
                    || !deviceId.equals(challenge.opt("device_id"))
                    || !(nonce instanceof String) || !((String)nonce).matches("[0-9a-f]{64}")) {
                throw new GeneralSecurityException("设备验证请求无效");
            }
            String signature = sign(password, deviceId, (String)nonce);
            return request().put("proof_mode", "password").put("nonce", nonce).put("signature", signature);
        } finally {
            Arrays.fill(password, '\0');
        }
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

    private static String sign(char[] password, String id, String nonce) throws GeneralSecurityException {
        byte[] seed = seed(password, id);
        try {
            Ed25519Signer signer = new Ed25519Signer();
            signer.init(true, new Ed25519PrivateKeyParameters(seed, 0));
            byte[] message = ("PureViewRemote/v1|password|" + id + "|" + nonce)
                    .getBytes(StandardCharsets.UTF_8);
            signer.update(message, 0, message.length);
            byte[] signature = signer.generateSignature();
            return hex(signature, signature.length);
        } finally {
            Arrays.fill(seed, (byte)0);
        }
    }

    @Override public synchronized void close() {
        if (secret != null) Arrays.fill(secret, '\0');
        secret = null;
    }
}
