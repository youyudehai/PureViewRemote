package io.pureview.remote;

import android.content.Context;
import android.content.SharedPreferences;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Base64;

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
        this.quality = quality.persistable() ? quality : Mode.ORIGINAL;
        this.trackpad = trackpad;
        this.awake = awake;
        this.stats = stats;
    }

    static final SessionPreferences DEFAULTS =
            new SessionPreferences(Theme.SYSTEM, Mode.ORIGINAL, true, true, true);

    boolean light(boolean systemDark) {
        return theme == Theme.LIGHT || (theme == Theme.SYSTEM && !systemDark);
    }

    private static SharedPreferences storage(Context context) {
        return context.getSharedPreferences("remote_session_defaults", Context.MODE_PRIVATE);
    }

    private static final String DEVICE_QUALITY = "device_quality.";

    // A display preference can never be used as a pairing. Keep only a local
    // lookup key for the canonical ID, independent of the route or login.
    static String qualityKey(String deviceId) {
        if (deviceId == null || !deviceId.matches("[A-Z0-9]{4,32}")) return null;
        return DEVICE_QUALITY + digest(deviceId);
    }

    static String digest(String value) {
        try {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8));
            return Base64.getUrlEncoder().withoutPadding().encodeToString(hash);
        } catch (NoSuchAlgorithmException impossible) {
            throw new AssertionError(impossible);
        }
    }

    Mode qualityFor(Context ui, String deviceId) {
        String key = qualityKey(deviceId);
        if (key == null) return quality;
        try {
            Mode saved = Mode.valueOf(storage(ui).getString(key, quality.name()));
            return saved.persistable() ? saved : quality;
        } catch (IllegalArgumentException | ClassCastException malformed) {
            return quality;
        }
    }

    static void rememberQuality(Context ui, String deviceId, Mode choice) {
        if (choice == null || !choice.persistable()) return;
        String key = qualityKey(deviceId);
        if (key != null) storage(ui).edit().putString(key, choice.name()).apply();
    }

    // Changing the default only affects computers without a saved choice.
    // Clear device overrides only on an explicit settings reset.
    static void resetQuality(Context ui) {
        SharedPreferences prefs = storage(ui);
        SharedPreferences.Editor changes = prefs.edit().putString("quality", DEFAULTS.quality.name());
        for (String key : prefs.getAll().keySet()) {
            if (key.startsWith(DEVICE_QUALITY)) changes.remove(key);
        }
        changes.apply();
    }

    private static String viewportKey(String deviceId, boolean landscape) {
        String key = qualityKey(deviceId);
        return key == null ? null : key + "." + fitKey(landscape);
    }

    static String viewport(Context context, String deviceId, boolean landscape) {
        String key = viewportKey(deviceId, landscape);
        try { return key == null ? null : storage(context).getString(key, null); }
        catch (ClassCastException malformed) { return null; }
    }

    static void rememberViewport(Context context, String deviceId, boolean landscape, String value) {
        String key = viewportKey(deviceId, landscape);
        if (key != null) storage(context).edit().putString(key, value).apply();
    }

    static boolean convertHdr(Context context, String deviceId, String monitor) {
        String key = qualityKey(deviceId);
        if (key == null || monitor == null) return false;
        try { return storage(context).getBoolean(key + ".hdr." + monitor, false); }
        catch (ClassCastException malformed) { return false; }
    }

    static void rememberHdr(Context context, String deviceId, String monitor, boolean on) {
        String key = qualityKey(deviceId);
        if (key != null && monitor != null)
            storage(context).edit().putBoolean(key + ".hdr." + monitor, on).apply();
    }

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

    static int sensitivity(Context ui) {
        try {
            int percent = storage(ui).getInt("mouse_sensitivity", TouchGesture.DEFAULT_SPEED);
            if (TouchGesture.validSpeed(percent)) return percent;
        } catch (ClassCastException malformed) { /* Keep the original relative speed. */ }
        return TouchGesture.DEFAULT_SPEED;
    }

    static void rememberSensitivity(Context ui, int percent) {
        if (TouchGesture.validSpeed(percent)) storage(ui).edit().putInt("mouse_sensitivity", percent).apply();
    }

    static int deckTab(Context ui) {
        try { return storage(ui).getInt("deck_tab", 0); }
        catch (ClassCastException malformed) { return 0; }
    }

    static void rememberDeckTab(Context ui, int tab) {
        storage(ui).edit().putInt("deck_tab", tab).apply();
    }

    static boolean pinnedKeys(Context ui) {
        try { return storage(ui).getBoolean("pinned_keys", true); }
        catch (ClassCastException malformed) { return true; }
    }

    static void rememberPinnedKeys(Context ui, boolean visible) {
        storage(ui).edit().putBoolean("pinned_keys", visible).apply();
    }

    static void rememberAwake(Context ui, boolean awake) {
        storage(ui).edit().putBoolean("awake", awake).apply();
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

    static boolean preconnect(Context context) {
        try { return storage(context).getBoolean("preconnect", true); }
        catch (ClassCastException malformed) { return false; }
    }

    static boolean allowMetered(Context context) {
        try { return storage(context).getBoolean("preconnect_metered", false); }
        catch (ClassCastException malformed) { return false; }
    }

    static void rememberPreconnect(Context context, boolean enabled, boolean metered) {
        storage(context).edit().putBoolean("preconnect", enabled)
                .putBoolean("preconnect_metered", metered).apply();
    }

    static void resetInput(Context ui) {
        storage(ui).edit().remove("dock_right").remove("dock_height")
                .remove("quick").remove("pinned_keys").remove("deck_tab")
                .remove("relative_input").remove("trackpad").remove("mouse_sensitivity").apply();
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
