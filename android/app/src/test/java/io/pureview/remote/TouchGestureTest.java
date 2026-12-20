package io.pureview.remote;

import org.json.JSONObject;
import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

public final class TouchGestureTest {
    private final List<byte[]> packets = new ArrayList<>();
    private final TouchGesture gesture = new TouchGesture(packets::add);

    private void begin() {
        gesture.begin(500, 200, 1001, 401, 8, 1f);
    }

    @Test public void coordinatesMatchBigEndianDesktopProtocol() {
        assertArrayEquals(new byte[]{0x10, -1, -1, 0, 0}, InputPackets.absolute(500, -1, 400, 300));
        assertArrayEquals(new byte[]{0x11, -1, -2, 0x12, 0x34}, InputPackets.relative(-2, 0x1234));
        assertArrayEquals(new byte[]{0x11, 127, -1, -128, 1}, InputPackets.relative(65536, -65536));
        assertArrayEquals(new byte[]{0x13, 0, 0, 4, -80}, InputPackets.wheel(1300));
        assertArrayEquals(new byte[]{0x13, 0, 0, -5, 80}, InputPackets.wheel(-1300));
    }

    @Test public void tapAndHoldAreMutuallyExclusive() {
        begin();
        gesture.move(504, 200);
        gesture.end(504, 200);
        gesture.hold();
        assertEquals(3, packets.size());
        assertArrayEquals(new byte[]{0x10, -128, 0, -128, 0}, packets.get(0));
        assertArrayEquals(new byte[]{0x12, 0, 1}, packets.get(1));
        assertArrayEquals(new byte[]{0x12, 0, 0}, packets.get(2));
        packets.clear();
        begin();
        gesture.hold();
        gesture.move(580, 200);
        gesture.end(580, 200);
        assertEquals(3, packets.size());
        assertArrayEquals(new byte[]{0x12, 2, 1}, packets.get(1));
        assertArrayEquals(new byte[]{0x12, 2, 0}, packets.get(2));
    }

    @Test public void dragPreservesStartingPointAndReleasesExactlyOnceOnCancellation() {
        begin();
        gesture.move(1000, 400);
        gesture.hold();
        gesture.cancel();
        gesture.cancel();
        gesture.end(1000, 400);
        assertEquals(4, packets.size());
        assertArrayEquals(new byte[]{0x10, -128, 0, -128, 0}, packets.get(0));
        assertArrayEquals(new byte[]{0x12, 0, 1}, packets.get(1));
        assertArrayEquals(new byte[]{0x10, -1, -1, -1, -1}, packets.get(2));
        assertArrayEquals(new byte[]{0x12, 0, 0}, packets.get(3));
    }

    @Test public void multiTouchEndsDragAndScrollsWithoutAnExtraClick() {
        begin();
        gesture.move(550, 200);
        gesture.beginScroll(200);
        gesture.scroll(184);
        gesture.scroll(168);
        gesture.scroll(200);
        gesture.cancel();
        gesture.move(0, 0);
        gesture.end(0, 0);
        assertEquals(6, packets.size());
        assertArrayEquals(new byte[]{0x12, 0, 0}, packets.get(3));
        assertArrayEquals(new byte[]{0x13, 0, 0, 0, 120}, packets.get(4));
        assertArrayEquals(new byte[]{0x13, 0, 0, -1, -120}, packets.get(5));
    }

    @Test public void trackpadMovesRelativeWithoutDraggingOrTeleporting() {
        gesture.setTrackpad(true);
        begin();
        gesture.move(510, 190);
        gesture.end(510, 190);
        assertEquals(1, packets.size());
        assertArrayEquals(new byte[]{0x11, 0, 14, -1, -14}, packets.get(0));
        begin();
        gesture.end(500, 200);
        assertEquals(3, packets.size());
        assertArrayEquals(new byte[]{0x12, 0, 1}, packets.get(1));
        assertArrayEquals(new byte[]{0x12, 0, 0}, packets.get(2));
    }

    @Test public void multilineTextAndSpecialKeysMatchHostGrammar() throws Exception {
        List<JSONObject> messages = new ArrayList<>();
        InputPackets.text("你好\r\n桌面", messages::add);
        InputPackets.key("Backspace", messages::add);
        assertEquals(6, messages.size());
        assertEquals("text", messages.get(0).getString("type"));
        assertEquals("你好", messages.get(0).getString("text"));
        assertEquals("key", messages.get(1).getString("type"));
        assertEquals("Enter", messages.get(1).getString("code"));
        assertTrue(messages.get(1).getBoolean("down"));
        assertFalse(messages.get(2).getBoolean("down"));
        assertEquals("桌面", messages.get(3).getString("text"));
        assertEquals("Backspace", messages.get(4).getString("code"));
        assertFalse(messages.get(5).getBoolean("down"));
        assertEquals("release_all", InputPackets.releaseAll().getString("type"));
    }

    @Test public void unicodeSupplementaryCharacterSurvivesChunkBoundary() throws Exception {
        List<JSONObject> messages = new ArrayList<>();
        String prefix = new String(new char[511]).replace('\0', 'a');
        InputPackets.text(prefix + "🖥中文", messages::add);
        assertEquals(2, messages.size());
        assertEquals(prefix + "🖥", messages.get(0).getString("text"));
        assertEquals("中文", messages.get(1).getString("text"));
    }
}
