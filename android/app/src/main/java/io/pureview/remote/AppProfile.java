package io.pureview.remote;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.ImageDecoder;
import android.graphics.Paint;
import android.graphics.RectF;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.media.ExifInterface;
import android.net.Uri;
import android.os.Build;
import android.os.SystemClock;
import android.text.InputType;
import android.text.TextUtils;
import android.util.AtomicFile;
import android.view.Gravity;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.io.FileNotFoundException;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.util.concurrent.Executor;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import static io.pureview.remote.MainActivity.WRAP;

/** Local details stay on disk. A cloud profile only lives in its current account session. */
final class AppProfile {
    static final int PICK = 9182;
    private static final int LIMIT = 20, EDGE = 384, MAX_INPUT = 16 * 1024 * 1024;
    // Serialize atomic writes with reads from a recreated activity, including picker results.
    private static final Executor IO = Executors.newSingleThreadExecutor();
    private static final class Details {
        final String name;
        final Bitmap photo;
        Details(String name, Bitmap photo) { this.name = name; this.photo = photo; }
    }
    private static final Details DEFAULT = new Details("PureView 用户", null);
    private final MainActivity ui;
    private Details local = DEFAULT, details = DEFAULT;
    private final ExecutorService network = Executors.newSingleThreadExecutor();
    private MicrosoftLogin login;
    private ProfileCloud.Snapshot record;
    private String warning = "";
    private long nextRead;
    private boolean cloud, busy, writing, renderedBusy;
    private volatile int generation;
    private int photoTicket = -1;
    private ProfileCloud.Snapshot photoRecord;
    private int pending;
    private boolean closed;

    AppProfile(MainActivity ui) {
        this.ui = ui;
        update(null, "无法读取本机资料。");
    }

    void bind(MicrosoftLogin login, boolean changed) {
        this.login = login;
        boolean enabled = login.enabled() && login.appFolder();
        if (changed || cloud != enabled) {
            generation++;
            cloud = enabled;
            record = null;
            details = cloud ? DEFAULT : local;
            busy = writing = renderedBusy = false;
            warning = "";
            nextRead = 0;
            photoRecord = null;
            photoTicket = -1;
        }
    }

    void sync(boolean force) {
        if (closed || !cloud || busy || photoTicket >= 0 || login.waiting() ||
                (!force && SystemClock.elapsedRealtime() < nextRead)) return;
        exchange(null);
    }

    private boolean editable() {
        return !closed && pending == 0 && (!cloud || (!busy && record != null && warning.isEmpty()));
    }

    private boolean valid(int ticket, ProfileCloud.Snapshot original) {
        return !closed && generation == ticket && original == record;
    }

