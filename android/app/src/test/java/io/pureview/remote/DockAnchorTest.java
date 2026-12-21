package io.pureview.remote;

import org.junit.Test;

import static org.junit.Assert.*;

public class DockAnchorTest {
    @Test public void startsRightAndStaysInsideGestureAndCutoutInsets() {
        DockAnchor p = new DockAnchor();
        p.bounds(900, 400, 48, 40, 6, 28, 30);
        assertTrue(p.right());
        assertEquals(824, p.x());
        assertEquals(40, p.clampX(-100), 0);
        assertEquals(824, p.clampX(900), 0);
        assertEquals(322, p.clampY(500), 0);
        assertEquals(6, p.clampY(-100), 0);
        p.drop(25, 1000);
        assertFalse(p.right());
        assertEquals(40, p.x());
        assertEquals(322, p.y());
    }

    @Test public void rotationAndTemporaryCollapsePreserveRelativePosition() {
        DockAnchor p = new DockAnchor();
        p.bounds(420, 900, 48, 20, 44, 20, 8);
        p.drop(22, 244);
        p.bounds(0, 0, 48, 8, 8, 8, 8);
        p.drop(0, 0);
        assertEquals(0, p.x());
        assertEquals(0, p.y());
        p.bounds(900, 420, 48, 54, 6, 20, 6);
        assertEquals(54, p.x());
        assertEquals(96, p.y());
        p.drop(800, 1);
        assertTrue(p.right());
        assertEquals(6, p.y());
    }

    @Test public void reconnectRestoresSideAndFractionOnADifferentScreen() {
        DockAnchor first = new DockAnchor();
        first.bounds(1920, 1080, 80, 0, 0, 0, 0);
        first.drop(42, 750);
        DockAnchor next = new DockAnchor();
        next.restore(first.right(), first.fraction());
        next.bounds(1040, 660, 48, 24, 6, 30, 6);
        assertEquals(24, next.x());
        assertEquals(456, next.y());
        next.restore(true, Float.NaN);
        assertEquals(216, next.y());
        next.restore(false, 5f);
        assertEquals(606, next.y());
    }
}
