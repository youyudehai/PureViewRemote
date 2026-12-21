package io.pureview.remote;

import android.content.Context;
import android.content.res.Configuration;

import static io.pureview.remote.MainActivity.*;

/** Shared palette for the device list, connection form, account and settings. */
final class HomeTheme {
    final boolean light;
    final int background, paper, ink, muted, accent, tint, edge, warning, primary, dialogTheme;

    static HomeTheme of(Context context) {
        int mode = context.getResources().getConfiguration().uiMode;
        boolean dark = (mode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        return new HomeTheme(SessionPreferences.read(context).light(dark));
    }

    private HomeTheme(boolean light) {
        this.light = light;
        background = light ? 0xfff5f7fc : BG;
        paper = light ? 0xffffffff : PANEL;
        ink = light ? 0xff162342 : WHITE;
        muted = light ? 0xff586886 : FADED;
        accent = light ? 0xff364fcc : BLUE;
        tint = light ? 0xffe7edff : SURFACE;
        edge = light ? 0xffe1e7f2 : SURFACE;
        warning = light ? 0xffa44619 : WARN;
        primary = light ? 0xff4055d8 : PRIMARY;
        dialogTheme = light ? android.R.style.Theme_Material_Light_Dialog_Alert
                : android.R.style.Theme_Material_Dialog_Alert;
    }
}