    View card() {
        renderedBusy = busy;
        HomeTheme theme = ui.theme();
        LinearLayout card = ui.stack(false);
        LinearLayout cover = ui.stack(true);
        cover.setBackground(ui.shape(theme.primary, 22));
        cover.setClipToOutline(true);
        ui.add(cover, card, 0);
        card.setBackground(DeviceArt.panorama(ui));
        card.setMinimumHeight(ui.dp(136));
        card.setPadding(ui.dp(18), ui.dp(18), ui.dp(18), ui.dp(18));

        FrameLayout portrait = new FrameLayout(ui);
        ImageView photo = new ImageView(ui);
        photo.setScaleType(ImageView.ScaleType.CENTER_CROP);
        photo.setBackground(ui.shape(0xffffffff, 36));
        photo.setClipToOutline(true);
        if (details.photo == null) photo.setImageResource(R.drawable.profile_avatar);
        else photo.setImageBitmap(details.photo);
        portrait.addView(photo, ui.dp(72), ui.dp(72));
        ImageView badge = new ImageView(ui);
        badge.setImageResource(R.drawable.profile_camera);
        badge.setScaleType(ImageView.ScaleType.CENTER);
        GradientDrawable circle = ui.shape(theme.primary, 15);
        circle.setStroke(ui.dp(2), 0xffffffff);
        badge.setBackground(circle);
        portrait.addView(badge, new FrameLayout.LayoutParams(ui.dp(30), ui.dp(30), Gravity.BOTTOM | Gravity.END));
        portrait.setContentDescription("更换头像");
        portrait.setFocusable(true);
        portrait.setOnClickListener(v -> changePhoto());
        portrait.setEnabled(editable());
        card.addView(portrait, ui.dp(76), ui.dp(76));

        LinearLayout identity = ui.stack(true);
        identity.setPadding(ui.dp(14), 0, 0, 0);
        TextView title = ui.label(details.name, 21, 0xffffffff, true);
        title.setSingleLine();
        title.setEllipsize(TextUtils.TruncateAt.END);
        Drawable pencil = ui.getDrawable(R.drawable.profile_pencil).mutate();
        pencil.setTint(0xffffffff);
        title.setCompoundDrawablesRelativeWithIntrinsicBounds(null, null, pencil, null);
        title.setCompoundDrawablePadding(ui.dp(8));
        title.setContentDescription("修改昵称");
        title.setFocusable(true);
        title.setMinHeight(ui.dp(48));
        title.setGravity(Gravity.CENTER_VERTICAL);
        title.setOnClickListener(v -> editName());
        title.setEnabled(editable());
        identity.addView(title, WRAP, WRAP);
        String status = !cloud ? "仅本机可见" :
                busy && writing ? "正在保存到 OneDrive…" :
                record == null ? "正在读取 OneDrive 资料…" :
                record.itemId.isEmpty() ? "尚未设置云端资料" : "已同步至 OneDrive";
        if (warning.isEmpty()) identity.addView(ui.label(status, 13, MainActivity.WHITE, false));
        card.addView(identity, new LinearLayout.LayoutParams(0, WRAP, 1));
        card.addView(new View(ui), new LinearLayout.LayoutParams(0, 1, .40f));
        if (!cloud) return cover;
        LinearLayout group = ui.stack(true);
        ui.add(group, cover, 0);
        if (!warning.isEmpty()) ui.add(group, ui.label(warning, 14, theme.warning, false), 10);
        LinearLayout actions = ui.stack(false);
        if (local.photo != null || !DEFAULT.name.equals(local.name)) {
            TextView use = ui.button("使用本机资料", theme.tint, theme.accent, this::importLocal);
            use.setEnabled(editable());
            use.setAlpha(editable() ? 1 : .5f);
            ui.share(actions, use);
        }
        TextView retry = ui.button("重新读取", theme.tint, theme.accent, () -> {
            if (!busy) ui.refreshProfile();
        });
        retry.setEnabled(!busy);
        retry.setAlpha(busy ? .5f : 1f);
        ui.share(actions, retry);
        ui.add(group, actions, 8);
        return group;
    }

    private void importLocal() {
        if (!cloud || !editable()) return;
        int ticket = generation;
        ProfileCloud.Snapshot before = record;
        Details draft = local;
        ui.present(new AlertDialog.Builder(ui, ui.theme().dialogTheme)
                .setTitle("使用本机资料？")
                .setMessage("将本机昵称「" + draft.name + "」和头像同步到当前账号的 OneDrive，替换此账号原有的 PureView 资料。")
                .setNegativeButton("取消", null).setPositiveButton("保存并同步", (d, w) -> {
                    if (valid(ticket, before)) update(old -> draft, "");
                }).create());
    }

