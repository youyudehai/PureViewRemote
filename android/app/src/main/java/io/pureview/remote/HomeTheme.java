package io.pureview.remote;

import android.content.Context;
import android.content.res.Configuration;

import static io.pureview.remote.MainActivity.*;

/** Shared palette for the device list, connection form, account and settings. */
final class HomeTheme {
    final boolean light;
    final int background, paper, ink, muted, accent, tint, edge, warning, primary, online, positive, dialogTheme;

    static HomeTheme of(Context context) {
        int mode = context.getResources().getConfiguration().uiMode;
        boolean dark = (mode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        return new HomeTheme(SessionPreferences.read(context).light(dark));
    }

    private HomeTheme(boolean light) {
        this.light = light;
        background = light ? 0xfff3f6fc : BG;
        paper = light ? 0xffffffff : PANEL;
        ink = light ? 0xff101d38 : WHITE;
        muted = light ? 0xff546583 : FADED;
        accent = light ? 0xff2a51d7 : BLUE;
        tint = light ? 0xffe6edff : SURFACE;
        edge = light ? 0xffdfe6f2 : SURFACE;
        warning = light ? 0xffb33d2d : WARN;
        primary = light ? 0xff315be9 : 0xff3b5fe5;
        online = light ? 0xff05866c : MINT;
        positive = light ? 0xffddf6ee : 0xff153c40;
        dialogTheme = light ? android.R.style.Theme_Material_Light_Dialog_Alert
                : android.R.style.Theme_Material_Dialog_Alert;
    }
}
