package io.pureview.remote;

import org.json.JSONObject;
import org.junit.Test;

import java.nio.ByteBuffer;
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
        TouchZoom zoom = new TouchZoom();
        zoom.resize(1001, 401, 1001, 401);
        begin();
        gesture.move(550, 200);
        gesture.beginPair(zoom, 550, 200, 750, 200, 8);
        assertFalse(gesture.movePair(550, 184, 750, 184));
        assertFalse(gesture.movePair(550, 168, 750, 168));
        assertFalse(gesture.movePair(550, 200, 750, 200));
        gesture.endPair();
        gesture.move(0, 0);
        gesture.end(0, 0);
        assertEquals(6, packets.size());
        assertArrayEquals(new byte[]{0x12, 0, 0}, packets.get(3));
        assertArrayEquals(new byte[]{0x13, 0, 0, 0, 120}, packets.get(4));
        assertArrayEquals(new byte[]{0x13, 0, 0, -1, -120}, packets.get(5));
    }

    @Test public void ordinaryPinchIsContinuousLocalAndKeepsTheOffCentreFocusInBothModes() {
        for (boolean pad : new boolean[]{false, true}) {
            TouchZoom zoom = new TouchZoom();
            zoom.resize(1000, 500, 1000, 500);
            gesture.setTrackpad(pad);
            gesture.begin(200, 150, 1000, 500, 8, 1);
            gesture.beginPair(zoom, 200, 150, 400, 150, 8);
            gesture.hold();
            assertFalse(gesture.movePair(197, 151, 403, 151));
            assertEquals(1f, zoom.scale(), .001f);
            assertTrue(gesture.movePair(177, 150, 423, 150));
            assertEquals(1.23f, zoom.scale(), .001f);
            assertEquals(300f, zoom.cursorX(300f / 999), .001f);
            assertEquals(150f, zoom.cursorY(150f / 499), .001f);
            // Stationary fingers map back to the initial points through the new View matrix.
            assertTrue(gesture.movePair(400, 150, 200, 150));
            assertEquals(1.23f, zoom.scale(), .001f);
            assertFalse(zoom.follow(1, 1, 20));
            // Once pinching, translating both fingers pans locally, even beyond a wheel tick.
            assertTrue(gesture.movePair(200, 110, 400, 110));
            assertEquals(100.8f, zoom.cursorY(150f / 499), .001f);
            gesture.endPair();
            gesture.move(700, 250);
            gesture.end(720, 260);
            assertTrue(packets.isEmpty());
            assertTrue(zoom.follow(1, 1, 20));
        }
    }

    @Test public void stationaryPivotAllowsRepeatedPinchesAndCancellationStopsLateEvents() {
        TouchZoom zoom = new TouchZoom();
        zoom.resize(1001, 401, 1001, 401);
        begin();
        gesture.beginPair(zoom, 500, 200, 500, 300, 8);
        assertTrue(gesture.movePair(500, 200, 500, 390));
        assertEquals(1.9f, zoom.scale(), .001f);
        gesture.endPair();
        gesture.beginPair(zoom, 500, 200, 500, 300, 8);
        assertTrue(gesture.movePair(500, 200, 500, 275));
        assertEquals(1.425f, zoom.scale(), .001f);
        gesture.cancel();
        assertFalse(gesture.movePair(500, 200, 500, 330));
        gesture.endPair();
        gesture.end(500, 200);
        assertTrue(packets.isEmpty());
    }

    @Test public void magnifiedParallelTravelScrollsByPhysicalDistanceAndLocksOutPinching() {
        TouchZoom zoom = new TouchZoom();
        zoom.resize(1000, 500, 1250, 500, 1.25f);
        gesture.setTrackpad(true);
        gesture.begin(200, 200, 1000, 500, 6, 1);
        gesture.beginPair(zoom, 200, 200, 400, 200, 8);
        assertFalse(gesture.movePair(195, 172, 405, 174));
        assertFalse(gesture.movePair(120, 200, 480, 200));
        gesture.endPair();
        gesture.end(120, 200);
        assertEquals(1.25f, zoom.scale(), .001f);
        assertEquals(2, packets.size());
        assertArrayEquals(InputPackets.wheel(120), packets.get(0));
        assertArrayEquals(InputPackets.wheel(-120), packets.get(1));
    }

    @Test public void diagonalPinchWithOneFingerStillDoesNotAccidentallyScroll() {
        TouchZoom zoom = new TouchZoom();
        zoom.resize(1001, 401, 1001, 401);
        begin();
        gesture.beginPair(zoom, 500, 200, 900, 200, 8);
        // The midpoint moves more than a wheel tick before the span crosses slop.
        assertFalse(gesture.movePair(900, 270, 500, 200));
        assertTrue(gesture.movePair(500, 200, 910, 290));
        assertEquals((float) Math.hypot(410, 90) / 400, zoom.scale(), .001f);
        gesture.endPair();
        gesture.end(500, 200);
        assertTrue(packets.isEmpty());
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

    @Test public void sensitivityPreservesFineTravelAtEveryStepAndDefaultsToOriginalSpeed() {
        gesture.setTrackpad(true);
        for (int percent = 25; percent <= 200; percent += 5) {
            assertTrue(TouchGesture.validSpeed(percent));
            gesture.setSensitivity(percent);
            begin();
            for (int step = 1; step <= 100; step++) gesture.move(500 + step, 200 - step);
            gesture.end(600, 100);
            int dx = 0, dy = 0;
            for (byte[] packet : packets) {
                ByteBuffer data = ByteBuffer.wrap(packet);
                assertEquals(0x11, data.get());
                dx += data.getShort();
                dy += data.getShort();
            }
            assertEquals(percent * 14 / 10, dx);
            assertEquals(-dx, dy);
            packets.clear();
        }
        for (int invalid : new int[]{0, -5, 20, 99, 205, Integer.MAX_VALUE}) {
            assertFalse(TouchGesture.validSpeed(invalid));
            gesture.setSensitivity(invalid);
            begin();
            gesture.end(520, 190);
            assertArrayEquals(InputPackets.relative(28, -14), packets.get(0));
            packets.clear();
        }
    }

    @Test public void reducedSpeedDoesNotChangeAbsoluteDragScrollOrTrackpadClicks() {
        gesture.setSensitivity(25);
        begin();
        gesture.end(500, 200);
        assertArrayEquals(InputPackets.absolute(500, 200, 1001, 401), packets.get(0));
        packets.clear();
        begin();
        gesture.move(600, 150);
        gesture.end(600, 150);
        assertArrayEquals(InputPackets.absolute(600, 150, 1001, 401), packets.get(2));
        gesture.setTrackpad(true);
        begin();
        gesture.end(503, 201);
        assertArrayEquals(InputPackets.button(0, true), packets.get(4));
        assertArrayEquals(InputPackets.button(0, false), packets.get(5));
        TouchZoom zoom = new TouchZoom();
        zoom.resize(1001, 401, 1001, 401);
        begin();
        gesture.beginPair(zoom, 500, 200, 600, 200, 8);
        assertFalse(gesture.movePair(500, 136, 600, 136));
        assertArrayEquals(InputPackets.wheel(240), packets.get(6));
        assertEquals(7, packets.size());
    }

    @Test public void trackpadReanchorsAtEachLandingAndOnlySendsRelativeTravel() {
        gesture.setTrackpad(true);
        gesture.begin(900, 20, 1001, 401, 8, 1);
        assertTrue(packets.isEmpty());
        gesture.move(880, 30);
        gesture.end(870, 30);
        assertEquals(2, packets.size());
        assertArrayEquals(InputPackets.relative(-28, 14), packets.get(0));
        assertArrayEquals(InputPackets.relative(-14, 0), packets.get(1));

        // A new finger at the opposite edge must not reset the Windows pointer.
        gesture.begin(25, 380, 1001, 401, 8, 1);
        gesture.move(27, 381);
        assertEquals(2, packets.size());
        gesture.move(55, 370);
        gesture.end(55, 370);
        assertEquals(3, packets.size());
        assertArrayEquals(InputPackets.relative(42, -14), packets.get(2));
    }

    @Test public void quickSwipeWithoutMoveIsNotAClickAndIgnoresDelayedHold() {
        gesture.setTrackpad(true);
        begin();
        gesture.end(530, 180);
        gesture.hold();
        assertEquals(1, packets.size());
        assertArrayEquals(InputPackets.relative(42, -28), packets.get(0));
    }

    @Test public void trackpadTapAndLongPressUseCurrentPointerThenDirectTouchCanBeSelected() {
        gesture.setTrackpad(true);
        gesture.begin(5, 391, 1001, 401, 8, 1);
        gesture.end(10, 392);
        gesture.begin(901, 13, 1001, 401, 8, 1);
        gesture.hold();
        gesture.move(975, 225);
        gesture.end(975, 225);
        assertEquals(4, packets.size());
        assertArrayEquals(InputPackets.button(0, true), packets.get(0));
        assertArrayEquals(InputPackets.button(0, false), packets.get(1));
        assertArrayEquals(InputPackets.button(2, true), packets.get(2));
        assertArrayEquals(InputPackets.button(2, false), packets.get(3));

        begin();
        gesture.setTrackpad(false);
        gesture.end(510, 200);
        assertEquals(4, packets.size());
        gesture.begin(250, 300, 1001, 401, 8, 1);
        gesture.end(250, 300);
        assertEquals(7, packets.size());
        assertArrayEquals(InputPackets.absolute(250, 300, 1001, 401), packets.get(4));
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
