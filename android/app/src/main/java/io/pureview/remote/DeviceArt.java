package io.pureview.remote;

import android.content.Context;
import android.graphics.drawable.GradientDrawable;
import android.widget.ImageView;

/** Local, stable decoration. No screenshots, network or device state. */
final class DeviceArt {
    private DeviceArt() {}

    static ImageView create(Context context, String deviceId) {
        int hash = deviceId.hashCode();
        int art = switch ((hash ^ (hash >>> 16)) & 3) {
            case 0 -> R.drawable.device_coast;
            case 1 -> R.drawable.device_forest;
            case 2 -> R.drawable.device_moon;
            default -> R.drawable.device_dusk;
        };
        ImageView view = new ImageView(context);
        GradientDrawable outline = new GradientDrawable();
        outline.setColor(0xffdae3f1);
        outline.setCornerRadius(12 * context.getResources().getDisplayMetrics().density);
        view.setBackground(outline);
        view.setClipToOutline(true);
        view.setScaleType(ImageView.ScaleType.CENTER_CROP);
        view.setImageResource(art);
        view.setImportantForAccessibility(ImageView.IMPORTANT_FOR_ACCESSIBILITY_NO);
        return view;
    }
}
