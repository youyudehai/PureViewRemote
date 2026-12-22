package io.pureview.remote;

import java.security.GeneralSecurityException;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

public final class AuthProofTest {
    private static final String PASSWORD = "Windows✓示例🎧!!9";
    private static final String NONCE = "abababababababababababababababababababababababababababababababab";
    private final Pairing target = Pairing.parse(PairingTest.LINK);

    static void assertSameFields(JSONObject first, JSONObject second) throws org.json.JSONException {
        assertEquals(first.length(), second.length());
        java.util.Iterator<String> names = first.keys();
        while (names.hasNext()) {
            String name = names.next();
            assertEquals(first.get(name), second.get(name));
        }
    }

    private JSONObject challenge() throws org.json.JSONException {
        return new JSONObject().put("type", "auth_challenge").put("device_id", target.deviceId)
                .put("proof_mode", "password").put("nonce", NONCE);
    }

    @Test public void signsOnceUsingWindowsUtf8PasswordVector() throws Exception {
        AuthProof proof = new AuthProof(target, "password", PASSWORD);
        JSONObject initial = proof.initial();
        assertEquals("password", initial.getString("proof_mode"));
        assertFalse(initial.has("public_key") || initial.has("token") || initial.has("pin"));
        JSONObject answer = proof.respond(challenge());
        assertEquals(NONCE, answer.remove("nonce"));
        // access_keys.sign_challenge(password_key(...), "password", device_id, nonce).
        assertEquals("610d567d819a3f87cd97486969305c35ed86aa9647fc2aa4ad36b7b36b87772e"
                   + "ec3b9a133b67caa2df991a8445b3a7f7bee8764e491f7e96435cffbb0392910d",
                   answer.remove("signature"));
        AuthProofTest.assertSameFields(initial, answer);
        assertFalse(initial.toString().contains(PASSWORD));
        assertThrows(IllegalStateException.class, () -> proof.respond(challenge()));
    }

    @Test public void derivesIndependentWindowsMeshVector() throws Exception {
        assertEquals("0ee672f1d693606c", AuthProof.meshPin(target.deviceId, PASSWORD));
        assertEquals("fbbb33ceb8b95a95", AuthProof.meshPin(target.deviceId, "LocalTest-Z9!"));
        assertThrows(GeneralSecurityException.class, () -> AuthProof.meshPin("bad", PASSWORD));
    }

    @Test public void rejectsUnboundChallengeAndMissingSecrets() throws Exception {
        for (JSONObject msg : new JSONObject[]{challenge().put("device_id", "99991234"),
                challenge().put("device_id", 12345678), challenge().put("nonce", "00"),
                challenge().put("type", "auth_ok"), challenge().put("proof_mode", "device")}) {
            AuthProof proof = new AuthProof(target, "password", PASSWORD);
            proof.initial();
            assertThrows(GeneralSecurityException.class, () -> proof.respond(msg));
            assertThrows(IllegalStateException.class, () -> proof.respond(challenge()));
        }
        assertThrows(IllegalArgumentException.class, () -> new AuthProof(target, "password", ""));
        assertThrows(IllegalArgumentException.class, () -> new AuthProof(target, "token", "other"));
        assertThrows(IllegalArgumentException.class, () -> new AuthProof(target, "unknown", PASSWORD));
    }

    @Test public void pinOrTokenOnlyUsesSelectedCredential() throws Exception {
        for (String mode : new String[]{"pin", "token"}) {
            String secret = mode.equals("pin") ? "code-001" : target.token;
            AuthProof proof = new AuthProof(target, mode, secret);
            JSONObject auth = proof.initial();
            assertEquals("webcodecs", auth.getString("mode"));
            assertFalse(auth.getBoolean("audio"));
            assertEquals(secret, auth.getString(mode));
            assertFalse(auth.has("proof_mode"));
            assertFalse(auth.has(mode.equals("pin") ? "token" : "pin"));
            assertThrows(IllegalStateException.class, proof::initial);
            assertThrows(IllegalStateException.class, () -> proof.respond(challenge()));
        }
    }
}
