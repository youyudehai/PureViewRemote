package io.pureview.remote;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import org.bouncycastle.crypto.params.Ed25519PublicKeyParameters;
import org.bouncycastle.crypto.signers.Ed25519Signer;
import org.bouncycastle.util.encoders.Hex;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

/** Local vectors only, with a test AES key standing in for Android Keystore. */
public final class AccountTrustTest {
    private static final String CLIENT = "20e99a03-5264-4c48-98cf-4808dec10822";
    private static final String STATE = "synthetic-login";
    private static final String SEED = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";
    private static final String PUBLIC = "03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8";
    private static final String MESH = "abc1230123456789fedcba98";
    private static final Pairing PC = Pairing.mesh("12345678", 8844, PairingTest.DIGEST);
    private static final AccountAccess.Grant FIRST = new AccountAccess.Grant(PC, SEED, MESH);

    private static SecretKey key() throws GeneralSecurityException {
        KeyGenerator aes = KeyGenerator.getInstance("AES");
        aes.init(256);
        return aes.generateKey();
    }

    private static JSONObject challenge(String nonce) throws Exception {
        return new JSONObject().put("type", "auth_challenge").put("device_id", PC.deviceId)
                .put("proof_mode", "account").put("nonce", nonce);
    }

    private static void verifies(String publicKey, String text, String signature) {
        Ed25519Signer signer = new Ed25519Signer();
        signer.init(false, new Ed25519PublicKeyParameters(Hex.decodeStrict(publicKey), 0));
        byte[] payload = text.getBytes(StandardCharsets.US_ASCII);
        signer.update(payload, 0, payload.length);
        assertTrue(signer.verifySignature(Hex.decodeStrict(signature)));
    }

    @Test public void firstRequestAuthorizesSeparateLocalPublicKeyAndResumesWithFreshNonces() throws Exception {
        SecretKey key = key();
        AccountTrust first = AccountTrust.prepare(FIRST, CLIENT, STATE, "before", key);
        assertNotEquals(first.publicKey, AccountTrust.prepare(FIRST, CLIENT, STATE, "before", key).publicKey);
        assertNotEquals(PUBLIC, first.publicKey);
        assertFalse(first.sealed.contains(MESH) || first.sealed.contains(SEED) || first.sealed.contains(PC.pin));
        try (AuthProof auth = new AuthProof(PC, "account", SEED + MESH, first)) {
            JSONObject initial = auth.initial();
            assertEquals(PUBLIC, initial.getString("public_key"));
            assertEquals(first.publicKey, initial.getString("trust_key"));
            verifies(PUBLIC, "PureViewRemote/trust/v1|12345678|" + first.publicKey, initial.getString("trust_sig"));
            JSONObject signed = auth.respond(challenge("ab".repeat(32)));
            assertFalse(signed.toString().contains(SEED) || signed.toString().contains(MESH));
            signed.remove("signature");
            signed.remove("nonce");
            AuthProofTest.assertSameFields(initial, signed);
        }
        // Saving a refreshed access token rotates the token ciphertext IV but
        // preserves the original interactive login (STATE).
        AccountTrust next = AccountTrust.resume(PC.deviceId, "after", first.sealed);
        AccountAccess.Grant cached = next.open(CLIENT, STATE, key, PC, null);
        assertNotEquals(SEED, cached.seed);
        assertEquals(MESH, cached.meshSecret);
        assertEquals(PC.port, cached.pc.port);
        assertEquals(PC.pin, cached.pc.pin);
        for (String nonce : new String[]{"ab".repeat(32), "cd".repeat(32)}) {
            try (AuthProof auth = new AuthProof(cached.pc, "account", cached.seed + cached.meshSecret, next)) {
                JSONObject initial = auth.initial();
                assertEquals(first.publicKey, initial.getString("public_key"));
                assertFalse(initial.has("trust_key") || initial.has("trust_sig"));
                JSONObject signed = auth.respond(challenge(nonce));
                assertFalse(signed.toString().contains(cached.seed) || signed.toString().contains(MESH));
                verifies(first.publicKey, "PureViewRemote/v1|account|12345678|" + nonce, signed.getString("signature"));
                assertThrows(IllegalStateException.class, () -> auth.respond(challenge(nonce)));
            }
        }
    }

    @Test public void trustsOnlyHostBooleanAcknowledgementAndForgetsOnlyExplicitRejection() throws Exception {
        AccountTrust first = AccountTrust.prepare(FIRST, CLIENT, STATE, "v", key());
        AccountTrust next = AccountTrust.resume(PC.deviceId, "v", first.sealed);
        JSONObject ok = new JSONObject().put("type", "auth_ok");
        JSONObject fail = new JSONObject().put("type", "auth_fail");
        assertFalse(first.accepted(ok));
        assertFalse(first.accepted(ok.put("account_trust", "true")));
        assertTrue(first.accepted(ok.put("account_trust", true)));
        assertFalse(next.accepted(ok));
        assertFalse(next.rejected(fail));
        assertFalse(next.rejected(fail.put("code", "busy")));
        assertTrue(next.rejected(fail.put("code", "invalid_credentials")));
        assertFalse(first.rejected(fail));
        assertFalse(first.accepted(fail.put("account_trust", true)));
        assertFalse(next.rejected(ok.put("code", "invalid_credentials")));
        assertThrows(IllegalArgumentException.class, () -> new AuthProof(PC, "pin", "1234", first));
        assertThrows(IllegalArgumentException.class, () -> new AuthProof(PC, "password", "secret", next));
        assertThrows(IllegalArgumentException.class, () -> new AuthProof(
                Pairing.mesh("87654321", PC.port, PC.pin), "account", SEED + MESH, first));
        try (AuthProof older = new AuthProof(PC, "account", SEED + MESH)) {
            assertNull(older.trustResult(ok));
        }
    }

