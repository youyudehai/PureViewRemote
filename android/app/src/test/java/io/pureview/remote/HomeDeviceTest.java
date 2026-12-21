package io.pureview.remote;

import org.junit.Test;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import static org.junit.Assert.*;

public class HomeDeviceTest {
    private static final String PIN = "A".repeat(43);
    private static final String ID = "01234567";

    private static List<DeviceList.Device> synced() throws Exception {
        String writer = "a".repeat(32);
        String list = "{\"schema\":\"PureViewRemote/account-directory\",\"version\":1,\"writer\":\""
                + writer + "\",\"records\":{\"" + ID + "\":{\"seq\":2,\"label\":\"书房电脑\"},"
                + "\"87654321\":{\"seq\":1,\"label\":\"办公电脑\"}}}";
        String link = "https://10.126.126.1:8443/#pvpin=" + PIN + "&did=" + ID + "&mesh=1";
        return DeviceList.merge(Map.of("pva1-" + writer + ".pvlist", list.getBytes(StandardCharsets.UTF_8),
                "pvm1-" + ID + ".pvlink", link.getBytes(StandardCharsets.UTF_8)));
    }

    @Test public void labelsAndRowsPrioritizeSyncedDevicesOnceThenKeepRecentOrder() throws Exception {
        RecentPairings recent = new RecentPairings("", "");
        for (String id : List.of("33333333", ID, "44444444")) recent.remember(Pairing.mesh(id, 8443, PIN));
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
                + "#pvpin=" + PIN + "&did=" + ID));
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
        recent.remember(Pairing.mesh(ID, 8443, "B" + PIN.substring(1)));
        List<HomeDevice> rows = HomeDevice.rows(synced(), recent, true);
        assertEquals(2, rows.size());
        assertTrue(rows.get(0).conflict);
        assertFalse(rows.get(0).account);
        assertFalse(rows.get(1).conflict);
    }

    @Test public void groupEightAsciiDigitsOnlyAndPreserveLeadingZeroes() {
        assertEquals("0123 4567", HomeDevice.displayId(ID));
        for (String id : List.of("ABCD1234", "123456789", "四五六七八九十百")) {
            assertEquals(id, HomeDevice.displayId(id));
        }
    }
}
