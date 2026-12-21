package io.pureview.remote;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import org.junit.Test;
import static org.junit.Assert.*;

public final class AppProfileTest {
    @Test public void nicknamePreservesScriptsSpacesAndJoinedEmoji() {
        assertEquals("客厅 PureView", AppProfile.nickname("  客厅 PureView　"));
        assertEquals("小海 👩‍💻", AppProfile.nickname("小海 👩‍💻"));
        String twenty = "🎈".repeat(20);
        assertEquals(twenty, AppProfile.nickname(twenty));
        assertNull(AppProfile.nickname(twenty + "A"));
    }

    @Test public void rejectsBlankHiddenBrokenAndMultilineNames() {
        for (String name : new String[]{null, "", "  　", "\u200b", "\u200d", "\ufe0f", "\ud800",
                "a\n", "a\r名", "a\u2028b", "a\u2029b", "\u202eUser", "A\u2069"}) {
            assertNull(AppProfile.nickname(name));
        }
    }

    @Test public void streamingPickerChecksActualBytesRatherThanProviderLength() throws Exception {
        byte[] image = new byte[32769];
        image[image.length - 1] = 1;
        InputStream unknownLength = new ByteArrayInputStream(image) {
            @Override public int available() { return 0; }
        };
        assertArrayEquals(image, AppProfile.readImage(unknownLength, image.length));
        assertThrows(IOException.class, () ->
                AppProfile.readImage(new ByteArrayInputStream(image), image.length - 1));
        assertThrows(IOException.class, () -> AppProfile.readImage(new ByteArrayInputStream(new byte[0]), 16));
        assertThrows(IOException.class, () -> AppProfile.readImage(null, 16));
    }

    @Test public void decodeBoundsHoldForPortraitPanoramaAndLargeCameras() {
        assertEquals(1, AppProfile.sample(320, 240));
        assertEquals(1, AppProfile.sample(1536, 1536));
        assertEquals(2, AppProfile.sample(1537, 100));
        assertEquals(4, AppProfile.sample(4032, 3024));
        for (int side : new int[]{3073, 4096, 8192, 16384, 32768}) {
            int sample = AppProfile.sample(side, 1024);
            assertEquals(sample, AppProfile.sample(1024, side));
            assertEquals(1, Integer.bitCount(sample));
            assertTrue((side + sample - 1) / sample <= 1536);
        }
        for (int bad : new int[]{-1, 0, 32769, Integer.MAX_VALUE}) {
            assertThrows(IllegalArgumentException.class, () -> AppProfile.sample(bad, 1));
            assertThrows(IllegalArgumentException.class, () -> AppProfile.sample(1, bad));
        }
        assertThrows(IllegalArgumentException.class, () -> AppProfile.sample(32768, 32768));
    }
}
