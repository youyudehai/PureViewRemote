package io.pureview.remote;

import android.os.Build;
import android.view.View;
import android.view.Window;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager.LayoutParams;

/** Full-bleed video is session-only. The three home pages still respect OS insets. */
@SuppressWarnings("deprecation")
final class ImmersiveMode {
    private final Window window;
    private final int previousFlags;
    private int previousCutout, previousBehavior;

    ImmersiveMode(Window window) {
        this.window = window;
        previousFlags = window.getDecorView().getSystemUiVisibility();
        if (Build.VERSION.SDK_INT >= 28) {
            previousCutout = window.getAttributes().layoutInDisplayCutoutMode;
            cutout(Build.VERSION.SDK_INT >= 30 ? LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
                    : LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES);
        }
        if (Build.VERSION.SDK_INT >= 30) {
            if (Build.VERSION.SDK_INT < 35) window.setDecorFitsSystemWindows(false);
            WindowInsetsController controller = window.getInsetsController();
            if (controller != null) previousBehavior = controller.getSystemBarsBehavior();
        }
        hide();
    }

    private void cutout(int mode) {
        if (Build.VERSION.SDK_INT < 28) return;
        LayoutParams params = window.getAttributes();
        params.layoutInDisplayCutoutMode = mode;
        window.setAttributes(params);
    }

    // Called again on focus regain, e.g. after dismissing the system keyboard.
    void hide() {
        if (Build.VERSION.SDK_INT >= 30) {
            WindowInsetsController controller = window.getInsetsController();
            if (controller == null) return;
            controller.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
            controller.hide(WindowInsets.Type.systemBars());
        } else {
            window.getDecorView().setSystemUiVisibility(previousFlags | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                    | View.SYSTEM_UI_FLAG_LAYOUT_STABLE | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_FULLSCREEN
                    | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION);
        }
    }

    void restore() {
        cutout(previousCutout);
        if (Build.VERSION.SDK_INT >= 30) {
            if (Build.VERSION.SDK_INT < 35) window.setDecorFitsSystemWindows(true);
            WindowInsetsController controller = window.getInsetsController();
            if (controller != null) {
                controller.setSystemBarsBehavior(previousBehavior);
                controller.show(WindowInsets.Type.systemBars());
            }
        } else window.getDecorView().setSystemUiVisibility(previousFlags);
    }
}
