package io.pureview.remote;

import org.junit.Test;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import static org.junit.Assert.*;
import static io.pureview.remote.HomeDevice.Method.*;

public class HomeDeviceTest {
    private static final String CERT_PIN = "A".repeat(43);
    private static final String ID = "01234567";

    private static List<DeviceList.Device> synced() throws Exception { return synced(8443); }

    private static List<DeviceList.Device> synced(int port) throws Exception {
        String writer = "a".repeat(32);
        String list = "{\"schema\":\"PureViewRemote/account-directory\",\"version\":1,\"writer\":\""
                + writer + "\",\"records\":{\"" + ID + "\":{\"seq\":2,\"label\":\"书房电脑\"},"
                + "\"87654321\":{\"seq\":1,\"label\":\"办公电脑\"}}}";
        String link = "https://10.126.126.1:" + port + "/#pvpin=" + CERT_PIN + "&did=" + ID + "&mesh=1";
        return DeviceList.merge(Map.of("pva1-" + writer + ".pvlist", list.getBytes(StandardCharsets.UTF_8),
                "pvm1-" + ID + ".pvlink", link.getBytes(StandardCharsets.UTF_8)));
    }

    @Test public void labelsAndRowsPrioritizeSyncedDevicesOnceThenKeepRecentOrder() throws Exception {
        RecentPairings recent = new RecentPairings("", "");
        for (String id : List.of("33333333", ID, "44444444")) recent.remember(Pairing.mesh(id, 8443, CERT_PIN));
        List<HomeDevice> rows = HomeDevice.rows(synced(), recent, true);
        assertEquals(4, rows.size());
        assertEquals("书房电脑", rows.get(0).name);
        assertTrue(rows.get(0).paired && rows.get(0).account);
        assertEquals("办公电脑", rows.get(1).name);
        assertTrue(rows.get(1).account);
        assertFalse(rows.get(1).paired);
        assertEquals("44444444", rows.get(2).id);
        assertEquals("33333333", rows.get(3).id);
        assertFalse(rows.get(2).account);
        assertNull(rows.get(2).synced);
    }

    @Test public void logoutDropsNamesAndCredentialsWithoutLosingManualPairings() throws Exception {
        RecentPairings recent = new RecentPairings("", "");
        recent.remember(Pairing.parse("https://192.168.0.4:8443/?pair=" + "b".repeat(24)
                + "#pvpin=" + CERT_PIN + "&did=" + ID));
        assertTrue(HomeDevice.rows(synced(), recent, true).get(0).account);
        List<HomeDevice> loggedOut = HomeDevice.rows(List.of(), recent, false);
        assertEquals(1, loggedOut.size());
        assertFalse(loggedOut.get(0).account);
        assertNull(loggedOut.get(0).synced);
        assertEquals("局域网电脑", loggedOut.get(0).name);
        assertTrue(recent.known(ID).token.isEmpty());
        assertFalse(recent.encode().contains("书房电脑"));
    }

    @Test public void fileSourcesAndPinConflictsNeverOfferSameAccountAccess() throws Exception {
        RecentPairings recent = new RecentPairings("", "");
        for (HomeDevice row : HomeDevice.rows(synced(), recent, false)) assertFalse(row.account);
        recent.remember(Pairing.mesh(ID, 8443, "B" + CERT_PIN.substring(1)));
        List<HomeDevice> rows = HomeDevice.rows(synced(), recent, true);
        assertEquals(2, rows.size());
        assertTrue(rows.get(0).conflict);
        assertFalse(rows.get(0).account);
        assertFalse(rows.get(1).conflict);
    }

