package io.pureview.remote;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;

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

    AppUpdates(MainActivity ui) {
        this.ui = ui;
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
        if (version == null || !version.newerThan(BuildConfig.VERSION_NAME)) return;
        try {
            ui.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(version.downloadUrl()))
                    .addCategory(Intent.CATEGORY_BROWSABLE));
        } catch (RuntimeException unavailable) {
            Toast.makeText(ui, "没有可用的浏览器，无法打开 GitHub 下载链接。", Toast.LENGTH_LONG).show();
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
