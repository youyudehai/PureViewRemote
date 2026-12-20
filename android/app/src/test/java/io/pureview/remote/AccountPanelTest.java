package io.pureview.remote;

import org.junit.Test;

import static io.pureview.remote.AccountPanel.Destination.*;
import static org.junit.Assert.*;

public class AccountPanelTest {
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