    @Test public void appFolderKeepsBothManualMethodsIndependentOfAccountApproval() throws Exception {
        for (HomeDevice row : HomeDevice.rows(synced(), new RecentPairings("", ""), true)) {
            assertEquals(ACCOUNT, row.preferred());
            assertTrue(row.offers(ACCOUNT));
            assertTrue(row.offers(PASSWORD));
            assertTrue(row.offers(PIN));
            assertEquals("", row.suggestedPort());
        }
        assertEquals("password", PASSWORD.form());
        assertEquals("pin", PIN.form());
        assertThrows(IllegalStateException.class, ACCOUNT::form);
    }

    @Test public void unfamiliarPcsSuggestPortOnlyAndLocalPcsKeepBothMethods() throws Exception {
        RecentPairings recent = new RecentPairings("", "");
        HomeDevice cloud = HomeDevice.rows(synced(9443), recent, false).get(0);
        assertFalse(cloud.paired);
        assertFalse(cloud.offers(ACCOUNT));
        assertTrue(cloud.offers(PIN) && cloud.offers(PASSWORD));
        assertEquals("9443", cloud.suggestedPort());
        recent.remember(Pairing.mesh(ID, 8999, CERT_PIN));
        HomeDevice paired = HomeDevice.rows(synced(9443), recent, true).get(0);
        assertTrue(paired.paired);
        assertEquals("", paired.suggestedPort());
        assertEquals(ACCOUNT, paired.preferred());
        HomeDevice local = HomeDevice.rows(List.of(), recent, false).get(0);
        assertEquals(PASSWORD, local.preferred());
        assertTrue(local.offers(PIN) && local.offers(PASSWORD));
        assertFalse(local.offers(ACCOUNT));
    }

    @Test public void conflictingPinBlocksAllMethodsEvenAfterARefresh() throws Exception {
        RecentPairings recent = new RecentPairings("", "");
        recent.remember(Pairing.mesh(ID, 8443, "B" + CERT_PIN.substring(1)));
        HomeDevice row = HomeDevice.rows(synced(), recent, true).get(0);
        for (HomeDevice.Method mode : HomeDevice.Method.values()) assertFalse(row.offers(mode));
    }

    @Test public void groupEightAsciiDigitsOnlyAndPreserveLeadingZeroes() {
        assertEquals("0123 4567", HomeDevice.displayId(ID));
        for (String id : List.of("ABCD1234", "123456789", "四五六七八九十百")) {
            assertEquals(id, HomeDevice.displayId(id));
        }
    }

    @Test public void onlyMostRecentTrustedSyncedDeviceMayPreconnect() throws Exception {
        RecentPairings history = new RecentPairings("", "");
        assertNull(DevicePreconnect.recent(history, HomeDevice.rows(synced(), history, true), row -> true));
        for (String id : List.of(ID, "87654321", "33333333"))
            history.remember(Pairing.mesh(id, 8443, CERT_PIN));
        List<HomeDevice> rows = HomeDevice.rows(synced(), history, true);
        assertEquals("87654321", DevicePreconnect.recent(history, rows, row -> true).id);
        assertEquals(ID, DevicePreconnect.recent(history, rows, row -> ID.equals(row.id)).id);
        assertNull(DevicePreconnect.recent(history, rows, row -> false));
        assertNull(DevicePreconnect.recent(history, HomeDevice.rows(synced(), history, false), row -> true));
        history.remember(Pairing.mesh(ID, 8443, "B" + CERT_PIN.substring(1)));
        assertEquals("87654321", DevicePreconnect.recent(history, HomeDevice.rows(synced(), history, true),
                row -> true).id);
    }

    @Test public void mobileAndMeteredRequireExplicitOptIn() {
        assertTrue(DevicePreconnect.allowed(false, false, true));
        assertFalse(DevicePreconnect.allowed(false, true, true));
        assertFalse(DevicePreconnect.allowed(false, false, false));
        assertFalse(DevicePreconnect.allowed(false, true, false));
        assertTrue(DevicePreconnect.allowed(true, true, false));
        assertTrue(DevicePreconnect.allowed(true, false, false));
        assertEquals(30000, DevicePreconnect.WINDOW_MS);
    }
}
