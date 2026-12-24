package io.pureview.remote;

import java.io.IOException;
import java.util.HashSet;
import java.util.Set;
import org.junit.Test;
import static org.junit.Assert.*;

public final class AccountAccessTest {
    private static final String DID = "12345678";
    private static final String EPOCH = "0123456789abcdef0123456789abcdef";
    private static final String CLIENT = "8f40c5adb68f25624ae5b214ea767a6ec94d829d3d7b5e1ad1ba6f3e2138285f";
    private static final String HOST = "358072d6365880d1aeea329adf9121383851ed21a28e3b75e965d0d2cd166254";
    private static final String PIN = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
    private static final String CHANGED = "B" + PIN.substring(1);
    private static final String ASK = "ask|" + EPOCH + "|" + CLIENT;

    // Windows account_access._cipher with synthetic X25519 inputs 00..1f and 20..3f.
    private static final String REPLY = "ok|" + EPOCH + "|" + CLIENT + "|" + HOST + "|000102030405060708090a0b|"
            + "h8GvEMxyAncFGTaCtD4AIfdQ59XvCtV7iga0ttERwX98-yI4f9GaLF-6J1IbBMIXiULttuAXS3u6RRbW2yTmCGDWvi6Y7Wm4"
            + "M8yFS0iYU-XPgTx6pOwO3NtZoMzVIYyWaOM6kmAzYhfiWQUom46RzxWrGYirIh1fe7UYamMH3NeczUuXCYADKJJ-6zJf7X1"
            + "G9Oi3XPKRyJC26SzkoEvaQxtPx5MaD0oD_1kd1beRqrJL16AyzV-bxC_reM5lC8mSWjFN_GDtJI4P0w";

    private static byte[] clientKey() {
        byte[] key = new byte[32];
        for (int i = 0; i < key.length; i++) key[i] = (byte)i;
        return key;
    }

    @Test public void acceptsWindowsGrantForSelectedPcOnly() throws Exception {
        AccountAccess.Grant grant = AccountAccess.open(REPLY, EPOCH, CLIENT, clientKey(), DID,
                Pairing.mesh(DID, 8443, PIN));
        assertEquals(DID, grant.pc.deviceId);
        assertEquals(8443, grant.pc.port);
        assertTrue(grant.pc.mesh);
        assertEquals(PIN, grant.pc.pin);
        assertEquals("ab".repeat(32), grant.seed);
        assertEquals("cd".repeat(12), grant.meshSecret);
        assertFalse(grant.toString().contains(grant.seed));
        assertFalse(grant.toString().contains(grant.meshSecret));
        assertThrows(AccountAccess.Failure.class, () ->
                AccountAccess.open(REPLY, EPOCH, CLIENT, clientKey(), "12345679", null));
        assertThrows(AccountAccess.Failure.class, () ->
                AccountAccess.open(REPLY, EPOCH, CLIENT, clientKey(), DID, Pairing.mesh(DID, 8443, CHANGED)));
    }

    @Test public void rejectsStaleAndUnauthenticatedResponsesWithoutLeakingContents() {
        for (String reply : new String[]{ASK, "open|" + EPOCH, REPLY.replace(EPOCH, "a" + EPOCH.substring(1)),
                REPLY.replace(CLIENT, HOST), REPLY.replace(HOST, CLIENT), REPLY.replace(HOST, "0".repeat(64)),
                REPLY.replace("00010203", "01010203"), REPLY.replace("h8Gv", "x8Gv"), REPLY + "=", REPLY + "\n"}) {
            Exception error = assertThrows(AccountAccess.Failure.class, () ->
                    AccountAccess.open(reply, EPOCH, CLIENT, clientKey(), DID, null));
            assertFalse(error.getMessage().contains(EPOCH));
            assertFalse(error.getMessage().contains(CLIENT));
            assertFalse(error.getMessage().contains("h8Gv"));
        }
    }

    private static final class Box implements AccountAccess.Mailbox {
        final String marker;
        int reads, writes;
        String sent;

