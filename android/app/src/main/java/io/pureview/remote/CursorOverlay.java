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
    private int pixels;
    private float tip, unit, right;

    CursorOverlay(Context context) {
        super(context);
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        setVisibility(INVISIBLE);
        // Vector coordinates relative to the exact click point.
        arrow.moveTo(0, 0);
        arrow.lineTo(0, 13.5f);
        arrow.lineTo(4, 10);
        arrow.lineTo(7, 16);
        arrow.lineTo(10, 14.5f);
        arrow.lineTo(7, 8.5f);
        arrow.lineTo(13, 8.5f);
        arrow.close();
        paint.setStrokeJoin(Paint.Join.ROUND);
        resize(CursorSize.DEFAULT, 0, 0, 0, 0);
    }

    void resize(int size, int sourceW, int sourceH, int fitW, int fitH) {
        int next = CursorSize.height(size, getResources().getDisplayMetrics().density,
                sourceW, sourceH, fitW, fitH);
        if (next == pixels) return;
        pixels = next;
        // The fill covers the inner half of the stroke. Leave a full pixel
        // outside even on mdpi, plus a transparent pixel for antialiasing.
        float border = Math.max(1f, pixels / 16f);
        unit = (pixels - 2 * border) / 16f;
        tip = 1f + border;
        right = 13f * unit + 2 * border;
        paint.setStrokeWidth(2 * border / unit);
        setPivotX(tip);
        setPivotY(tip);
        setLayoutParams(new FrameLayout.LayoutParams(pixels + 2, pixels + 2, Gravity.TOP | Gravity.LEFT));
        invalidate();
    }

    /** Mirror at the far edges so the arrow stays visible without moving its hotspot. */
    void place(float x, float y, int width, int height) {
        if (width <= 0 || height <= 0 || !Float.isFinite(x) || !Float.isFinite(y)) {
            setVisibility(INVISIBLE);
            return;
        }
        setScaleX(x + right >= width ? -1f : 1f);
        setScaleY(y + pixels >= height ? -1f : 1f);
        setTranslationX(Math.max(0, Math.min(x, width - 1)) - tip);
        setTranslationY(Math.max(0, Math.min(y, height - 1)) - tip);
        setVisibility(VISIBLE);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int save = canvas.save();
        canvas.translate(tip, tip);
        canvas.scale(unit, unit);
        paint.setStyle(Paint.Style.STROKE);
        paint.setColor(0xff071326);
        canvas.drawPath(arrow, paint);
        paint.setStyle(Paint.Style.FILL);
        paint.setColor(0xffffffff);
        canvas.drawPath(arrow, paint);
        canvas.restoreToCount(save);
    }
}
