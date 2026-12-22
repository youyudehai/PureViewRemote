package io.pureview.remote;

import org.junit.Test;
import static io.pureview.remote.PadLayout.Box;
import static org.junit.Assert.*;

public class PadLayoutTest {
    private static Box[] defaults(int w, int h) {
        return new Box[]{new Box(w - 188, h - 70, 64, 70), new Box(w - 118, h - 70, 48, 70),
                new Box(w - 64, h - 70, 64, 70)};
    }

    private static void safe(Box[] keys, Box forbidden, int width, int height) {
        for (int i = 0; i < keys.length; i++) {
            Box k = keys[i];
            assertTrue(k.w > 0 && k.h > 0 && k.x >= 0 && k.y >= 0);
            assertTrue(k.x + k.w <= width && k.y + k.h <= height);
            assertFalse(k.overlaps(forbidden, 0));
            for (int j = 0; j < i; j++) assertFalse(k.overlaps(keys[j], 0));
        }
    }

    @Test public void bottomButtonsAndRightWheelRespectSideAndCustomOverrides() {
        for (int[] size : new int[][]{{844, 390}, {568, 296}, {2400, 1000}, {380, 740}, {486, 232}}) {
            int w = size[0], h = size[1];
            int scale = w > 2000 ? 3 : 1;
            for (int side : new int[]{0, w - 52 * scale}) {
                Box rail = new Box(side, 0, 52 * scale, Math.min(h, 302 * scale));
                Box[] d = PadLayout.defaults(w, h, rail, scale);
                PadLayout layout = new PadLayout();
                Box[] normal = layout.place(w, h, rail, d, 4 * scale, -1);
                safe(normal, rail, w, h);
                assertEquals(normal[0].y, normal[2].y);
                assertTrue(normal[0].y >= h * .65);
                assertEquals(w / 2f, (normal[0].x + normal[2].x + normal[2].w) / 2f, 1);
                assertTrue(normal[1].x > w * .65);
                assertEquals(h / 2f, normal[1].y + normal[1].h / 2f, 1);
                layout.move(1, w * .34f, h * .30f, w, h);
                Box[] custom = layout.place(w, h, rail, d, 4 * scale, -1);
                assertEquals(w * .34f, custom[1].x + custom[1].w / 2f, 1);
                safe(custom, rail, w, h);
            }
        }
    }

    @Test public void untouchedKeysRetainTheirPositions() {
        int w = 780, h = 375;
        PadLayout s = new PadLayout();
        Box rail = new Box(w - 60, 0, 60, 268);
        Box[] d = defaults(w, h);
        Box[] initial = s.place(w, h, rail, d, 4, -1);
        s.remember(initial, w, h);
        s.move(0, 100, 100, w, h);
        s.size[0] = 160;
        Box[] moved = s.place(w, h, rail, d, 4, 0);
        safe(moved, rail, w, h);
        assertTrue(moved[0].w > initial[0].w);
        for (int i = 1; i < 3; i++) {
            assertEquals(initial[i].x, moved[i].x);
            assertEquals(initial[i].y, moved[i].y);
        }
        s.remember(moved, w, h);
        Box[] mirrored = s.place(w, h, new Box(0, 0, 60, 268), d, 4, -1);
        assertEquals(initial[2].x, mirrored[2].x);
        assertEquals(initial[2].y, mirrored[2].y);
    }

    @Test public void overlapAndRotationRemainInsideSafeBounds() {
        for (int[] dim : new int[][]{{300, 600}, {760, 244}, {248, 298}, {144, 205}, {1040, 290}}) {
            int w = dim[0], h = dim[1];
            for (int side : new int[]{0, w - 60}) {
                Box rail = new Box(side, 0, 60, Math.min(h, 268));
                for (int target : new int[]{-1, 0, 1, 2}) {
                    PadLayout layout = new PadLayout();
                    for (int i = 0; i < 3; i++) {
                        layout.size[i] = 160;
                        layout.move(i, side, 0, w, h);
                    }
                    safe(layout.place(w, h, rail, defaults(w, h), 4, target), rail, w, h);
                }
            }
        }
    }

    @Test public void draftIsIndependentAndCancelDoesNotOverwriteSavedValues() {
        PadLayout saved = new PadLayout(), draft = new PadLayout();
        draft.copy(saved);
        draft.opacity[1] = 25;
        draft.size[2] = 140;
        draft.move(0, -100, 10, 100, 50);
        assertEquals(100, saved.opacity[1]);
        assertEquals(100, saved.size[2]);
        assertEquals(-1f, saved.x[0], 0);
        saved.copy(draft);
        assertEquals(25, saved.opacity[1]);
        assertEquals(140, saved.size[2]);
        assertEquals(0f, saved.x[0], 0);
        assertEquals(.2f, saved.y[0], .001f);
    }
}
