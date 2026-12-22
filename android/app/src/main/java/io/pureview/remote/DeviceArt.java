package io.pureview.remote;

import android.graphics.Rect;
import android.graphics.drawable.ColorDrawable;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.LayerDrawable;

/** Local artwork. A stable landscape per device, never a remote screenshot. */
final class DeviceArt extends LayerDrawable {
    private static final int COBALT = 0xff214ab6;
    private final boolean wideText;

    static DeviceArt panorama(MainActivity ui) {
        return new DeviceArt(ui, R.drawable.device_summit, COBALT, true);
    }

    static DeviceArt forDevice(MainActivity ui, String id) {
        int hash = id.hashCode();
        return switch ((hash ^ (hash >>> 16)) & 3) {
            case 0 -> new DeviceArt(ui, R.drawable.device_coast, 0xff1b539d);
            case 1 -> new DeviceArt(ui, R.drawable.device_forest, 0xff0d5c73);
            case 2 -> (hash & 8) == 0 ? new DeviceArt(ui, R.drawable.device_summit, COBALT)
                    : new DeviceArt(ui, R.drawable.device_moon, 0xff2c326f);
            default -> new DeviceArt(ui, R.drawable.device_dusk, 0xff493880);
        };
    }

    private DeviceArt(MainActivity ui, int scene, int shade) {
        this(ui, scene, shade, false);
    }

    private DeviceArt(MainActivity ui, int scene, int shade, boolean wideText) {
        super(new Drawable[]{new ColorDrawable(shade), ui.getDrawable(scene).mutate(),
                new GradientDrawable(GradientDrawable.Orientation.LEFT_RIGHT,
                        new int[]{shade, shade, shade & 0x00ffffff}),
                new GradientDrawable(GradientDrawable.Orientation.TL_BR, ui.theme().light
                        ? new int[]{0x2234b4ff, 0x00122370, 0x13112356}
                        : new int[]{0x35102058, 0x30142550, 0x2210234a})});
        this.wideText = wideText;
    }

    @Override protected void onBoundsChange(Rect bounds) {
        super.onBoundsChange(bounds);
        // Fit a wide scene on the right without stretching the moon on tablets.
        // Keep the left half opaque enough for both the name and the device code.
        Drawable landscape = getDrawable(1);
        int width = Math.min(bounds.width(), Math.round((float) bounds.height()
                * landscape.getIntrinsicWidth() / landscape.getIntrinsicHeight()));
        int left = bounds.right - width;
        landscape.setBounds(left, bounds.top, bounds.right, bounds.bottom);
        int fadeEnd = wideText ? bounds.right : bounds.right - width / 3;
        int fadeStart = Math.max(left, bounds.left + bounds.width() * (wideText ? 60 : 46) / 100);
        // The first half of this three-stop gradient is opaque. Cover the
        // entire scene edge, even when text scaling makes the card very tall.
        int veilLeft = Math.min(left, 2 * fadeStart - fadeEnd);
        getDrawable(2).setBounds(veilLeft, bounds.top, fadeEnd, bounds.bottom);
    }
}
