package io.pureview.remote;

import android.content.Context;
import android.content.SharedPreferences;

import static io.pureview.remote.MobileQuality.Mode;

/** Local display and session defaults only. No identity, credentials or screenshot permission. */
final class SessionPreferences {
    enum Theme {
        SYSTEM("跟随系统"), LIGHT("浅色"), DARK("深色");
        final String text;
        Theme(String text) { this.text = text; }
    }

    final Theme theme;
    final Mode quality;
    final boolean trackpad, awake, stats;

    SessionPreferences(Theme theme, Mode quality, boolean trackpad, boolean awake, boolean stats) {
        this.theme = theme;
        this.quality = quality == Mode.RESYNC ? Mode.ORIGINAL : quality;
        this.trackpad = trackpad;
        this.awake = awake;
        this.stats = stats;
    }

    static final SessionPreferences DEFAULTS =
            new SessionPreferences(Theme.SYSTEM, Mode.ORIGINAL, true, true, true);

    boolean needsPreset() { return quality != Mode.ORIGINAL; }

    boolean light(boolean systemDark) {
        return theme == Theme.LIGHT || (theme == Theme.SYSTEM && !systemDark);
    }

    private static SharedPreferences storage(Context context) {
        return context.getSharedPreferences("remote_session_defaults", Context.MODE_PRIVATE);
    }

    // Remember only an explicit display choice, never gesture zoom or pan offsets.
    private static String fitKey(boolean landscape) {
        return landscape ? "fit_landscape" : "fit_portrait";
    }

    static int displayMode(Context context, boolean landscape) {
        try {
            int mode = storage(context).getInt(fitKey(landscape), TouchZoom.AUTO);
            if (mode >= TouchZoom.FILL && mode <= TouchZoom.AUTO) return mode;
        } catch (ClassCastException malformed) { /* Fall back to intelligent fit. */ }
        return TouchZoom.AUTO;
    }

    static void rememberDisplay(Context context, boolean landscape, int mode) {
        storage(context).edit().putInt(fitKey(landscape), mode).apply();
    }

    static int cursorSize(Context context) {
        try {
            int size = storage(context).getInt("cursor_size", CursorSize.DEFAULT);
            if (CursorSize.valid(size)) return size;
        } catch (ClassCastException malformed) { /* Use the adaptive default. */ }
        return CursorSize.DEFAULT;
    }

    static void rememberCursorSize(Context context, int size) {
        if (CursorSize.valid(size)) storage(context).edit().putInt("cursor_size", size).apply();
    }

    static void resetDisplay(Context context) {
        storage(context).edit().remove(fitKey(true)).remove(fitKey(false)).remove("cursor_size").apply();
    }

    // Store the base mode as well as the overlay. Folding the overlay later
    // should return to the last explicitly chosen mouse mode.
    static boolean shortcuts(Context ui) {
        try { return storage(ui).getBoolean("quick", false); }
        catch (ClassCastException malformed) { return false; }
    }

    static void rememberInput(Context ui, boolean pad, boolean quick) {
        storage(ui).edit().putBoolean("relative_input", pad).putBoolean("quick", quick).apply();
    }

    static void loadAnchor(Context ui, DockAnchor anchor) {
        SharedPreferences prefs = storage(ui);
        try { anchor.restore(prefs.getBoolean("dock_right", true), prefs.getFloat("dock_height", .35f)); }
        catch (ClassCastException ignored) { /* keep the initial safe location */ }
    }

    static void storeAnchor(Context ui, DockAnchor anchor) {
        storage(ui).edit().putBoolean("dock_right", anchor.right())
                .putFloat("dock_height", anchor.fraction()).apply();
    }

    static void resetInput(Context ui) {
        storage(ui).edit().remove("dock_right").remove("dock_height")
                .remove("quick").remove("relative_input").remove("trackpad").apply();
        QuickPad.resetLayout(ui);
    }

    static SessionPreferences read(Context context) {
        SharedPreferences prefs = storage(context);
        try {
            return new SessionPreferences(Theme.valueOf(prefs.getString("theme", Theme.SYSTEM.name())),
                    Mode.valueOf(prefs.getString("quality", Mode.ORIGINAL.name())),
                    prefs.getBoolean("relative_input", DEFAULTS.trackpad),
                    prefs.getBoolean("awake", DEFAULTS.awake),
                    prefs.getBoolean("stats", DEFAULTS.stats));
        } catch (ClassCastException | IllegalArgumentException malformed) {
            return DEFAULTS;
        }
    }

    void save(Context context) {
        storage(context).edit().putString("theme", theme.name()).putString("quality", quality.name())
                .putBoolean("relative_input", trackpad).putBoolean("awake", awake)
                .putBoolean("stats", stats).apply();
    }
}
