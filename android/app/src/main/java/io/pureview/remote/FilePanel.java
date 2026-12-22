package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.ContentResolver;
import android.content.SharedPreferences;
import android.content.Intent;
import android.content.res.AssetFileDescriptor;
import android.database.Cursor;
import android.net.Uri;
import android.os.CancellationSignal;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.OpenableColumns;
import android.text.TextUtils;
import android.view.DragAndDropPermissions;
import android.view.DragEvent;
import android.view.Gravity;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.Locale;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

import static io.pureview.remote.MainActivity.*;

/** The phone can only open one system-selected document or create a new one.
 * Remote names never become paths or URIs on the phone. */
final class FilePanel implements AutoCloseable {
    private static final int SEND = 9183, SAVE = 9184;
    private static final long PICK_LIMIT = 90_000;
    private final MainActivity ui;
    private final ControlScreen owner;
    private final RemoteSession session;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor(r -> new Thread(r, "PureView-Files"));
    private final AlertDialog dialog;
    private final TextView note, send, refresh, cancel;
    private final ProgressBar meter;
    private final LinearLayout rows;
    private final ScrollView scroll;
    private int picker;
    private long expires;
    private final Runnable expired = this::pickerExpired;
    private Job job;
    private FilePartial pending;
    private boolean listed;

    FilePanel(MainActivity ui, ControlScreen owner, RemoteSession session) {
        this.ui = ui;
        this.owner = owner;
        this.session = session;
        LinearLayout panel = ui.stack(true);
        panel.setPadding(ui.dp(20), ui.dp(16), ui.dp(20), ui.dp(8));
        LinearLayout actions = ui.stack(false);
        send = ui.button("发送到电脑", RemoteDeck.COBALT, WHITE, () -> {
            if (pending != null) pick(SAVE);
            else pick(SEND);
        });
        ui.share(actions, send);
        cancel = ui.button("取消", 0xff42283f, 0xffffb4bf, this::cancel);
        ui.share(actions, cancel);
        refresh = ui.button("刷新", SURFACE, WHITE, this::refresh);
        ui.share(actions, refresh);
        ui.add(panel, actions, 0);
        note = ui.label("", 14, FADED, false);
        note.setMaxLines(3);
        note.setEllipsize(TextUtils.TruncateAt.END);
        ui.add(panel, note, 8);
        meter = new ProgressBar(ui, null, android.R.attr.progressBarStyleHorizontal);
        meter.setMax(1000);
        ui.add(panel, meter, 3);
        ui.add(panel, ui.label("电脑文件  ·  PureView Remote / 发送", 13, BLUE, true), 8);
        rows = ui.stack(true);
        ui.add(panel, rows, 0);
        scroll = new ScrollView(ui);
        scroll.addView(panel, FILL, WRAP);
        scroll.setOnDragListener((v, event) -> drag(event));
        dialog = new AlertDialog.Builder(ui).setTitle("文件传输").setView(scroll)
                .setNeutralButton("清理接收缓存", null).setNegativeButton("收起", null).create();
        io.execute(() -> {
            try { FilePartial.clean(ui.getCacheDir(), false); } catch (IOException ignored) {}
        });
    }

    void show() {
        if (!dialog.isShowing()) {
            ui.present(dialog);
            dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener(v -> clearCache());
            toggleCleaning();
        }
        if (!listed && job == null && pending == null) refresh();
    }

    private void clearCache() {
        if (job != null || picker != 0 || pending != null) return;
        start("正在清理接收缓存…", task -> {
            task.failure = "清理失败，请稍后重试。";
            FilePartial.clean(ui.getCacheDir(), true);
            task.done(() -> success("已清理手机上未完成的接收缓存。"));
        });
    }

