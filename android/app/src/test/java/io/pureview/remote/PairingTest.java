package io.pureview.remote;

import org.junit.Test;
import static org.junit.Assert.*;

public final class PairingTest {
    static final String DIGEST = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
    static final String TOKEN = "0123456789abcdef01234567";
    static final String SECURITY = "#pvpin=" + DIGEST + "&did=12345678";
    static final String LINK = "https://192.168.1.20:8443/?pair=" + TOKEN + SECURITY;

    @Test public void acceptsWindowsPrivateHostAndMeshFormats() {
        Pairing p = Pairing.parse(LINK);
        assertEquals("192.168.1.20", p.host);
        assertEquals(8443, p.port);
        assertEquals(DIGEST, p.pin);
        assertFalse(p.mesh);
        assertTrue(Pairing.parse("https://10.126.126.1:8443/" + SECURITY + "&mesh=1").mesh);
        assertThrows(IllegalArgumentException.class, () -> Pairing.parse(LINK + "&mesh=1"));
        assertThrows(IllegalArgumentException.class, () -> Pairing.parse(
                "https://10.126.126.2:8443/" + SECURITY + "&mesh=1"));
        assertThrows(IllegalArgumentException.class, () -> Pairing.parse(
                LINK.replace("192.168.1.20", "10.126.126.1") + "&mesh=1"));
        assertEquals(TOKEN, p.token);
        assertEquals("12345678", p.deviceId);
        assertFalse(p.toString().contains(TOKEN));
        assertEquals("", Pairing.parse("https://10.126.126.1:8443/" + SECURITY).token);
        assertEquals(4567, Pairing.parse("https://172.31.42.1:4567/" + SECURITY).port);
    }

    @Test public void rejectsMissingOrAmbiguousPinAndSecrets() {
        for (String bad : new String[]{null, "", LINK.substring(0, LINK.indexOf('#')),
                LINK.replace(DIGEST, DIGEST + "="), LINK.replace("A&did=", "B&did="),
                LINK.replace("did=", "did=1&did="), LINK.replace("pvpin=", "pin="),
                LINK.replace("12345678", "x"), LINK.replace(TOKEN, TOKEN + "c"),
                LINK.replace(TOKEN, TOKEN + "&token=" + TOKEN), LINK + "&other=untrusted"}) {
            IllegalArgumentException e = assertThrows(IllegalArgumentException.class, () -> Pairing.parse(bad));
            assertFalse(e.getMessage().contains(TOKEN));
        }
    }

    @Test public void rejectsNonPrivateOrNonCanonicalEndpoints() {
        for (String host : new String[]{"8.8.8.8", "127.0.0.1", "0.0.0.0", "169.254.169.254", "host.local",
                "192.168.0.999", "10.0.00.4", "192.168.1.2@10.0.0.1", "[::1]", "10.0.0.1/other",
                "172.15.1.1", "172.32.1.1", "192.169.0.1", "123", "192.168.1.3:443#ignored"}) {
            assertThrows(IllegalArgumentException.class, () -> Pairing.parse(LINK.replace("192.168.1.20", host)));
        }
        for (String bad : new String[]{LINK.replace("https:", "http:"), LINK.replace(":8443", ""),
                LINK.replace("8443", "0"), LINK.replace("8443", "65536"), LINK.replace("8443", "00080")}) {
            assertThrows(IllegalArgumentException.class, () -> Pairing.parse(bad));
        }
    }
}
