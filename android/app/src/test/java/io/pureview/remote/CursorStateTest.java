package io.pureview.remote;

import org.junit.Test;

import static org.junit.Assert.*;

public final class CursorStateTest {
    private final CursorState cursor = new CursorState();
    private static final float EPS = .00002f;

    @Test public void oldHostUsesOnlySentCoordinatesAndNeverCountsClicksOrWheel() {
        assertEquals(.5f, cursor.x(), EPS);
        assertEquals(.5f, cursor.y(), EPS);
        assertTrue(cursor.local(InputPackets.absolute(500, 100, 1001, 401), 0, 0));
        assertFalse(cursor.local(InputPackets.button(0, true), 1001, 401));
        assertFalse(cursor.local(InputPackets.wheel(120), 1001, 401));
        assertEquals(.5f, cursor.x(), EPS);
        assertEquals(.25f, cursor.y(), EPS);
        assertTrue(cursor.local(InputPackets.relative(-125, 50), 1001, 401));
        assertEquals(.375f, cursor.x(), EPS);
        assertEquals(.375f, cursor.y(), EPS);
        assertTrue(cursor.local(InputPackets.relative(5000, -5000), 1001, 401));
        assertEquals(1f, cursor.x(), EPS);
        assertEquals(0f, cursor.y(), EPS);
    }

    @Test public void actualPositionsAndEmbeddingTakePrecedenceOverOldSettingsAndPredictions() {
        cursor.legacyEmbedded(true);
        assertTrue(cursor.embedded());
        assertFalse(cursor.report(Float.NaN, 0, false));
        assertTrue(cursor.embedded());
        assertTrue(cursor.report(.2f, .9f, false));
        cursor.legacyEmbedded(true);
        assertFalse(cursor.embedded());
        assertFalse(cursor.local(InputPackets.absolute(0, 0, 400, 300), 800, 600));
        assertFalse(cursor.local(InputPackets.relative(20, -40), 800, 600));
        assertFalse(cursor.report(0f, 1.1f, true));
        assertEquals(.2f, cursor.x(), EPS);
        assertEquals(.9f, cursor.y(), EPS);
        assertFalse(cursor.report(.2f, .9f, true)); // Stationary, but embedding changed.
        assertTrue(cursor.embedded());
    }
}
