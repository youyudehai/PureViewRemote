package io.pureview.remote;

import org.junit.Test;
import static org.junit.Assert.*;
import static io.pureview.remote.MobileQuality.Mode;
import static io.pureview.remote.SessionPreferences.Theme;

public class SessionPreferencesTest {
    @Test public void lookupIsPerComputerAndRejectsTokensOrEndpoints() {
        String key = SessionPreferences.qualityKey("12345678");
        assertNotNull(key);
        assertEquals(key, SessionPreferences.qualityKey("12345678"));
        assertNotEquals(key, SessionPreferences.qualityKey("12345679"));
        assertFalse(key.contains("12345678"));
        assertNull(SessionPreferences.qualityKey("12345678-ABCDE"));
        assertNull(SessionPreferences.qualityKey("192.168.0.1"));
        assertNull(SessionPreferences.qualityKey(null));
        assertNull(SessionPreferences.qualityKey(""));
    }

    @Test public void originalDefaultsDoNotRequestAnEncoderChange() {
        SessionPreferences defaults = SessionPreferences.DEFAULTS;
        assertEquals(Mode.ORIGINAL, defaults.quality);
        assertFalse(defaults.quality.needsPreset());
        assertTrue(defaults.trackpad);
        assertTrue(defaults.stats);
        assertTrue(defaults.awake);
    }

    @Test public void systemAndManualColorsAreIndependentFromPlayback() {
        for (boolean night : new boolean[]{true, false}) {
            assertEquals(!night, SessionPreferences.DEFAULTS.light(night));
            assertTrue(new SessionPreferences(Theme.LIGHT, Mode.SMART, true, false, false).light(night));
            assertFalse(new SessionPreferences(Theme.DARK, Mode.UHD, false, true, false).light(night));
        }
    }

    @Test public void resyncIsNeverAppliedAsAStartupPreset() {
        for (Mode mode : Mode.values()) {
            SessionPreferences p = new SessionPreferences(Theme.DARK, mode, false, false, false);
            assertEquals(mode == Mode.RESYNC ? Mode.ORIGINAL : mode, p.quality);
            assertEquals(mode != Mode.ORIGINAL && mode != Mode.RESYNC, p.quality.needsPreset());
        }
        assertFalse(Mode.RESYNC.needsPreset());
    }

    @Test public void defaultQualityPickerUsesSessionOrderWithoutResync() {
        assertArrayEquals(new Mode[]{Mode.ORIGINAL, Mode.SMART, Mode.OFFICE, Mode.ECONOMY,
                Mode.BALANCED, Mode.QHD, Mode.UHD, Mode.COMPATIBLE}, Mode.startupChoices());
        assertEquals("4K 办公高清", Mode.OFFICE.label);
        assertEquals("4K 办公高清 · HEVC / 60 FPS", Mode.OFFICE.title);
        assertEquals("重新同步画面", Mode.RESYNC.title);
    }
}
