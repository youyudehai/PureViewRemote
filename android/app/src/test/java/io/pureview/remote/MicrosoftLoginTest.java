package io.pureview.remote;

import static org.junit.Assert.*;
import java.util.Set;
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

    @Test public void newProfilesUseAppFolderAndUpgradesKeepTheOriginalDirectory() {
        String prior = "11111111-1111-4111-8111-111111111111";
        assertTrue(MicrosoftLogin.preferredAppFolder(null, false));
        assertTrue(MicrosoftLogin.preferredAppFolder("", false));
        assertTrue(MicrosoftLogin.preferredAppFolder(prior, true));
        assertFalse(MicrosoftLogin.preferredAppFolder(prior, false));
    }

    @Test public void acceptsTheOriginalProfileWithQualifiedShortOrOmittedScopes() {
        String id = "11111111-1111-4111-8111-111111111111";
        for (boolean app : new boolean[]{true, false}) {
            String permission = MicrosoftLogin.scope(app);
            Set<String> requested = Set.of(permission, "offline_access");
            assertTrue(MicrosoftLogin.matchesGrant(id, app, id, id, requested, Set.of(permission)));
            assertTrue(MicrosoftLogin.matchesGrant(id, app, id, id, requested,
                    Set.of(app ? "Files.ReadWrite.AppFolder" : "Files.Read")));
            assertTrue(MicrosoftLogin.matchesGrant(id, app, id, id, requested, null));
        }
    }

    @Test public void rejectsTokensBoundToAnotherClientOrDirectory() {
        String id = "11111111-1111-4111-8111-111111111111";
        String other = "22222222-2222-4222-8222-222222222222";
        Set<String> requested = Set.of(MicrosoftLogin.scope(true), "offline_access");
        assertFalse(MicrosoftLogin.matchesGrant(id, true, other, id, requested, null));
        assertFalse(MicrosoftLogin.matchesGrant(id, true, id, other, requested, null));
        assertFalse(MicrosoftLogin.matchesGrant(id, false, id, id, requested, null));
        assertFalse(MicrosoftLogin.matchesGrant(id, true, id, id, requested, Set.of("Files.Read")));
        assertFalse(MicrosoftLogin.matchesGrant(id, true, id, id, null, null));
        assertFalse(MicrosoftLogin.matchesGrant(id, true, id, id, requested, Set.of("Files.ReadWrite.All")));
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
