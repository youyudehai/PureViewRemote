package io.pureview.remote;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;
import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;
import org.bouncycastle.crypto.digests.SHA256Digest;
import org.bouncycastle.crypto.generators.HKDFBytesGenerator;
import org.bouncycastle.crypto.params.HKDFParameters;
import org.bouncycastle.math.ec.rfc7748.X25519;
import org.bouncycastle.util.encoders.Hex;

/** Single-use request to an opted-in host in the signed-in user's Graph app folder. */
final class AccountAccess {
    static final int TIMEOUT_MS = 45_000;
    static final String TIMEOUT = "电脑未及时响应。请更新两端，登录同一微软个人账号，并保持电脑的被控服务运行。";
    private static final String DISABLED = "无法确认电脑的同账号连接状态。请更新两端，登录同一微软个人账号，并检查电脑的被控服务。";
    private static final String INVALID = "电脑授权未通过验证，请核对设备和证书指纹后刷新列表。";

    interface Mailbox {
        AccountMailbox.Item read(String previousEtag) throws IOException;
        String write(String ask, String etag) throws IOException;
        default boolean replyBuffered() { return false; }
    }

    /** Only fixed messages may cross the UI boundary. Never display transport or crypto errors. */
    static final class Failure extends IOException {
        Failure(String message) { super(message); }
    }

    static final class Grant {
        final Pairing pc;
        final String seed, meshSecret;

        private Grant(Pairing pc, String seed, String meshSecret) {
            this.pc = pc;
            this.seed = seed;
            this.meshSecret = meshSecret;
        }
    }

    private AccountAccess() {}

    private static long remaining(BooleanSupplier current, long start) throws IOException {
        if (Thread.currentThread().isInterrupted() || !current.getAsBoolean()) throw new IOException();
        long left = TimeUnit.MILLISECONDS.toNanos(TIMEOUT_MS) - (System.nanoTime() - start);
        if (left <= 0) throw new Failure(TIMEOUT);
        return left;
    }

    // Keep polling gaps at most a second during the usual host response window.
    // Back off for slow hosts and keep the 45-second budget below 23 polls.
    static int replyDelayMs(int attempt) {
        return switch (attempt) {
            case 0 -> 500;
            case 1 -> 750;
            case 2, 3, 4 -> 1000;
            case 5 -> 1250;
            case 6 -> 1500;
            case 7 -> 2000;
            default -> 2500;
        };
    }

    static Grant request(Mailbox box, String did, Pairing known, Pairing cloud,
                         BooleanSupplier current) throws IOException, InterruptedException {
        long start = System.nanoTime();
        if (did == null || !did.matches("(?!PV)[A-Z0-9]{4,32}")
                || (known != null && !known.deviceId.equals(did)) || (cloud != null && !cloud.deviceId.equals(did))
                || (known != null && cloud != null && !known.pin.equals(cloud.pin))) throw new Failure(INVALID);
        remaining(current, start);
        AccountMailbox.Item item;
        try {
            item = box.read("");
        } catch (Failure safe) {
            throw safe;
        } catch (IOException absent) {
            throw new Failure(DISABLED);
        }
        if (item == null || item.etag == null || item.etag.isEmpty()) throw new Failure(DISABLED);
        String epoch = marker(item.text)[1];
        byte[] privateKey = new byte[32], publicKey = new byte[32];
        try {
            X25519.generatePrivateKey(new SecureRandom(), privateKey);
            X25519.generatePublicKey(privateKey, 0, publicKey, 0);
            String client = AuthProof.hex(publicKey, publicKey.length);
            String ask = "ask|" + epoch + "|" + client;
            remaining(current, start);
            String etag = box.write(ask, item.etag);
            if (etag == null || etag.isEmpty() || etag.equals(item.etag)) throw new Failure(INVALID);
            for (int attempt = 0; ; attempt++) {
                if (!box.replyBuffered()) {
                    long delay = TimeUnit.MILLISECONDS.toNanos(replyDelayMs(attempt));
                    TimeUnit.NANOSECONDS.sleep(Math.min(delay, remaining(current, start)));
                }
                remaining(current, start);
                AccountMailbox.Item reply = box.read(etag);
                remaining(current, start);
                if (reply == null) continue;
                if (reply.etag == null || reply.etag.isEmpty() || etag.equals(reply.etag)) throw new Failure(INVALID);
                etag = reply.etag;
                if (ask.equals(reply.text)) continue;
                Grant grant = open(reply.text, epoch, client, privateKey, did, known == null ? cloud : known);
                remaining(current, start);
                return grant;
            }
        } finally {
            Arrays.fill(privateKey, (byte)0);
        }
    }

