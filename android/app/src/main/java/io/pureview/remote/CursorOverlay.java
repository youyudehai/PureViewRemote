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
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Path arrow = new Path();
    private final float dp;
    private final float tip;

    CursorOverlay(Context context) {
        super(context);
        dp = getResources().getDisplayMetrics().density;
        tip = dp * 2;
        int size = Math.round(dp * 32);
        setLayoutParams(new FrameLayout.LayoutParams(size, size, Gravity.TOP | Gravity.LEFT));
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        setVisibility(INVISIBLE);
        setPivotX(tip);
        setPivotY(tip);
        arrow.moveTo(2, 2);
        arrow.lineTo(3, 24);
        arrow.lineTo(9, 18);
        arrow.lineTo(14, 29);
        arrow.lineTo(19, 27);
        arrow.lineTo(14, 16);
        arrow.lineTo(23, 16);
        arrow.close();
        paint.setStrokeJoin(Paint.Join.ROUND);
    }

    /** Mirror at the far edges so the arrow stays visible without moving its hotspot. */
    void place(float x, float y, int width, int height) {
        if (width <= 0 || height <= 0 || !Float.isFinite(x) || !Float.isFinite(y)) {
            setVisibility(INVISIBLE);
            return;
        }
        setScaleX(x + 25 * dp >= width ? -1f : 1f);
        setScaleY(y + 30 * dp >= height ? -1f : 1f);
        setTranslationX(Math.max(0, Math.min(x, width - 1)) - tip);
        setTranslationY(Math.max(0, Math.min(y, height - 1)) - tip);
        setVisibility(VISIBLE);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int save = canvas.save();
        canvas.scale(dp, dp);
        paint.setStyle(Paint.Style.STROKE);
        paint.setStrokeWidth(3.2f);
        paint.setColor(0xff071326);
        canvas.drawPath(arrow, paint);
        paint.setStyle(Paint.Style.FILL);
        paint.setColor(0xffffffff);
        canvas.drawPath(arrow, paint);
        canvas.restoreToCount(save);
    }
}
