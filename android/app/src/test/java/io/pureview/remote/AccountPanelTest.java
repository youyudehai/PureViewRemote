package io.pureview.remote;

import org.junit.Test;

import static io.pureview.remote.AccountPanel.Destination.*;
import static org.junit.Assert.*;

public class AccountPanelTest {
    @Test public void opensMicrosoftDirectlyOnlyForTheBundledAppFolderWithoutReplacingASession() {
        String bundled = "11111111-1111-4111-8111-111111111111";
        String custom = "22222222-2222-4222-8222-222222222222";
        assertTrue(AccountPanel.directLogin("", false, bundled, false));
        assertTrue(AccountPanel.directLogin(bundled, true, bundled, false));
        assertFalse(AccountPanel.directLogin(bundled, false, bundled, false));
        assertFalse(AccountPanel.directLogin(bundled, true, bundled, true));
        assertFalse(AccountPanel.directLogin(custom, true, bundled, false));
        assertFalse(AccountPanel.directLogin("", false, "", false));
    }

    @Test public void offersManualEntryForEightAsciiDigitsOnly() {
        assertEquals(CODE, AccountPanel.destination("01234567", null, null));
        for (String id : new String[]{null, "PV12345678", "1234567", "123456789", "8765 4321",
                "ABCD12EF", "１２３４５６７８"}) {
            assertEquals(PAIR, AccountPanel.destination(id, null, null));
        }
    }

    @Test public void neverFallsBackToDeviceCodeOnCertificateConflict() {
        Pairing saved = Pairing.parse(PairingTest.LINK);
        Pairing changed = Pairing.parse(PairingTest.LINK.replace(PairingTest.DIGEST,
                "B" + PairingTest.DIGEST.substring(1)));
        String id = saved.deviceId;
        assertEquals(PAIRED, AccountPanel.destination(id, saved, null));
        assertEquals(PAIRED, AccountPanel.destination(id, null, saved));
        assertEquals(PAIRED, AccountPanel.destination(id, saved, saved));
        assertEquals(CONFLICT, AccountPanel.destination(id, saved, changed));
    }
}
