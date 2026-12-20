package io.pureview.remote;

import static org.junit.Assert.*;
import org.junit.Test;

public class MicrosoftLoginTest {
    @Test public void applicationNumberOnly() {
        assertTrue(MicrosoftLogin.validClientId("20e99a03-5264-4c48-98cf-4808dec10822"));
        for (String invalid : new String[]{null, "", "user@example.org", "https://example.org",
                "20e99a03-5264-4c48-98cf-4808dec10822&scope=Files.ReadWrite.All"}) {
            assertFalse(MicrosoftLogin.validClientId(invalid));
        }
    }
    @Test public void noFullDriveWriteOrAccountProfileScope() {
        assertEquals("https://graph.microsoft.com/Files.Read", MicrosoftLogin.scope(false));
        assertEquals("https://graph.microsoft.com/Files.ReadWrite.AppFolder", MicrosoftLogin.scope(true));
    }
}
