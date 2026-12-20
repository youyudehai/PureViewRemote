package io.pureview.remote;

import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

public final class RecentPairingsTest {
    private static final String PIN = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
    private static final String TOKEN = "0123456789abcdef01234567";
    private static final String LAN = "https://192.168.1.20:8443/#pvpin=" + PIN + "&did=PC01";
    private static final String SCANNED = LAN.replace("#", "?pair=" + TOKEN + "#");
    private static final String MESH = "https://10.126.126.1:8443/#pvpin=" + PIN + "&did=PC02&mesh=1";

    @Test public void migratesOnlyWhenNoNewStorageExistsAndStripsOldTokens() {
        for (String missing : new String[]{null, ""}) {
            RecentPairings history = new RecentPairings(missing, SCANNED);
            assertEquals(1, history.all().size());
            assertEquals("", history.known("PC01").token);
            assertEquals(PIN, history.known("PC01").pin);
            assertTrue(history.encode().contains(LAN));
            assertFalse(history.encode().contains(TOKEN));
            assertFalse(history.encode().contains("?"));
            assertNull(new RecentPairings(history.encode(), MESH).known("PC02"));
        }
        assertTrue(new RecentPairings(null, null).all().isEmpty());
        assertTrue(new RecentPairings("", "broken").all().isEmpty());
        assertTrue(new RecentPairings("broken", LAN).all().isEmpty());
        assertTrue(new RecentPairings(" ", LAN).all().isEmpty());
    }

    @Test public void recentFirstWithAnImmutableSnapshotAndNoSessionToken() {
        RecentPairings history = new RecentPairings(null, null);
        Pairing original = Pairing.parse(SCANNED);
        history.remember(original);
        List<Pairing> snapshot = history.all();
        history.remember(Pairing.parse(MESH));
        assertEquals(1, snapshot.size());
        assertThrows(UnsupportedOperationException.class, snapshot::clear);
        assertEquals(TOKEN, original.token);
        assertEquals("", snapshot.get(0).token);
        assertEquals("PC02", history.all().get(0).deviceId);
        assertEquals("PC01", history.all().get(1).deviceId);
        assertFalse(history.encode().contains(TOKEN));
        RecentPairings loaded = new RecentPairings(history.encode(), null);
        assertEquals(history.encode(), loaded.encode());
        assertTrue(loaded.known("PC02").mesh);
        assertFalse(loaded.known("PC01").mesh);
        assertEquals("", loaded.known("PC01").token);
        assertNull(loaded.known(null));
        assertNull(loaded.known("missing"));
    }

    @Test public void rePairingReplacesOldAddressFingerprintAndConnectionMode() {
        RecentPairings history = new RecentPairings(null, MESH);
        history.remember(Pairing.parse(LAN));
        String changed = SCANNED.replace("PC01", "PC02").replace(PIN, "B" + PIN.substring(1))
                .replace("192.168.1.20:8443", "172.16.3.12:9443");
        history.remember(Pairing.parse(changed));
        assertEquals(2, history.all().size());
        assertEquals("PC02", history.all().get(0).deviceId);
        Pairing saved = new RecentPairings(history.encode(), null).known("PC02");
        assertFalse(saved.mesh);
        assertEquals("172.16.3.12", saved.host);
        assertEquals(9443, saved.port);
        assertEquals("B" + PIN.substring(1), saved.pin);
        assertEquals("", saved.token);
        assertFalse(history.encode().contains(TOKEN));
    }

    @Test public void forgottenRecordsDoNotReturnFromTheLegacyPreference() {
        RecentPairings history = new RecentPairings(null, LAN);
        history.remember(Pairing.parse(MESH));
        history.forget("PC01");
        history.forget("PC01");
        assertNull(history.known("PC01"));
        assertEquals(1, history.all().size());
        assertNotNull(history.known("PC02"));
        history.forget("PC02");
        String empty = history.encode();
        assertFalse(empty.isEmpty());
        assertTrue(new RecentPairings(empty, LAN).all().isEmpty());
        assertFalse(empty.contains(PIN));
    }

    @Test public void corruptedRowsAreIsolatedAndNewestValidDuplicateWins() {
        String bad = LAN + "&password=sensitive";
        String stored = "v1\n" + bad + "\n" + SCANNED + "\n" + new String(new char[20_000])
                + "\n" + LAN.replace("PC01", "PC03").replace("192.168.1.20", "8.8.8.8")
                + "\n" + LAN.replace("8443", "9999") + "\r\n" + MESH;
        RecentPairings history = new RecentPairings(stored, LAN.replace("PC01", "PC04"));
        assertEquals(2, history.all().size());
        assertEquals(8443, history.known("PC01").port);
        assertEquals("", history.known("PC01").token);
        assertEquals("PC02", history.all().get(1).deviceId);
        assertFalse(history.encode().contains("sensitive"));
        assertFalse(history.encode().contains(TOKEN));
        assertFalse(history.encode().contains("9999"));
    }

    @Test public void boundsBothNewEntriesAndRestoredHistoryByUniqueDevice() {
        RecentPairings history = new RecentPairings(null, null);
        StringBuilder rows = new StringBuilder("v1\ninvalid\n");
        for (int i = 0; i < 40; i++) {
            String link = LAN.replace("PC01", "PC" + (1000 + i));
            history.remember(Pairing.parse(link));
            rows.append(link).append('\n').append(link).append('\n');
        }
        assertEquals(32, history.all().size());
        assertEquals("PC1039", history.all().get(0).deviceId);
        assertEquals("PC1008", history.all().get(31).deviceId);
        history.remember(history.known("PC1008"));
        assertEquals("PC1008", history.all().get(0).deviceId);
        assertEquals(32, history.all().size());
        RecentPairings loaded = new RecentPairings(rows.toString(), null);
        assertEquals(32, loaded.all().size());
        assertEquals("PC1000", loaded.all().get(0).deviceId);
        assertEquals("PC1031", loaded.all().get(31).deviceId);
        assertNull(loaded.known("PC1032"));
    }
}
