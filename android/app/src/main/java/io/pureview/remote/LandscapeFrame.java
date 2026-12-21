package io.pureview.remote;

import android.view.ViewGroup;
import android.widget.FrameLayout;

/**
 * The activity asks Android for landscape, but multi-window and some device
 * policies can keep its window portrait. Lay out the whole remote surface in
 * one landscape coordinate system, including the cursor and interactive HUD.
 * ViewGroup dispatch applies the inverse transform to all touch pointers.
 */
final class LandscapeFrame extends ViewGroup {
    private final FrameLayout stage;
    private final RemoteDeck deck;

    LandscapeFrame(FrameLayout stage, RemoteDeck deck) {
        super(stage.getContext());
        this.stage = stage;
        this.deck = deck;
        setMotionEventSplittingEnabled(false);
        stage.setPivotX(0);
        stage.setPivotY(0);
        addView(stage, LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT);
    }

    @Override protected void onMeasure(int widthSpec, int heightSpec) {
        int width = MeasureSpec.getSize(widthSpec), height = MeasureSpec.getSize(heightSpec);
        setMeasuredDimension(width, height);
        boolean rotate = height > width;
        deck.rotated(rotate);
        stage.measure(rotate ? heightSpec : widthSpec, rotate ? widthSpec : heightSpec);
    }

    @Override protected void onLayout(boolean changed, int l, int t, int r, int b) {
        boolean rotate = b - t > r - l;
        stage.setRotation(rotate ? 90f : 0f);
        stage.setTranslationX(rotate ? r - l : 0f);
        stage.layout(0, 0, stage.getMeasuredWidth(), stage.getMeasuredHeight());
    }
}