    boolean drag(DragEvent event) {
        if (job != null || picker != 0 || pending != null || !session.filesEnabled()) return false;
        if (event.getAction() != DragEvent.ACTION_DROP) return event.getClipDescription() != null;
        ClipData data = event.getClipData();
        Uri uri = data == null || data.getItemCount() != 1 ? null : data.getItemAt(0).getUri();
        DragAndDropPermissions grant = null;
        if (uri != null && "content".equals(uri.getScheme())) {
            try { grant = ui.requestDragAndDropPermissions(event); }
            catch (SecurityException ignored) {}
        }
        if (grant == null) {
            Toast.makeText(ui, "请拖入单个可读取文件，或点「发送到电脑」。", Toast.LENGTH_SHORT).show();
            return false;
        }
        send(uri, grant);
        show();
        return true;
    }

    private static String size(long bytes) {
        if (bytes < 1024) return bytes + " B";
        if (bytes < 1024 * 1024) return String.format(Locale.ROOT, "%.1f KB", bytes / 1024.0);
        return String.format(Locale.ROOT, "%.1f MB", bytes / 1048576.0);
    }

    private void status(String message, int color) {
        note.setText(message);
        note.setTextColor(color);
        boolean active = job != null || picker != 0;
        boolean waiting = pending != null && !active;
        send.setText(waiting ? "保存到手机" : "发送到电脑");
        send.setEnabled(!active);
        send.setAlpha(active ? .55f : 1f);
        refresh.setVisibility(!waiting && !active ? View.VISIBLE : View.GONE);
        cancel.setVisibility(waiting || active ? View.VISIBLE : View.GONE);
        cancel.setText(waiting ? "放弃保存" : "取消");
        meter.setVisibility(job == null ? View.GONE : View.VISIBLE);
        rows.setAlpha(waiting || active ? .5f : 1f);
        toggleCleaning();
    }

    private void toggleCleaning() {
        if (dialog.isShowing()) dialog.getButton(AlertDialog.BUTTON_NEUTRAL)
                .setVisibility(job == null && pending == null && picker == 0 ? View.VISIBLE : View.GONE);
    }

    private void refresh() {
        if (job != null || pending != null || picker != 0) return;
        listed = true;
        rows.removeAllViews();
        start("正在读取电脑文件…", task -> {
            FileTransfer.Listing listing;
            try (FileTransfer files = task.begin()) { listing = files.list(); }
            task.done(() -> {
                for (FileTransfer.Item entry : listing.items) {
                    TextView file = ui.button(entry.name + "    ·    " + size(entry.size), SURFACE, WHITE,
                            () -> receive(entry));
                    file.setGravity(Gravity.START | Gravity.CENTER_VERTICAL);
                    file.setMaxLines(2);
                    file.setEllipsize(TextUtils.TruncateAt.MIDDLE);
                    file.setCompoundDrawablesRelativeWithIntrinsicBounds(null, null,
                            ui.icon(R.drawable.remote_files, BLUE), null);
                    ui.add(rows, file, 6);
                }
                if (listing.more) ui.add(rows, ui.label(
                        "仅显示前 200 个文件，请在电脑上移走不再需要发送的文件后刷新。", 13, WARN, false), 8);
                String hint = listing.items.isEmpty() ? "电脑发送文件夹为空。" : "点选电脑文件即可接收。";
                if (session.filesResumable()) hint += "中断后重选同一文件可续传。";
                status(hint, FADED);
            });
        });
    }

