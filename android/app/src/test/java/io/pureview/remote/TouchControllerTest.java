package io.pureview.remote;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

public final class TouchControllerTest implements TouchController.Listener {
    private final List<byte[]> packets = new ArrayList<>();
    private final List<JSONObject> messages = new ArrayList<>();
    private final TouchController controller = new TouchController(this);

    @Override public void send(byte[] data) { packets.add(data); }
    @Override public void sendJson(JSONObject message) { messages.add(message); }

    @Test public void editShortcutsOnlySendAWindowsChord() throws Exception {
        String[] codes = {"KeyA", "KeyC", "KeyV", "KeyZ"};
        assertEquals(codes.length, InputPackets.EditKey.values().length);
        for (InputPackets.EditKey key : InputPackets.EditKey.values()) {
            JSONObject command = key.packet();
            assertEquals("combo", command.getString("type"));
            assertEquals(2, command.length());
            JSONArray combo = command.getJSONArray("codes");
            assertEquals(2, combo.length());
            assertEquals("ControlLeft", combo.getString(0));
            assertEquals(codes[key.ordinal()], combo.getString(1));
        }
    }

    @Test public void onlyButtonsOwnThePressAcrossRepeatedSwipesAndShortTaps() {
        TouchController.Pad pad = new TouchController.Pad(this::send);
        pad.button(0, true);
        pad.button(0, true);
        pad.begin(100, 100, 500, 300, 5, 1);
        pad.move(120, 90);
        pad.stopMotion();
        pad.begin(300, 100, 500, 300, 5, 1);
        pad.move(302, 100);
        pad.stopMotion();
        assertTrue(pad.held());
        pad.begin(300, 100, 500, 300, 5, 1);
        pad.move(290, 100);
        pad.button(0, false);
        pad.move(200, 100);
        pad.button(0, false);
        assertFalse(pad.held());
        assertEquals(4, packets.size());
        assertArrayEquals(InputPackets.button(0, true), packets.get(0));
        assertArrayEquals(InputPackets.relative(28, -14), packets.get(1));
        assertArrayEquals(InputPackets.relative(-14, 0), packets.get(2));
        assertArrayEquals(InputPackets.button(0, false), packets.get(3));
    }

    @Test public void quickButtonDragUsesAdjustedSpeedWithoutChangingButtonState() {
        TouchController.Pad pad = new TouchController.Pad(this::send);
        pad.setSensitivity(50);
        pad.button(0, true);
        pad.begin(100, 100, 500, 300, 5, 1);
        pad.move(120, 90);
        pad.button(0, false);
        assertEquals(3, packets.size());
        assertArrayEquals(InputPackets.button(0, true), packets.get(0));
        assertArrayEquals(InputPackets.relative(14, -7), packets.get(1));
        assertArrayEquals(InputPackets.button(0, false), packets.get(2));
    }

    @Test public void noActionsBeforePlaybackDuringZoomOrAfterDisconnect() {
        blocked();
        controller.setPlaying(true);
        controller.setZoomMode(true);
        blocked();
        controller.setZoomMode(false);
        controller.setPlaying(false);
        blocked();
    }

    private void blocked() {
        controller.padButton(2, true);
        controller.padButton(2, false);
        controller.padWheel(120);
        controller.showDesktop();
        controller.taskView();
        assertTrue(packets.isEmpty());
        assertTrue(messages.isEmpty());
    }

    @Test public void cancelZoomAndDisconnectReleaseEachHeldButtonExactlyOnce() {
        controller.setPlaying(true);
        controller.padButton(1, true);
        controller.padButton(-1, true);
        controller.padButton(0, true);
        controller.padButton(2, true);
        controller.setZoomMode(true);
        controller.padButton(2, false);
        controller.resetZoom();
        controller.padButton(2, true);
        controller.setPlaying(false);
        controller.release();
        controller.padButton(2, false);
        assertEquals(6, packets.size());
        assertArrayEquals(InputPackets.button(0, true), packets.get(0));
        assertArrayEquals(InputPackets.button(2, true), packets.get(1));
        assertArrayEquals(InputPackets.button(0, false), packets.get(2));
        assertArrayEquals(InputPackets.button(2, false), packets.get(3));
        assertArrayEquals(InputPackets.button(2, true), packets.get(4));
        assertArrayEquals(InputPackets.button(2, false), packets.get(5));
        assertEquals("release_all", messages.get(0).optString("type"));
        assertEquals(1, messages.size());
    }

    @Test public void windowsWheelDirectionAndWholeComboMessagesMatchTheHost() throws Exception {
        controller.setPlaying(true);
        controller.padWheel(120);
        controller.padWheel(-120);
        controller.padWheel(0);
        controller.padWheel(Integer.MIN_VALUE);
        assertEquals(3, packets.size());
        assertArrayEquals(new byte[]{0x13, 0, 0, -1, -120}, packets.get(0));
        assertArrayEquals(new byte[]{0x13, 0, 0, 0, 120}, packets.get(1));
        assertArrayEquals(InputPackets.wheel(1200), packets.get(2));
        controller.showDesktop();
        controller.taskView();
        assertEquals(2, messages.size());
        for (int i = 0; i < 2; i++) {
            assertEquals("combo", messages.get(i).getString("type"));
            JSONArray codes = messages.get(i).getJSONArray("codes");
            assertEquals(2, codes.length());
            assertEquals("MetaLeft", codes.getString(0));
            assertEquals(i == 0 ? "KeyD" : "Tab", codes.getString(1));
        }
    }
}
