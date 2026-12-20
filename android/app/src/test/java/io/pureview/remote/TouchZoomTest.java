package io.pureview.remote;

import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

/** Coordinates are in a centred video view. No network or Android runtime required. */
public final class TouchZoomTest {
    private static final float EPS = 0.001f;
    private final TouchZoom zoom = new TouchZoom();

    private void check(float scale, float x, float y) {
        assertEquals(scale, zoom.scale(), EPS);
        assertEquals(x, zoom.translationX(), EPS);
        assertEquals(y, zoom.translationY(), EPS);
    }

    private void magnify() {
        zoom.resize(1000, 500, 1000, 500);
        zoom.begin(200, 150);
        zoom.addFinger(200, 150, 400, 150);
        zoom.pinch(100, 150, 500, 150);
        check(2, 200, 100);
    }

    @Test public void pinchPreservesOffCentreFocusAndDoesNotDriftOnRepeatedMove() {
        magnify();
        // Android inverts scale and pan for the next event. Stationary fingers
        // now arrive at the original local coordinates, even if indices swap.
        zoom.pinch(400, 150, 200, 150);
        check(2, 200, 100);
        zoom.pinch(240, 125, 440, 125);
        check(2, 280, 50);
        zoom.pinch(200, 150, 400, 150);
        check(2, 280, 50);
    }

    @Test public void liftingOneFingerReanchorsAndSinglePanUsesScreenDistance() {
        magnify();
        zoom.liftFinger(400, 150);
        zoom.pan(400, 150);
        check(2, 200, 100);
        zoom.pan(375, 140);
        check(2, 150, 80);
        zoom.pan(400, 150);
        check(2, 150, 80);
        zoom.pan(2000, -1000);
        check(2, 500, -250);
    }

    @Test public void letterboxedAxisStaysCentredUntilContentExceedsStage() {
        zoom.resize(1000, 500, 1000, 1200);
        zoom.begin(450, 250);
        zoom.pan(600, 250);
        check(1, 0, 0);
        zoom.addFinger(450, 250, 550, 250);
        zoom.pinch(400, 250, 600, 250);
        zoom.liftFinger(550, 250);
        zoom.pan(600, 400);
        check(2, 100, 0);
        zoom.addFinger(450, 250, 550, 250);
        zoom.pinch(425, 250, 575, 250);
        zoom.liftFinger(550, 250);
        zoom.pan(550, 450);
        check(3, 100, 150);
        zoom.pan(550, -100);
        check(3, 100, -150);
    }

    @Test public void clampsZoomAndResetCancelsAnyRemainingPointers() {
        zoom.reset(); // Allowed before a video surface exists.
        zoom.resize(1000, 500, 1000, 500);
        zoom.begin(480, 250);
        zoom.addFinger(480, 250, 520, 250);
        zoom.pinch(100, 250, 900, 250);
        check(5, 0, 0);
        zoom.pinch(490, 250, 510, 250);
        check(1, 0, 0);
        zoom.pinch(250, 250, 750, 250);
        check(5, 0, 0);
        zoom.reset();
        zoom.liftFinger(150, 100);
        zoom.pan(200, 300);
        zoom.addFinger(10, 20, 40, 20);
        zoom.pinch(10, 20, 400, 20);
        check(1, 0, 0);
    }

    @Test public void resizeAndCancelInvalidateOldGesturesWithoutLosingTheCentre() {
        magnify();
        assertTrue(zoom.resize(400, 200, 400, 800));
        assertFalse(zoom.resize(400, 200, 400, 800));
        zoom.pinch(100, 10, 400, 60);
        check(2, 80, 0);
        zoom.begin(140, 150);
        zoom.cancel();
        zoom.pan(50, 20);
        check(2, 80, 0);
    }

    @Test public void coincidentPointersAndInvalidMotionCannotPoisonTheTransform() {
        magnify();
        zoom.pinch(200, 150, 200, 150);
        check(2, 0, 100);
        zoom.pinch(150, 150, 250, 150);
        check(2, -200, 100);
        zoom.pinch(Float.NaN, 150, 400, 150);
        zoom.pinch(0, 100, 999, 150);
        check(2, -200, 100);
    }

    @Test public void afterLocalZoomOriginalDesktopPixelCanStillBeTapped() {
        magnify();
        zoom.cancel();
        // The off-centre point (300, 150) stayed fixed during the pinch.
        float localX = 500 + (300 - 500 - zoom.translationX()) / zoom.scale();
        float localY = 250 + (150 - 250 - zoom.translationY()) / zoom.scale();
        List<byte[]> packets = new ArrayList<>();
        TouchGesture gesture = new TouchGesture(packets::add);
        gesture.begin(localX, localY, 1000, 500, 4, 1);
        gesture.end(localX, localY);
        assertEquals(3, packets.size());
        assertArrayEquals(InputPackets.absolute(300, 150, 1000, 500), packets.get(0));
        assertArrayEquals(InputPackets.button(0, true), packets.get(1));
        assertArrayEquals(InputPackets.button(0, false), packets.get(2));
    }
}
