package io.pureview.remote;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Path;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;

/** A small non-interactive sprite. Only translation changes as the pointer moves. */
final class CursorOverlay extends View {
    // Draw a compact vector at device density instead of shrinking a rendered
    // bitmap. Its 13 x 16 dp silhouette keeps the original hotspot at (2, 2).
    static final float SIZE_DP = 20f, TIP_DP = 2f;
    private static final float RIGHT_DP = 15f, BOTTOM_DP = 18f;
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path arrow = new Path();
    private final float dp;
    private final float tip;

    CursorOverlay(Context context) {
        super(context);
        dp = getResources().getDisplayMetrics().density;
        tip = dp * TIP_DP;
        int size = Math.round(dp * SIZE_DP);
        setLayoutParams(new FrameLayout.LayoutParams(size, size, Gravity.TOP | Gravity.LEFT));
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        setVisibility(INVISIBLE);
        setPivotX(tip);
        setPivotY(tip);
        arrow.moveTo(TIP_DP, TIP_DP);
        arrow.lineTo(TIP_DP, 15.5f);
        arrow.lineTo(6, 12);
        arrow.lineTo(9, BOTTOM_DP);
        arrow.lineTo(12, 16.5f);
        arrow.lineTo(9, 10.5f);
        arrow.lineTo(RIGHT_DP, 10.5f);
        arrow.close();
        paint.setStrokeJoin(Paint.Join.ROUND);
        // The fill covers the inner half. Leave at least one dark pixel outside
        // on low-density displays so white UI and dark desktops both work.
        paint.setStrokeWidth(Math.max(2f / dp, 2.2f));
    }

    /** Mirror at the far edges so the arrow stays visible without moving its hotspot. */
    void place(float x, float y, int width, int height) {
        if (width <= 0 || height <= 0 || !Float.isFinite(x) || !Float.isFinite(y)) {
            setVisibility(INVISIBLE);
            return;
        }
        setScaleX(x + RIGHT_DP * dp >= width ? -1f : 1f);
        setScaleY(y + BOTTOM_DP * dp >= height ? -1f : 1f);
        setTranslationX(Math.max(0, Math.min(x, width - 1)) - tip);
        setTranslationY(Math.max(0, Math.min(y, height - 1)) - tip);
        setVisibility(VISIBLE);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int save = canvas.save();
        canvas.scale(dp, dp);
        paint.setStyle(Paint.Style.STROKE);
        paint.setColor(0xff071326);
        canvas.drawPath(arrow, paint);
        paint.setStyle(Paint.Style.FILL);
        paint.setColor(0xffffffff);
        canvas.drawPath(arrow, paint);
        canvas.restoreToCount(save);
    }
}
