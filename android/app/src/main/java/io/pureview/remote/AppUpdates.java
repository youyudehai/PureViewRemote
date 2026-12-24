package io.pureview.remote;

import android.content.Context;
import android.content.SharedPreferences;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;

import java.io.IOException;
import java.util.concurrent.TimeUnit;
import java.util.function.Consumer;

/** The device page and the settings sheet share one asynchronous check. */
final class AppUpdates {
    private static final long DAY = TimeUnit.DAYS.toMillis(1), HOUR = TimeUnit.HOURS.toMillis(1);
    private final MainActivity ui;
    private final SharedPreferences saved;
    private final Handler main = new Handler(Looper.getMainLooper());
    private AndroidRelease latest;
    private Thread worker;
    private Consumer<AndroidRelease> manual;
    private final Runnable automatic = this::autoCheck;

    private static final String WAITING = "installing-update";
    private ApkInstaller installer;
    private String interruptedGrant;

    AppUpdates(MainActivity ui, Bundle state) {
        this.ui = ui;
        interruptedGrant = state == null ? null : state.getString(WAITING);
        saved = ui.getSharedPreferences("app_updates", Context.MODE_PRIVATE);
        latest = AndroidRelease.parse(saved.getString("latest", ""));
    }

    AndroidRelease available() {
        return latest != null && latest.newerThan(BuildConfig.VERSION_NAME) ? latest : null;
    }

    AndroidRelease banner() {
        AndroidRelease next = available();
        return next != null && !next.version.equals(saved.getString("ignored", "")) ? next : null;
    }

    void ignore(AndroidRelease version) {
        saved.edit().putString("ignored", version.version).apply();
        ui.refreshUpdates();
    }

    void download(AndroidRelease version) {
        if (version == null || !version.newerThan(BuildConfig.VERSION_NAME) || !ui.canInstallUpdate(null)) return;
        if (installer != null) installer.close();
        pause();
        installer = new ApkInstaller(ui, version);
        installer.start();
    }

    void save(Bundle state) {
        if (installer != null) state.putString(WAITING, installer.waitingTag());
    }

    void resume() {
        if (installer != null) installer.resume();
        // Some ROMs recreate the activity when the user allows this source.
        // Recheck the official metadata, cached bytes and package before installing.
        if (interruptedGrant != null) {
            String tag = interruptedGrant;
            interruptedGrant = null;
            if (ui.deviceListVisible() && available() != null && latest.tag.equals(tag)) download(latest);
        }
    }

    static long remaining(long now, long last, boolean failed) {
        if (last <= 0 || now < last) return 0;
        return Math.max(0, (failed ? HOUR : DAY) - (now - last));
    }

    void schedule() {
        pause();
        if (worker != null || !ui.deviceListVisible()) return;
        long delay = remaining(System.currentTimeMillis(), saved.getLong("checked", 0),
                saved.getBoolean("failed", false));
        main.postDelayed(automatic, Math.max(2_500, delay));
    }

    void pause() { main.removeCallbacks(automatic); }

    void close() {
        pause();
        if (installer != null) installer.close();
        if (worker != null) worker.interrupt();
        manual = null;
    }

    private void autoCheck() {
        if (ui.deviceListVisible() && worker == null) check(null);
    }

    void check(Consumer<AndroidRelease> onComplete) {
        pause();
        if (onComplete != null) manual = onComplete;
        if (worker != null) return;
        worker = new Thread(() -> {
            try {
                ApkDownload.prune(ui.getCacheDir(), BuildConfig.VERSION_NAME);
                AndroidRelease result = AndroidRelease.latest();
                main.post(() -> finished(result));
            } catch (IOException | RuntimeException unavailable) {
                main.post(() -> finished(null));
            }
        }, "PureView-CheckUpdate");
        worker.start();
    }

    private void finished(AndroidRelease result) {
        worker = null;
        if (ui.isDestroyed() || ui.isFinishing()) return;
        SharedPreferences.Editor edit = saved.edit().putLong("checked", System.currentTimeMillis())
                .putBoolean("failed", result == null);
        if (result != null) {
            latest = result;
            edit.putString("latest", result.tag);
        }
        edit.apply();
        Consumer<AndroidRelease> callback = manual;
        manual = null;
        if (callback != null) callback.accept(result);
        ui.refreshUpdates();
        schedule();
    }
}
