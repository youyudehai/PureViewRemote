package io.pureview.remote;

import static org.junit.Assert.*;
import org.junit.Test;

public class MicrosoftLoginTest {
    @Test public void applicationNumberOnly() {
        assertTrue(MicrosoftLogin.validClientId("20e99a03-5264-4c48-98cf-4808dec10822"));
        for (String invalid : new String[]{null, "", "user@example.org", "https://example.org",
                "00000000-0000-0000-0000-000000000000",
                "20e99a03-5264-4c48-98cf-4808dec10822&scope=Files.ReadWrite.All"}) {
            assertFalse(MicrosoftLogin.validClientId(invalid));
        }
    }

    @Test public void retainsThePreviouslyConfirmedPublicIdAcrossBuildChanges() {
        String saved = "11111111-1111-4111-8111-111111111111";
        String bundled = "22222222-2222-4222-8222-222222222222";
        assertEquals(saved, MicrosoftLogin.preferredClientId(saved, bundled));
        assertEquals(saved, MicrosoftLogin.preferredClientId(saved, ""));
        assertEquals(bundled, MicrosoftLogin.preferredClientId(null, bundled));
        assertEquals(bundled, MicrosoftLogin.preferredClientId("not-an-id", bundled));
        assertEquals("", MicrosoftLogin.preferredClientId("", ""));
        assertEquals("", MicrosoftLogin.preferredClientId("invalid", "invalid"));
    }

    @Test public void offersOnlyInteractiveMicrosoftPrompts() {
        assertEquals("login", MicrosoftLogin.Prompt.SIGN_IN.value);
        assertEquals("select_account", MicrosoftLogin.Prompt.CHOOSE.value);
        assertEquals(2, MicrosoftLogin.Prompt.values().length);
    }
    @Test public void noFullDriveWriteOrAccountProfileScope() {
        assertEquals("https://graph.microsoft.com/Files.Read", MicrosoftLogin.scope(false));
        assertEquals("https://graph.microsoft.com/Files.ReadWrite.AppFolder", MicrosoftLogin.scope(true));
    }
}
