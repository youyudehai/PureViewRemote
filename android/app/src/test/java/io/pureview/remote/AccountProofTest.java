package io.pureview.remote;

import java.io.File;
import java.io.IOException;
import java.security.GeneralSecurityException;
import java.util.concurrent.atomic.AtomicReference;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

/** Synthetic authorization only. Never runs EasyTier or contacts a computer. */
public final class AccountProofTest {
    // Python Ed25519PrivateKey.from_private_bytes(bytes(range(32))) test vector.
    private static final String SEED = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";
    private static final String PUBLIC = "03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8";
    private static final String MESH = "abc1230123456789fedcba98";
    private static final String NONCE = "ab".repeat(32);
    private static final Pairing PC = Pairing.mesh("12345678", 8443, PairingTest.DIGEST);
    private static final File FAKE = new File("test-only.so");

    private JSONObject challenge() throws Exception {
        return new JSONObject().put("type", "auth_challenge").put("device_id", PC.deviceId)
                .put("proof_mode", "account").put("nonce", NONCE);
    }

    @Test public void signsOnceWithAccountDomainAndMatchesPython() throws Exception {
        try (AuthProof auth = new AuthProof(PC, "account", SEED + MESH)) {
            assertTrue(auth.requiresProof());
            assertThrows(IllegalStateException.class, () -> auth.respond(challenge()));
            JSONObject first = auth.initial();
            assertEquals("account", first.getString("proof_mode"));
            assertEquals(PUBLIC, first.getString("public_key"));
            assertFalse(first.has("pin") || first.has("password") || first.has("token"));
            assertFalse(first.has("nonce") || first.has("signature"));
            assertFalse(first.toString().contains(SEED) || first.toString().contains(MESH));
            JSONObject signed = auth.respond(challenge());
            assertEquals(NONCE, signed.remove("nonce"));
            // access_keys.sign_challenge(key, 'account', '12345678', 'ab' * 32)
            assertEquals("fe9fdbf1957ae6bb418ccf1e71e9a811ffa86dc42f07f019298c351592d22cf4"
                    + "a7dab8e9c797dd74a06fbdf959b33363fbd309edfcbd8cb7cc73cfd2ea1b6a08",
                    signed.remove("signature"));
            assertEquals(first.toString(), signed.toString());
            assertThrows(IllegalStateException.class, () -> auth.respond(challenge()));
            assertThrows(IllegalStateException.class, auth::initial);
        }
    }

    @Test public void refusesModeChangesUnknownDevicesAndAdditionalSecrets() throws Exception {
        for (JSONObject msg : new JSONObject[]{challenge().put("proof_mode", "password"),
                challenge().put("proof_mode", "device"), challenge().put("device_id", "87654321"),
                challenge().put("nonce", "x".repeat(64)), challenge().put("nonce", "00"),
                challenge().put("pin", "fake"), challenge().put("token", "fake"),
                challenge().put("type", "auth_ok"), challenge().put("public_key", "0".repeat(64))}) {
            try (AuthProof auth = new AuthProof(PC, "account", SEED + MESH)) {
                auth.initial();
                assertThrows(GeneralSecurityException.class, () -> auth.respond(msg));
                assertThrows(IllegalStateException.class, () -> auth.respond(challenge()));
            }
        }
        AuthProof canceled = new AuthProof(PC, "account", SEED + MESH);
        canceled.initial();
        canceled.close();
        assertThrows(IllegalStateException.class, () -> canceled.respond(challenge()));
    }

    @Test public void requiresExactGrantEncodingAndPinnedMeshBeforeLaunch() {
        MeshLink.Launcher unexpected = p -> { throw new AssertionError("Unexpected process"); };
        for (String invalid : new String[]{null, "", SEED, MESH, SEED + MESH + "0",
                SEED + MESH.substring(1), SEED.toUpperCase(java.util.Locale.ROOT) + MESH,
                SEED + "Z".repeat(24), SEED + MESH + "\n"}) {
            assertThrows(IllegalArgumentException.class, () -> new AuthProof(PC, "account", invalid));
            try (MeshLink mesh = new MeshLink(PC, FAKE, null, unexpected)) {
                assertThrows(IllegalArgumentException.class, () -> mesh.start("account", invalid));
            }
        }
        assertThrows(IllegalArgumentException.class, () ->
                new AuthProof(Pairing.parse(PairingTest.LINK), "account", SEED + MESH));
        try (MeshLink discovery = new MeshLink(DeviceCode.parse(PC.deviceId, ""), FAKE, null, unexpected)) {
            assertThrows(IllegalArgumentException.class, () -> discovery.preview("account", SEED + MESH));
        }
    }

    @Test public void sendsOnlyPrederivedSecretToMeshAndCleansUpAfterLaunch() {
        AtomicReference<ProcessBuilder> seen = new AtomicReference<>();
        try (MeshLink mesh = new MeshLink(PC, FAKE, null, builder -> {
            assertEquals(MESH, builder.environment().get("ET_NETWORK_SECRET"));
            assertFalse(builder.environment().toString().contains(SEED));
            assertFalse(builder.command().toString().contains(SEED));
            assertFalse(builder.command().toString().contains(MESH));
            seen.set(builder);
            throw new IOException("ignored test output");
        })) {
            IOException error = assertThrows(IOException.class, () -> mesh.start("account", SEED + MESH));
            assertNull(error.getCause());
            assertFalse(seen.get().environment().containsKey("ET_NETWORK_SECRET"));
        }
    }
}
