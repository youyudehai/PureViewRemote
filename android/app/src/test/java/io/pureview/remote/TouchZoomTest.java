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

    @Test public void savedViewSurvivesNewWindowSizeButNotInvalidDataOrOtherFitModes() {
        magnify();
        String view = zoom.viewport(TouchZoom.FIT);
        zoom.resize(500, 250, 500, 250);
        zoom.reset();
        for (String invalid : new String[]{null, "1,NaN,0,0", "1,1,Infinity,0", "1,2,.1,9",
                "1,6,0,0", "1,2,0", "1,bad,0,0"}) assertFalse(zoom.restore(invalid, TouchZoom.FIT));
        assertFalse(zoom.restore(view, TouchZoom.FILL));
        check(1, 0, 0);
        assertTrue(zoom.restore(view, TouchZoom.FIT));
        check(2, 100, 50);
    }

    private TouchZoom.Layout layout(int width, int height, int mode) {
        TouchZoom.Layout fit = new TouchZoom.Layout(3840, 2160, width, height, mode);
        zoom.resize(fit.width, fit.height, width, height, fit.base);
        return fit;
    }

    @Test public void phoneLandscapeCoversTheStageWithoutStretchingAndCanShowTheWholeDesktop() {
        TouchZoom.Layout wide = layout(2400, 1080, TouchZoom.AUTO);
        assertEquals(1920, wide.width);
        assertEquals(1080, wide.height);
        check(1.25f, 0, 0);
        assertEquals(2400, wide.width * zoom.scale(), EPS);
        assertEquals(1350, wide.height * zoom.scale(), EPS);
        layout(2400, 1080, TouchZoom.FIT);
        check(1, 0, 0);
        assertEquals(240, zoom.cursorX(0), EPS);
        assertEquals(0, zoom.cursorY(0), EPS);
        TouchZoom.Layout stretch = layout(2400, 1080, TouchZoom.STRETCH);
        assertEquals(2400, stretch.width);
        assertEquals(1080, stretch.height);
        check(1, 0, 0);
    }

    @Test public void automaticProtectsPortraitAndWideKeyboardLayoutsButForcedFillCanStillCrop() {
        TouchZoom.Layout portrait = layout(1080, 2400, TouchZoom.AUTO);
        assertEquals(1080, portrait.width);
        assertEquals(608, portrait.height);
        check(1, 0, 0);
        layout(1080, 2400, TouchZoom.FILL);
        assertEquals(2400, portrait.height * zoom.scale(), EPS);
        layout(2400, 1080, TouchZoom.AUTO);
        check(1.25f, 0, 0);
        layout(2400, 600, TouchZoom.AUTO);
        check(1, 0, 0);
        layout(2400, 1080, TouchZoom.AUTO);
        check(1.25f, 0, 0);
        assertThrows(IllegalArgumentException.class, () -> layout(0, 0, TouchZoom.AUTO));
    }

    @Test public void pinchingInCanRevealTheFullDesktopWithoutChangingTheChosenFitMode() {
        for (int mode : new int[]{TouchZoom.FILL, TouchZoom.AUTO}) {
            layout(2400, 1080, mode);
            zoom.reset();
            check(1.25f, 0, 0);
            zoom.begin(860, 540);
            zoom.addFinger(860, 540, 1060, 540);
            zoom.pinch(870, 540, 1050, 540);
            check(1.125f, 0, 0);
            zoom.pinch(900, 540, 1020, 540);
            check(1, 0, 0);
            zoom.reset();
            check(1.25f, 0, 0);
            zoom.begin(860, 540);
            zoom.addFinger(860, 540, 1060, 540);
            zoom.pinch(900, 540, 1020, 540);
            layout(1920, 1080, mode);
            check(1, 0, 0);
        }
    }

    @Test public void followReachesEveryCornerWithoutMovingTheCursorDuringManualPan() {
        for (int[] stage : new int[][]{{2400, 1080}, {1080, 2400}, {1920, 1080}, {2221, 1079}}) {
            layout(stage[0], stage[1], TouchZoom.FILL);
            zoom.reset();
            zoom.begin(10, 10);
            assertFalse(zoom.follow(0, 0, 40));
            zoom.cancel();
            for (float x : new float[]{0, 1}) for (float y : new float[]{0, 1}) {
                zoom.follow(x, y, 40);
                float px = zoom.cursorX(x), py = zoom.cursorY(y);
                assertTrue(px >= -.51f && px < stage[0]);
                assertTrue(py >= -.51f && py < stage[1]);
                assertFalse(zoom.follow(x, y, 40));
            }
        }
    }

    @Test public void manualPanAndPinchPreserveInverseTouchMappingAtFillScale() {
        TouchZoom.Layout box = layout(2400, 1080, TouchZoom.FILL);
        zoom.begin(960, 540);
        zoom.pan(960, 1040);
        check(1.25f, 0, 135);
        zoom.pan(960, -110);
        check(1.25f, 0, -135);
        zoom.reset();
        zoom.begin(900, 540);
        zoom.addFinger(900, 540, 1020, 540);
        zoom.pinch(840, 540, 1080, 540);
        check(2.5f, 0, 0);
        zoom.cancel();
        float nx = .39f, ny = .72f;
        zoom.follow(nx, ny, 48);
        // Android passes the inverse transform at the cursor tip to the video.
        float localX = box.width / 2f + (zoom.cursorX(nx) - 1200 - zoom.translationX()) / zoom.scale();
        float localY = box.height / 2f + (zoom.cursorY(ny) - 540 - zoom.translationY()) / zoom.scale();
        assertEquals(nx * (box.width - 1), localX, EPS);
        assertEquals(ny * (box.height - 1), localY, EPS);
        CursorState feedback = new CursorState();
        feedback.local(InputPackets.absolute(localX, localY, box.width, box.height), 3840, 2160);
        assertEquals(nx, feedback.x(), .00001f);
        assertEquals(ny, feedback.y(), .00001f);
        layout(2400, 600, TouchZoom.AUTO);
        assertEquals(2f, zoom.scale(), EPS);
        layout(2400, 1080, TouchZoom.AUTO);
        assertEquals(2.5f, zoom.scale(), EPS);
        zoom.reset();
        check(1.25f, 0, 0);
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