    @Test public void rejectsStaleAndUnavailableResponsesWithoutLosingAValidFastKey() throws Exception {
        SecretKey key = key();
        AccountTrust entry = AccountTrust.prepare(FIRST, CLIENT, STATE, "v", key);
        AccountTrust cached = AccountTrust.resume(PC.deviceId, "v", entry.sealed);
        AccountAccess.Grant granted = cached.open(CLIENT, STATE, key, PC, null);
        try (AuthProof auth = new AuthProof(PC, "account", granted.seed + granted.meshSecret, cached)) {
            auth.initial();
            JSONObject fail = new JSONObject().put("type", "auth_fail");
            assertNull(auth.trustResult(fail));
            assertFalse(auth.canRetryTrust(fail));
            assertNull(auth.trustResult(fail.put("code", "account_unavailable")));
            assertTrue(auth.canRetryTrust(fail));
            try (AuthProof fresh = new AuthProof(PC, "account", SEED + MESH, entry)) {
                assertFalse(fresh.canRetryTrust(fail));
            }
            assertNull(auth.trustResult(new JSONObject().put("type", "auth_ok").put("account_trust", true)));
            assertSame(cached, auth.trustResult(fail.put("code", "invalid_credentials")));
            assertFalse(auth.canRetryTrust(fail));
        }
    }

    @Test public void rejectsCrossLoginApplicationHostKeyAndTamperedRecords() throws Exception {
        SecretKey key = key();
        AccountTrust first = AccountTrust.prepare(FIRST, CLIENT, STATE, "v", key);
        AccountTrust cached = AccountTrust.resume(PC.deviceId, "v", first.sealed);
        assertThrows(GeneralSecurityException.class, () -> cached.open(CLIENT, STATE + "2", key, PC, PC));
        assertThrows(GeneralSecurityException.class, () -> cached.open(CLIENT, "", key, PC, PC));
        assertThrows(GeneralSecurityException.class, () -> cached.open(CLIENT, STATE, key(), PC, PC));
        assertThrows(GeneralSecurityException.class, () -> cached.open(CLIENT.replace('2', '3'), STATE, key, PC, PC));
        assertThrows(GeneralSecurityException.class, () -> AccountTrust.resume("87654321", "v", first.sealed)
                .open(CLIENT, STATE, key, null, null));
        String corrupt = (first.sealed.startsWith("A") ? "B" : "A") + first.sealed.substring(1);
        assertThrows(GeneralSecurityException.class, () -> AccountTrust.resume(PC.deviceId, "v", corrupt)
                .open(CLIENT, STATE, key, PC, PC));
        assertThrows(GeneralSecurityException.class, () -> first.open(CLIENT, STATE, key, PC, PC));
    }

    @Test public void failsClosedOnLocalOrSyncedPinMismatch() throws Exception {
        SecretKey key = key();
        String blob = AccountTrust.prepare(FIRST, CLIENT, STATE, "v", key).sealed;
        AccountTrust cached = AccountTrust.resume(PC.deviceId, "v", blob);
        Pairing changed = Pairing.mesh(PC.deviceId, PC.port, "B" + PC.pin.substring(1));
        assertThrows(AccountAccess.Failure.class, () -> cached.open(CLIENT, STATE, key, changed, PC));
        assertThrows(AccountAccess.Failure.class, () -> cached.open(CLIENT, STATE, key, PC, changed));
    }

    @Test public void preconnectUnlocksOnlyAnExistingPinnedRouteForTheSameLogin() throws Exception {
        SecretKey key = key();
        AccountTrust first = AccountTrust.prepare(FIRST, CLIENT, STATE, "v", key);
        assertThrows(GeneralSecurityException.class, () -> first.route(CLIENT, STATE, key, PC, null));
        AccountTrust trust = AccountTrust.resume(PC.deviceId, "v", first.sealed);
        AccountTrust.Route route = trust.route(CLIENT, STATE, key, PC, PC);
        assertEquals(PC.pin, route.pc.pin);
        assertEquals(PC.port, route.pc.port);
        assertEquals(MESH, route.secret);
        assertThrows(GeneralSecurityException.class, () -> trust.route(CLIENT, "different", key, PC, null));
        Pairing conflict = Pairing.mesh(PC.deviceId, PC.port, "B" + "A".repeat(42));
        assertThrows(AccountAccess.Failure.class, () -> trust.route(CLIENT, STATE, key, PC, conflict));
        assertThrows(AccountAccess.Failure.class, () -> trust.route(CLIENT, STATE, key, conflict, null));
        assertTrue(DevicePreconnect.same(trust, AccountTrust.resume(PC.deviceId, "v", first.sealed)));
        assertFalse(DevicePreconnect.same(trust, first));
        assertFalse(DevicePreconnect.same(trust, null));
        assertFalse(DevicePreconnect.same(trust, AccountTrust.resume(PC.deviceId, "new", first.sealed)));
        assertFalse(DevicePreconnect.same(trust, AccountTrust.resume(PC.deviceId, "v", "replaced")));
        assertFalse(DevicePreconnect.same(trust, AccountTrust.resume("87654321", "v", first.sealed)));
    }
}
