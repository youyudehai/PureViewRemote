package io.pureview.remote;

import android.app.AlertDialog;
import android.content.ClipData;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import androidx.core.content.FileProvider;

import java.io.File;
import java.io.IOException;
import java.security.MessageDigest;

/** One visible, cancelable update. Android owns both source authorization and install confirmation. */
final class ApkInstaller {
    private final MainActivity ui;
    private final AndroidRelease version;
    private final ApkDownload download = new ApkDownload(AndroidRelease.client());
    private final Handler main = new Handler(Looper.getMainLooper());
    private final AlertDialog dialog;
    private final TextView status;
    private final ProgressBar progress;
    private File ready;
    private boolean waitingForPermission;
    private boolean closed;

    ApkInstaller(MainActivity ui, AndroidRelease version) {
        this.ui = ui;
        this.version = version;
        HomeTheme theme = ui.theme();
        LinearLayout body = ui.stack(true);
        body.setPadding(ui.dp(24), ui.dp(16), ui.dp(24), ui.dp(8));
        status = ui.label("正在确认正式版信息…", 15, theme.ink, false);
        ui.add(body, status, 0);
        progress = new ProgressBar(ui, null, android.R.attr.progressBarStyleHorizontal);
        progress.setIndeterminate(true);
        ui.add(body, progress, 12);
        dialog = new AlertDialog.Builder(ui, theme.dialogTheme)
                .setTitle("更新至 v" + version.version).setView(body)
                .setNegativeButton("取消", (d, which) -> close())
                .setPositiveButton("去设置", null)
                .setOnCancelListener(d -> close()).create();
        dialog.setCanceledOnTouchOutside(false);
    }

    void start() {
        ui.present(dialog);
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setVisibility(View.GONE);
        new Thread(() -> {
            try {
                File apk = download.fetch(ui.getCacheDir(), version, BuildConfig.VERSION_NAME,
                        percent -> main.post(() -> showProgress(percent)));
                verify(apk);
                main.post(() -> {
                    if (!visible()) return;
                    ready = apk;
                    resume();
                });
            } catch (ApkDownload.Invalid invalid) {
                main.post(() -> error(invalid.getMessage()));
            } catch (IOException | RuntimeException failed) {
                main.post(() -> error("无法下载更新。请检查网络和剩余存储空间后重试。"));
            }
        }, "PureView-DownloadUpdate").start();
    }

    private void showProgress(int percent) {
        if (!visible()) return;
        status.setText(percent == 100 ? "正在校验安装包和签名…" : "正在下载更新  " + percent + "%");
        progress.setIndeterminate(false);
        progress.setProgress(percent);
    }

    private void error(String message) {
        if (!visible()) return;
        status.setText(message);
        progress.setVisibility(View.GONE);
        dialog.getButton(AlertDialog.BUTTON_NEGATIVE).setText("关闭");
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setVisibility(View.GONE);
    }

    private boolean visible() {
        return !closed && !ui.isDestroyed() && !ui.isFinishing() && dialog.isShowing();
    }

    void close() {
        closed = true;
        download.cancel();
        if (dialog.isShowing()) dialog.dismiss();
    }

    String waitingTag() {
        return waitingForPermission && visible() ? version.tag : null;
    }

    // Called on completion and on return from the per-source settings screen.
    void resume() {
        if (ready == null || !visible() || !ui.canInstallUpdate(dialog)) return;
        waitingForPermission = false;
        try {
            if (!ui.getPackageManager().canRequestPackageInstalls()) {
                status.setText("安装包已验证。请在系统设置中允许 PureView 安装来自此来源的应用，返回后确认更新。");
                progress.setVisibility(View.GONE);
                TextView grant = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
                grant.setVisibility(View.VISIBLE);
                grant.setOnClickListener(v -> authorize());
                return;
            }
            Uri apk = FileProvider.getUriForFile(ui, ui.getPackageName() + ".updates", ready);
            Intent intent = new Intent(Intent.ACTION_INSTALL_PACKAGE)
                    .setDataAndType(apk, "application/vnd.android.package-archive")
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
            intent.setClipData(ClipData.newRawUri("PureView Remote", apk));
            ui.startActivity(intent);
            close();
        } catch (RuntimeException unavailable) {
            ready = null;
            error("无法打开系统安装界面。请检查手机的应用安装限制后重试。");
        }
    }

    private void authorize() {
        if (!ui.canInstallUpdate(dialog)) return;
        waitingForPermission = true;
        try {
            ui.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.fromParts("package", ui.getPackageName(), null)));
        } catch (RuntimeException unavailable) {
            waitingForPermission = false;
            error("请在系统设置的「安装未知应用」中允许 PureView 后重试。");
        }
    }

    private static long code(PackageInfo info) {
        return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : info.versionCode;
    }

    private static byte[] signer(PackageInfo info) {
        Signature[] signatures = Build.VERSION.SDK_INT >= 28
                ? info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners()
                : info.signatures;
        return signatures != null && signatures.length == 1 && signatures[0] != null
                ? signatures[0].toByteArray() : null;
    }

    static boolean compatible(String packageName, long code, byte[] signer, String expectedVersion,
                              String apkName, long apkCode, byte[] apkSigner, String apkVersion) {
        return packageName.equals(apkName) && expectedVersion.equals(apkVersion) && apkCode > code
                && signer != null && signer.length > 0 && apkSigner != null
                && MessageDigest.isEqual(signer, apkSigner);
    }

    private void verify(File apk) throws ApkDownload.Invalid {
        PackageManager pm = ui.getPackageManager();
        int flags = Build.VERSION.SDK_INT >= 28 ? PackageManager.GET_SIGNING_CERTIFICATES
                : PackageManager.GET_SIGNATURES;
        try {
            PackageInfo current = pm.getPackageInfo(ui.getPackageName(), flags);
            PackageInfo candidate = pm.getPackageArchiveInfo(apk.getAbsolutePath(), flags);
            if (candidate != null && compatible(current.packageName, code(current), signer(current),
                    version.version, candidate.packageName, code(candidate), signer(candidate),
                    candidate.versionName)) return;
        } catch (PackageManager.NameNotFoundException | RuntimeException ignored) {
            // Reject unverifiable APKs without exposing paths, URLs or exception details.
        }
        apk.delete();
        throw new ApkDownload.Invalid();
    }
}