    private void pick(int request) {
        if (picker != 0 || job != null) return;
        Intent intent = new Intent(request == SEND ? Intent.ACTION_OPEN_DOCUMENT : Intent.ACTION_CREATE_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("*/*");
        if (request == SAVE) intent.setType("application/octet-stream").putExtra(Intent.EXTRA_TITLE, pending.item.name);
        picker = request;
        expires = SystemClock.elapsedRealtime() + PICK_LIMIT;
        main.postDelayed(expired, PICK_LIMIT);
        try {
            ui.startActivityForResult(intent, request);
        } catch (RuntimeException unavailable) {
            picker = 0;
            main.removeCallbacks(expired);
            status("无法打开系统文件选择器。", WARN);
        }
    }

    boolean picking() { return picker != 0 && SystemClock.elapsedRealtime() < expires; }

    private void pickerExpired() {
        if (picker != 0) ui.disconnect(owner, "文件选择超时，已断开连接。");
    }

    boolean result(int request, int code, Intent data) {
        if (picker == 0 || picker != request) return false;
        if (!picking()) { pickerExpired(); return true; }
        main.removeCallbacks(expired);
        picker = 0;
        Uri uri = data == null ? null : data.getData();
        if (code != Activity.RESULT_OK) {
            status(pending == null ? "已取消选择。" : "文件已校验，点「保存到手机」可重新选位置。", FADED);
        } else if (uri == null || !"content".equals(uri.getScheme())) {
            status("无法使用所选文件或位置，请重新选择。", WARN);
        } else if (request == SEND) {
            send(uri, null);
        } else if (pending != null) {
            FilePartial verified = pending;
            start("正在保存…", task -> {
                task.failure = "保存失败，请检查剩余空间并重新选择位置。目标位置可能有未完成的文件。";
                try (OutputStream out = ui.getContentResolver().openOutputStream(uri, "wt")) {
                    if (out == null) throw new IOException();
                    verified.temp.seek(0);
                    byte[] buffer = new byte[FileTransfer.CHUNK];
                    long copied = 0;
                    while (copied < verified.item.size) {
                        if (task.stopped) throw new IOException();
                        int count = verified.temp.read(buffer);
                        if (count < 1) throw new IOException();
                        out.write(buffer, 0, count);
                        copied += count;
                        task.report(copied, verified.item.size);
                    }
                }
                task.done(() -> {
                    discard();
                    success("已保存到手机 · " + verified.item.name);
                });
            });
        }
        return true;
    }

    // Non-secret installation ID isolates partial uploads on a shared PC.
    private String senderId() throws IOException {
        SharedPreferences prefs = ui.getSharedPreferences("pv-file-transfer", Activity.MODE_PRIVATE);
        String sender = prefs.getString("sender", "");
        if (sender != null && sender.matches("[0-9a-f]{32}")) return sender;
        sender = UUID.randomUUID().toString().replace("-", "");
        if (!prefs.edit().putString("sender", sender).commit()) throw new IOException();
        return sender;
    }

    private void send(Uri uri, DragAndDropPermissions grant) {
        start("正在准备文件…", task -> {
            ContentResolver storage = ui.getContentResolver();
            String saved;
            task.failure = "无法读取所选文件，请先下载到手机并确认可访问。";
            String[] columns = {OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE};
            String name;
            long size;
            try (Cursor info = storage.query(uri, columns, null, null, null, task.signal)) {
                if (info == null || !info.moveToFirst()) throw new IOException();
                int index = info.getColumnIndex(OpenableColumns.SIZE);
                name = info.getString(info.getColumnIndexOrThrow(OpenableColumns.DISPLAY_NAME));
                size = index < 0 || info.isNull(index) ? -1 : info.getLong(index);
            }
            try (AssetFileDescriptor file = storage.openAssetFileDescriptor(uri, "r", task.signal)) {
                if (file == null) throw new IOException();
                FileTransfer.Item item = new FileTransfer.Item(name, size < 0 ? file.getLength() : size);
                String sender = session.filesResumable() ? senderId() : null;
                try (InputStream input = file.createInputStream(); FileTransfer files = task.begin(sender)) {
                    task.failure = files.resumable ? "发送中断，请重选同一文件续传。" : "发送失败，请检查网络或重新选择文件。";
                    saved = files.put(item, input, task, () -> storage.openInputStream(uri));
                }
            }
            task.done(() -> success("已发送到电脑 · 接收 / " + saved));
        });
        job.grant = grant;
    }

    private void receive(FileTransfer.Item item) {
        if (pending != null || picker != 0 || job != null) return;
        start("正在接收 · " + item.name, task -> {
            boolean resume = session.filesResumable();
            FilePartial temp = FilePartial.open(ui.getCacheDir(), resume ? session.fileScope() : null, item);
            try {
                try (FileTransfer files = task.begin()) {
                    if (resume) task.failure = "接收中断，请重选同一文件续传。";
                    files.get(item, temp.temp, task);
                    temp.verified();
                }
            } catch (Exception failure) {
                temp.close();
                throw failure;
            }
            main.post(() -> {
                if (task != job) { temp.close(); return; }
                pending = temp;
                job = null;
                success("已校验 · 请选择保存位置");
                if (dialog.isShowing()) pick(SAVE);
            });
        });
    }

    private interface Work { void run(Job task) throws Exception; }

    private void start(String message, Work work) {
        if (job != null || picker != 0) return;
        Job task = new Job();
        job = task;
        meter.setIndeterminate(true);
        status(message, FADED);
        scroll.scrollTo(0, 0);
        task.future = io.submit(() -> {
            try { work.run(task); }
            catch (Exception failure) {
                String safe = failure instanceof FileTransfer.Problem ? failure.getMessage() : task.failure;
                task.done(() -> {
                    status(safe, WARN);
                    if (!dialog.isShowing()) Toast.makeText(ui, safe, Toast.LENGTH_SHORT).show();
                });
            }
        });
    }

    private final class Job implements FileTransfer.Progress {
        private volatile FileTransfer wire;
        private final CancellationSignal signal = new CancellationSignal();
        private Future<?> future;
        private String failure = "传输失败，请检查网络、文件权限和可用空间后重试。";
        private volatile boolean stopped;
        private long lastUpdate, sampleTime, sampleBytes, speed;
        private volatile boolean transferring;
        private boolean resumed;
        private DragAndDropPermissions grant;

        void releaseGrant() {
            if (grant != null) grant.release();
            grant = null;
        }

        FileTransfer begin() throws IOException { return begin(null); }

        FileTransfer begin(String sender) throws IOException {
            if (stopped) throw new IOException();
            wire = session.newTransfer(sender);
            if (stopped) { wire.close(); throw new IOException(); }
            return wire;
        }

        void done(Runnable next) {
            main.post(() -> {
                if (this != job) return;
                releaseGrant();
                job = null;
                next.run();
            });
        }

        @Override public void checking(long bytes) {
            main.post(() -> {
                if (this == job) note.setText("正在验证续传数据 · " + size(bytes));
            });
        }

        @Override public void started(long offset, long total) {
            transferring = true;
            resumed = offset > 0;
            sampleTime = SystemClock.elapsedRealtime();
            sampleBytes = offset;
            report(offset, total);
        }

        @Override public void report(long bytes, long total) {
            long now = SystemClock.elapsedRealtime();
            if (now - lastUpdate < 180 && bytes < total) return;
            lastUpdate = now;
            if (sampleTime != 0 && now - sampleTime >= 350) {
                speed = (bytes - sampleBytes) * 1000 / (now - sampleTime);
                sampleTime = now;
                sampleBytes = bytes;
            }
            String prefix = resumed ? "续传 · " : "";
            String suffix = speed > 0 ? " · " + size(speed) + "/s" : "";
            main.post(() -> {
                if (this != job || total == 0) return;
                meter.setIndeterminate(false);
                meter.setProgress((int)(bytes * 1000 / total));
                note.setText(prefix + size(bytes) + " / " + size(total) + " · " + bytes * 100 / total + "%" + suffix);
            });
        }
    }

    private void success(String message) {
        status(message, MINT);
        if (!dialog.isShowing()) Toast.makeText(ui, message, Toast.LENGTH_SHORT).show();
    }

    private void discard() {
        if (pending != null) pending.close();
        pending = null;
    }

    private void cancel() {
        boolean saving = pending != null && job != null;
        boolean resume = job != null && job.wire != null && job.wire.resumable && job.transferring;
        if (job != null) {
            job.stopped = true;
            job.future.cancel(true);
            job.signal.cancel();
            job.releaseGrant();
            FileTransfer wire = job.wire;
            if (wire != null) wire.close();
            job = null;
        }
        discard();
        status(saving ? "已取消保存，目标位置可能有未完成的文件。"
                : resume ? "已停止。重选同一文件可续传。" : "已取消。", FADED);
    }

    @Override public void close() {
        main.removeCallbacks(expired);
        cancel();
        io.shutdownNow();
        dialog.dismiss();
    }
}