    // Never create a mailbox or overwrite a disabled, unknown or malformed record.
    static String[] marker(String text) throws Failure {
        if (text == null || text.length() > 1024) throw new Failure(DISABLED);
        String[] parts = text.split("\\|", -1);
        if (parts.length >= 2 && parts[1].matches("[0-9a-f]{32}")) {
            if (parts.length == 2 && parts[0].equals("open")) return parts;
            if (parts.length == 3 && parts[0].equals("ask") && parts[2].matches("[0-9a-f]{64}")) return parts;
            if (parts.length == 6 && parts[0].equals("ok") && parts[2].matches("[0-9a-f]{64}")
                    && parts[3].matches("[0-9a-f]{64}") && parts[4].matches("[0-9a-f]{24}")
                    && parts[5].matches("[A-Za-z0-9_-]{22,768}")) {
                try {
                    byte[] value = Base64.getUrlDecoder().decode(parts[5]);
                    if (Base64.getUrlEncoder().withoutPadding().encodeToString(value).equals(parts[5])) return parts;
                } catch (IllegalArgumentException ignored) { }
            }
        }
        throw new Failure(DISABLED);
    }

    static Grant open(String text, String epoch, String client, byte[] privateKey, String did,
                      Pairing trusted) throws Failure {
        String[] parts = marker(text);
        if (!parts[0].equals("ok") || !parts[1].equals(epoch) || !parts[2].equals(client))
            throw new Failure("本次请求已失效或被替换，请刷新设备列表后重试。");
        byte[] shared = new byte[32], key = new byte[32], plain = null;
        try {
            if (!X25519.calculateAgreement(privateKey, 0, Hex.decodeStrict(parts[3]), 0, shared, 0))
                throw new Failure(INVALID);
            byte[] info = ("PureViewRemote/account/v1|" + epoch + "|" + client + "|" + parts[3])
                    .getBytes(StandardCharsets.UTF_8);
            HKDFBytesGenerator hkdf = new HKDFBytesGenerator(new SHA256Digest());
            hkdf.init(new HKDFParameters(shared, Hex.decodeStrict(epoch), info));
            hkdf.generateBytes(key, 0, key.length);
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, new SecretKeySpec(key, "AES"),
                    new GCMParameterSpec(128, Hex.decodeStrict(parts[4])));
            cipher.updateAAD(info);
            plain = cipher.doFinal(Base64.getUrlDecoder().decode(parts[5]));
            String[] fields = new String(plain, StandardCharsets.UTF_8).split("\\|", -1);
            if (fields.length != 3 || !fields[0].matches("[0-9a-f]{64}") || !fields[1].matches("[0-9a-f]{24}")
                    || !fields[2].equals(fields[2].trim())) throw new Failure(INVALID);
            Pairing pc = Pairing.parse(fields[2]);
            if (!pc.mesh || pc.port > 65534 || !pc.deviceId.equals(did)
                    || (trusted != null && !pc.pin.equals(trusted.pin)))
                throw new Failure(INVALID);
            return new Grant(pc, fields[0], fields[1]);
        } catch (GeneralSecurityException | IllegalArgumentException invalid) {
            throw new Failure(INVALID);
        } finally {
            Arrays.fill(shared, (byte)0);
            Arrays.fill(key, (byte)0);
            if (plain != null) Arrays.fill(plain, (byte)0);
        }
    }
}
