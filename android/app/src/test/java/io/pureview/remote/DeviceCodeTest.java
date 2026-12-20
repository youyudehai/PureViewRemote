package io.pureview.remote;

import org.junit.Test;
import static org.junit.Assert.*;

public final class DeviceCodeTest {
    @Test public void acceptsAWindowsDeviceIdOnly() {
        for (String text : new String[]{"12345678", " PV-12345678 ", "1234 5678", "1234-5678"}) {
            DeviceCode code = DeviceCode.parse(text, "");
            assertEquals("12345678", code.id);
            assertEquals(8443, code.port);
            assertNull(code.withKnownPin(null));
        }
        assertEquals(65535, DeviceCode.parse("12345678", " 65535 ").port);
        for (String bad : new String[]{null, "", "1234567", "123456789", "1234\n5678",
                "PV-12345678-123456", "12345678,192.168.1.1", "12345678:80", "1234abcD",
                "https://10.126.126.1", "12345678&mesh=1", "12345678 " + PairingTest.TOKEN}) {
            assertThrows(IllegalArgumentException.class, () -> DeviceCode.parse(bad, ""));
        }
        for (String port : new String[]{"0", "-1", "8443/abc", "001", "65536", "80,udp", "2147483648"}) {
            assertThrows(IllegalArgumentException.class, () -> DeviceCode.parse("12345678", port));
        }
    }

    @Test public void pastedTokenDoesNotAuthorizeOrContainAnEndpoint() {
        for (String s : new String[]{"PV-12345678-123456", "1234 5678-123456", "12345678:123456"}) {
            assertArrayEquals(new String[]{"12345678", "123456"}, DeviceCode.token(s));
        }
        assertArrayEquals(new String[]{"12345678","abcdEf0987654321"},
                DeviceCode.token("PV-12345678-abcdEf0987654321"));
        for (String s : new String[]{null, "12345678", "PV-12345678-", PairingTest.LINK,
                "text PV-12345678-123456", "PV-12345678-123456\nextra", "PV-12345678-123456#x"}) {
            assertNull(DeviceCode.token(s));
        }
    }

    @Test public void reusesOnlyTheFullPinFromTheMatchingKnownComputer() {
        Pairing lan = Pairing.parse(PairingTest.LINK);
        Pairing mesh = DeviceCode.parse("1234 5678", "9443").withKnownPin(lan);
        assertTrue(mesh.mesh);
        assertEquals(Pairing.MESH_SERVER, mesh.host);
        assertEquals(9443, mesh.port);
        assertEquals(lan.pin, mesh.pin);
        assertTrue(mesh.token.isEmpty());
        assertThrows(IllegalArgumentException.class, () -> DeviceCode.parse("87654321", "").withKnownPin(lan));
        for (String pin : new String[]{null, "", "1122 3344 5566 7788", lan.pin + "=", lan.pin + "&mesh=1"}) {
            assertThrows(IllegalArgumentException.class, () -> Pairing.mesh(lan.deviceId, 8443, pin));
        }
        assertThrows(IllegalArgumentException.class, () -> Pairing.mesh("null&mesh=1", 8443, lan.pin));
        assertThrows(IllegalArgumentException.class, () -> Pairing.mesh(lan.deviceId, 65536, lan.pin));
    }
}