        Box(String marker) { this.marker = marker; }

        @Override public AccountMailbox.Item read(String etag) throws IOException {
            assertEquals("", etag);
            reads++;
            if (marker == null) throw new IOException("sensitive transport detail");
            return new AccountMailbox.Item(marker, "source");
        }

        @Override public String write(String text, String etag) {
            assertEquals("source", etag);
            writes++;
            sent = text;
            return "submitted";
        }
    }

    @Test public void neverCreatesOrOverwritesUnknownOrDisabledFiles() {
        for (String marker : new String[]{null, "", "off|" + EPOCH, "open|" + EPOCH.toUpperCase(),
                "open|" + EPOCH + "\n", ASK + "|extra", REPLY + "=", REPLY + " ", "ok|" + EPOCH}) {
            Box box = new Box(marker);
            Exception error = assertThrows(AccountAccess.Failure.class, () ->
                    AccountAccess.request(box, DID, null, null, () -> true));
            assertEquals(1, box.reads);
            assertEquals(0, box.writes);
            assertFalse(error.getMessage().contains("sensitive"));
        }
    }

    @Test public void missingHostAndTimeoutExplainDefaultAccountAccess() {
        Box box = new Box(null);
        AccountAccess.Failure missing = assertThrows(AccountAccess.Failure.class, () ->
                AccountAccess.request(box, DID, null, null, () -> true));
        for (String message : new String[]{missing.getMessage(), AccountAccess.TIMEOUT}) {
            assertFalse(message.contains("更新两端"));
            assertTrue(message.contains("同一微软个人账号"));
            assertTrue(message.contains("被控服务"));
            assertFalse(message.contains("开启同账号"));
        }
        assertEquals(0, box.writes);
    }

    @Test public void eachRetryWritesOnlyAFreshPublicRequestAndStopsOnDismissal() {
        Set<String> requests = new HashSet<>();
        for (String marker : new String[]{"open|" + EPOCH, ASK, REPLY}) {
            Box box = new Box(marker);
            assertThrows(IOException.class, () ->
                    AccountAccess.request(box, DID, null, null, () -> box.writes == 0));
            assertEquals(1, box.reads);
            assertEquals(1, box.writes);
            assertTrue(box.sent.matches("ask\\|" + EPOCH + "\\|[0-9a-f]{64}"));
            assertNotEquals(ASK, box.sent);
            assertTrue(requests.add(box.sent));
        }
    }

    @Test public void changedAccountOrConflictingPinStopsBeforeSending() {
        Box box = new Box("open|" + EPOCH);
        assertThrows(IOException.class, () -> AccountAccess.request(box, DID, null, null, () -> false));
        assertThrows(IOException.class, () -> AccountAccess.request(box, DID,
                Pairing.mesh(DID, 8443, PIN), Pairing.mesh(DID, 8443, CHANGED), () -> true));
        assertEquals(0, box.reads);
        assertThrows(IOException.class, () ->
                AccountAccess.request(box, DID, null, null, () -> box.reads == 0));
        assertEquals(1, box.reads);
        assertEquals(0, box.writes);
    }

    @Test public void fastInitialReplyChecksStayWithinFortyFiveSecondPollBudget() {
        int elapsed = 0, checks = 0;
        while (elapsed < AccountAccess.TIMEOUT_MS) {
            int delay = AccountAccess.replyDelayMs(checks);
            assertTrue(delay >= 500 && delay <= 2500);
            elapsed += delay;
            if (elapsed >= AccountAccess.TIMEOUT_MS) break;
            checks++;
        }
        for (int i = 0; i < 5; i++) assertTrue(AccountAccess.replyDelayMs(i) <= 1000);
        assertEquals(500, AccountAccess.replyDelayMs(0));
        assertEquals(2500, AccountAccess.replyDelayMs(8));
        assertTrue(checks <= AccountAccess.TIMEOUT_MS / 2000);
    }
}
