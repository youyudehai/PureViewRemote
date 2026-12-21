package io.pureview.remote;

import org.junit.Test;

import static org.junit.Assert.*;

public class RefreshGestureTest {
    private final RefreshGesture pull = new RefreshGesture(8, 72);

    @Test public void claimsOnlyVerticalMotionThenFiresOnceOnRelease() {
        pull.begin(120, 18, true);
        assertFalse(pull.move(121, 22));
        assertTrue(pull.move(125, 65));
        assertFalse(pull.ready());
        assertTrue(pull.move(128, 90));
        assertTrue(pull.ready());
        assertTrue(pull.finish(125, 102));
        assertFalse(pull.finish(125, 112));
    }

    @Test public void neverClaimsOffTopHorizontalOrInitialUpwardMotion() {
        pull.begin(0, 0, false);
        assertFalse(pull.move(0, 120));
        assertFalse(pull.finish(0, 120));
        for (int[] first : new int[][]{{-20, 3}, {20, 15}, {0, -16}}) {
            pull.begin(0, 0, true);
            assertFalse(pull.move(first[0], first[1]));
            assertFalse(pull.move(0, 100));
            assertFalse(pull.finish(0, 100));
        }
    }

    @Test public void shortOrRetractedOrCancelledPullCannotRefresh() {
        pull.begin(0, 0, true);
        assertTrue(pull.move(2, 71));
        assertFalse(pull.finish(2, 71));
        pull.begin(0, 0, true);
        assertTrue(pull.move(0, 120));
        assertTrue(pull.move(0, 54));
        assertFalse(pull.ready());
        assertFalse(pull.finish(0, 54));
        pull.begin(0, 0, true);
        assertTrue(pull.move(0, 90));
        pull.cancel();
        assertEquals(0f, pull.progress(), 0f);
        assertFalse(pull.finish(0, 100));
    }
}