    private void editName() {
        if (!editable()) {
            Toast.makeText(ui, "请等待资料同步完成。", Toast.LENGTH_SHORT).show();
            return;
        }
        int ticket = generation;
        ProfileCloud.Snapshot before = record;
        EditText field = ui.field("请输入昵称", false, LIMIT * 2);
        field.setSingleLine();
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PERSON_NAME);
        field.setText(details.name);
        field.selectAll();
        LinearLayout body = ui.stack(true);
        body.setPadding(ui.dp(20), ui.dp(12), ui.dp(20), 0);
        ui.add(body, field, 0);
        ui.add(body, ui.label(cloud ? "最多 20 个字符，将同步到 OneDrive。" : "最多 20 个字符，仅保存在本机。", 13, ui.theme().muted, false), 8);
        AlertDialog window = new AlertDialog.Builder(ui, ui.theme().dialogTheme)
                .setTitle("修改昵称").setView(body).setNegativeButton("取消", null)
                .setPositiveButton(cloud ? "保存并同步" : "保存", null).create();
        ui.present(window);
        window.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String name = nickname(field.getText().toString());
            if (name == null) {
                field.setError("请输入 1 到 20 个可见字符");
                return;
            }
            window.dismiss();
            if (!valid(ticket, before)) {
                Toast.makeText(ui, "资料已更新，请核对后重新编辑。", Toast.LENGTH_SHORT).show();
                return;
            }
            if (!details.name.equals(name)) update(old -> new Details(name, old.photo), "无法保存昵称，请重试。");
        });
        field.setOnEditorActionListener((v, action, event) ->
                action == EditorInfo.IME_ACTION_DONE && window.getButton(AlertDialog.BUTTON_POSITIVE).performClick());
    }

    static String nickname(String raw) {
        if (raw == null) return null;
        String name = raw.replaceAll("^\\p{Zs}+|\\p{Zs}+$", "");
        if (name.codePointCount(0, name.length()) > LIMIT) return null;
        boolean visible = false;
        for (int i = 0; i < name.length();) {
            int point = name.codePointAt(i);
            i += Character.charCount(point);
            switch (Character.getType(point)) {
                case Character.CONTROL, Character.LINE_SEPARATOR, Character.PARAGRAPH_SEPARATOR,
                        Character.SURROGATE -> { return null; }
                case Character.FORMAT -> {
                    if (point != 0x200c && point != 0x200d) return null; // Allow joined scripts and emoji.
                }
                case Character.SPACE_SEPARATOR, Character.NON_SPACING_MARK, Character.ENCLOSING_MARK -> { }
                default -> visible = true;
            }
        }
        return visible ? name : null;
    }

    private void changePhoto() {
        if (!editable()) {
            Toast.makeText(ui, "请等待资料同步完成。", Toast.LENGTH_SHORT).show();
            return;
        }
        int ticket = generation;
        ProfileCloud.Snapshot before = record;
        if (details.photo == null) { choosePhoto(); return; }
        ui.present(new AlertDialog.Builder(ui, ui.theme().dialogTheme).setTitle("更换头像")
                .setItems(new String[]{"选择照片", "恢复默认头像"}, (dialog, option) -> {
                    if (!valid(ticket, before)) return;
                    if (option == 0) choosePhoto();
                    else update(old -> new Details(old.name, null), "无法恢复默认头像，请重试。");
                }).setNegativeButton("取消", null).create());
    }

    private void choosePhoto() {
        Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("image/*");
        try {
            photoTicket = generation;
            photoRecord = record;
            ui.startActivityForResult(pick, PICK);
        } catch (RuntimeException unavailable) {
            photoTicket = -1;
            photoRecord = null;
            Toast.makeText(ui, "系统无法打开图片选择器。", Toast.LENGTH_SHORT).show();
        }
    }

    boolean result(int request, int result, Intent data) {
        if (request != PICK) return false;
        int ticket = photoTicket;
        ProfileCloud.Snapshot before = photoRecord;
        photoTicket = -1;
        photoRecord = null;
        if (closed || result != Activity.RESULT_OK) return true;
        if (!valid(ticket, before)) {
            Toast.makeText(ui, "资料已变化，请重新选择头像。", Toast.LENGTH_SHORT).show();
            return true;
        }
        Uri uri = data == null ? null : data.getData();
        if (uri == null || !"content".equals(uri.getScheme()) || TextUtils.isEmpty(uri.getAuthority())) {
            Toast.makeText(ui, "未能读取照片，请重新选择。", Toast.LENGTH_SHORT).show();
            return true;
        }
        Context app = ui.getApplicationContext();
        update(old -> {
            try (InputStream in = app.getContentResolver().openInputStream(uri)) {
                return new Details(old.name, thumbnail(readImage(in, MAX_INPUT)));
            }
        }, "无法保存头像，请选择 16 MB 以内的有效图片。");
        return true;
    }

    private interface Edit { Details apply(Details old) throws IOException; }

    private void update(Edit edit, String error) {
        if (closed) return;
        if (cloud && edit != null) {
            if (!editable()) {
                Toast.makeText(ui, "资料同步中，请稍后再试。", Toast.LENGTH_SHORT).show();
                return;
            }
            exchange(edit);
            return;
        }
        pending++;
        Context app = ui.getApplicationContext();
        IO.execute(() -> {
            try {
                AtomicFile file = new AtomicFile(new File(app.getNoBackupFilesDir(), "profile-v1"));
                Details old = load(file);
                Details next = edit == null ? old : edit.apply(old);
                if (edit != null) save(file, next);
                ui.runOnUiThread(() -> done(next, null));
            } catch (IOException | RuntimeException | OutOfMemoryError failed) {
                ui.runOnUiThread(() -> done(null, error));
            }
        });
    }

    private void done(Details next, String error) {
        if (closed || ui.isFinishing() || ui.isDestroyed()) return;
        pending--;
        if (next != null) { local = next; if (!cloud) details = next; }
        else Toast.makeText(ui, error, Toast.LENGTH_SHORT).show();
        ui.profileChanged();
    }

    void close() {
        closed = true;
        generation++;
        network.shutdownNow();
    }

    private static byte[] jpeg(Bitmap bitmap) throws IOException {
        if (bitmap == null) return new byte[0];
        Bitmap square = Bitmap.createBitmap(192, 192, Bitmap.Config.ARGB_8888);
        try {
            Canvas canvas = new Canvas(square);
            canvas.drawColor(0xffffffff);
            canvas.drawBitmap(bitmap, null, new RectF(0, 0, 192, 192), new Paint(Paint.FILTER_BITMAP_FLAG));
            for (int quality : new int[]{88, 78, 65}) {
                ByteArrayOutputStream data = new ByteArrayOutputStream();
                if (square.compress(Bitmap.CompressFormat.JPEG, quality, data)
                        && data.size() > 0 && data.size() <= 45_000) return data.toByteArray();
            }
            throw new IOException();
        } finally { square.recycle(); }
    }

    private static Details decode(ProfileCloud.Snapshot snapshot) throws IOException {
        if (snapshot.itemId.isEmpty()) return DEFAULT;
        String name = nickname(snapshot.nickname);
        if (name == null || !name.equals(snapshot.nickname)) throw new IOException();
        byte[] data = snapshot.avatar;
        if (data.length == 0) return new Details(name, null);
        BitmapFactory.Options options = new BitmapFactory.Options();
        options.inJustDecodeBounds = true;
        BitmapFactory.decodeByteArray(data, 0, data.length, options);
        if (options.outWidth != 192 || options.outHeight != 192 ||
                !"image/jpeg".equals(options.outMimeType)) throw new IOException();
        Bitmap bitmap = BitmapFactory.decodeByteArray(data, 0, data.length);
        if (bitmap == null || bitmap.getWidth() != 192 || bitmap.getHeight() != 192) throw new IOException();
        return new Details(name, bitmap);
    }

    // The login worker owns token renewal. A profile request only borrows
    // the current access token and never saves a stale session on completion.
    private void exchange(Edit edit) {
        int ticket = generation;
        String version = login.sessionVersion();
        Details previous = details;
        ProfileCloud.Snapshot expected = record;
        busy = true;
        writing = edit != null;
        if (writing) ui.profileChanged();
        network.execute(() -> {
            try {
                MicrosoftLogin.Session session = login.load();
                if (!session.appFolder || !session.matchesProfile() || session.state.getNeedsTokenRefresh()) {
                    finish(ticket, null, null, "登录需要更新，请点「重新读取」。");
                    return;
                }
                String token = session.state.getAccessToken();
                if (token == null || !version.equals(login.sessionVersion())) throw new IOException();
                ProfileCloud.Snapshot next;
                if (edit == null) next = ProfileCloud.read(token, expected);
                else {
                    Details draft = edit.apply(previous);
                    byte[] avatar = draft.photo == previous.photo ? expected.avatar : jpeg(draft.photo);
                    if (ticket != generation || !version.equals(login.sessionVersion())) throw new IOException();
                    next = ProfileCloud.write(token, expected, draft.name, avatar);
                }
                if (!version.equals(login.sessionVersion())) throw new IOException();
                finish(ticket, next, next == expected ? previous : decode(next), "");
            } catch (ProfileCloud.Failure failure) {
                finish(ticket, null, null, failure.getMessage());
            } catch (Exception | OutOfMemoryError failure) {
                finish(ticket, null, null, edit == null ? "资料读取失败，请重新读取。" : "资料未能同步，请重新读取后重试。");
            }
        });
    }

    private void finish(int ticket, ProfileCloud.Snapshot snapshot, Details next, String error) {
        ui.runOnUiThread(() -> {
            if (closed || ticket != generation || ui.isDestroyed() || ui.isFinishing()) return;
            // A manual refresh can re-create disabled controls even when
            // OneDrive returns an unchanged version or repeats an error.
            boolean changed = renderedBusy || writing || !warning.equals(error) || (snapshot != null && snapshot != record);
            warning = error;
            busy = writing = false;
            nextRead = SystemClock.elapsedRealtime() + 60_000;
            if (snapshot != null) { record = snapshot; details = next; }
            if (changed) ui.profileChanged();
        });
    }

    private static Details load(AtomicFile file) throws IOException {
        try (DataInputStream in = new DataInputStream(file.openRead())) {
            String name = nickname(in.readUTF());
            Bitmap photo = in.readBoolean() ? BitmapFactory.decodeStream(in) : null;
            return new Details(name == null ? DEFAULT.name : name, photo);
        } catch (FileNotFoundException missing) {
            return DEFAULT;
        }
    }

    private static void save(AtomicFile file, Details details) throws IOException {
        FileOutputStream stream = file.startWrite();
        try {
            DataOutputStream out = new DataOutputStream(stream);
            out.writeUTF(details.name);
            out.writeBoolean(details.photo != null);
            // Only re-encoded pixels are persisted, never the URI, original bytes or EXIF.
            if (details.photo != null && !details.photo.compress(Bitmap.CompressFormat.PNG, 100, out))
                throw new IOException();
            out.flush();
            file.finishWrite(stream);
        } catch (IOException | RuntimeException | OutOfMemoryError failure) {
            file.failWrite(stream);
            throw failure;
        }
    }

    static byte[] readImage(InputStream in, int limit) throws IOException {
        if (in == null) throw new IOException();
        ByteArrayOutputStream data = new ByteArrayOutputStream();
        byte[] chunk = new byte[16384];
        int read;
        while ((read = in.read(chunk)) != -1) {
            if (read <= 0 || read > limit - data.size()) throw new IOException();
            data.write(chunk, 0, read);
        }
        if (data.size() == 0) throw new IOException();
        return data.toByteArray();
    }

    static int sample(int width, int height) {
        int longest = Math.max(width, height);
        if (width < 1 || height < 1 || longest > 32768 || (long)width * height > 268435456L)
            throw new IllegalArgumentException();
        int sample = 1;
        while (longest > 1536 * sample) sample *= 2;
        return sample;
    }

    private static Bitmap thumbnail(byte[] bytes) throws IOException {
        Bitmap source;
        int orientation = 1;
        if (Build.VERSION.SDK_INT >= 28) {
            // ImageDecoder honors EXIF rotations and mirror orientations automatically.
            source = ImageDecoder.decodeBitmap(ImageDecoder.createSource(ByteBuffer.wrap(bytes)),
                    (decoder, info, src) -> {
                        decoder.setAllocator(ImageDecoder.ALLOCATOR_SOFTWARE);
                        decoder.setTargetSampleSize(sample(info.getSize().getWidth(), info.getSize().getHeight()));
                    });
        } else {
            BitmapFactory.Options opts = new BitmapFactory.Options();
            opts.inJustDecodeBounds = true;
            BitmapFactory.decodeByteArray(bytes, 0, bytes.length, opts);
            opts.inSampleSize = sample(opts.outWidth, opts.outHeight);
            opts.inJustDecodeBounds = false;
            orientation = new ExifInterface(new ByteArrayInputStream(bytes))
                    .getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
            source = BitmapFactory.decodeByteArray(bytes, 0, bytes.length, opts);
        }
        if (source == null) throw new IOException();
        try {
            int width = source.getWidth(), height = source.getHeight();
            Bitmap cropped = Bitmap.createBitmap(EDGE, EDGE, Bitmap.Config.ARGB_8888);
            Canvas canvas = new Canvas(cropped);
            canvas.translate(EDGE / 2f, EDGE / 2f);
            if (orientation == 2 || orientation == 4 || orientation == 5 || orientation == 7)
                canvas.scale(-1f, 1f);
            canvas.rotate(switch (orientation) {
                case 3, 4 -> 180f;
                case 5, 6 -> 90f;
                case 7, 8 -> 270f;
                default -> 0f;
            });
            // Explicit destination bounds avoid implicit source-density scaling.
            float radius = EDGE / (2f * Math.min(width, height));
            float x = width * radius, y = height * radius;
            canvas.drawBitmap(source, null, new RectF(-x, -y, x, y), new Paint(Paint.FILTER_BITMAP_FLAG));
            return cropped;
        } finally {
            source.recycle();
        }
    }
}
