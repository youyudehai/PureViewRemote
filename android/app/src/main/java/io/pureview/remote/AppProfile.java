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
import java.util.concurrent.Executors;

import static io.pureview.remote.MainActivity.WRAP;

/** This device's PureView profile. Microsoft login has no stable user identity claim. */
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
    private Details details = DEFAULT;
    private int pending;
    private boolean closed;

    AppProfile(MainActivity ui) {
        this.ui = ui;
        update(null, "无法读取本机资料。");
    }

    View card() {
        HomeTheme theme = ui.theme();
        LinearLayout card = ui.stack(false);
        GradientDrawable background = ui.shape(theme.paper, 20);
        background.setStroke(ui.dp(1), theme.edge);
        card.setBackground(background);
        int pad = ui.dp(16);
        card.setPadding(pad, pad, pad, pad);

        FrameLayout portrait = new FrameLayout(ui);
        ImageView photo = new ImageView(ui);
        photo.setScaleType(ImageView.ScaleType.CENTER_CROP);
        photo.setBackground(ui.shape(theme.tint, 36));
        photo.setClipToOutline(true);
        if (details.photo == null) photo.setImageResource(R.drawable.profile_avatar);
        else photo.setImageBitmap(details.photo);
        portrait.addView(photo, ui.dp(72), ui.dp(72));
        ImageView badge = new ImageView(ui);
        badge.setImageResource(R.drawable.profile_camera);
        badge.setScaleType(ImageView.ScaleType.CENTER);
        GradientDrawable circle = ui.shape(theme.primary, 15);
        circle.setStroke(ui.dp(2), theme.paper);
        badge.setBackground(circle);
        portrait.addView(badge, new FrameLayout.LayoutParams(ui.dp(30), ui.dp(30), Gravity.BOTTOM | Gravity.END));
        portrait.setContentDescription("更换头像");
        portrait.setFocusable(true);
        portrait.setOnClickListener(v -> changePhoto());
        portrait.setEnabled(pending == 0);
        card.addView(portrait, ui.dp(76), ui.dp(76));

        LinearLayout identity = ui.stack(true);
        identity.setPadding(ui.dp(14), 0, 0, 0);
        TextView title = ui.label(details.name, 21, theme.ink, true);
        title.setSingleLine();
        title.setEllipsize(TextUtils.TruncateAt.END);
        Drawable pencil = ui.getDrawable(R.drawable.profile_pencil).mutate();
        pencil.setTint(theme.accent);
        title.setCompoundDrawablesRelativeWithIntrinsicBounds(null, null, pencil, null);
        title.setCompoundDrawablePadding(ui.dp(8));
        title.setContentDescription("修改昵称");
        title.setFocusable(true);
        title.setMinHeight(ui.dp(48));
        title.setGravity(Gravity.CENTER_VERTICAL);
        title.setOnClickListener(v -> editName());
        title.setEnabled(pending == 0);
        identity.addView(title, WRAP, WRAP);
        identity.addView(ui.label("仅在本机显示，不修改微软账号", 13, theme.muted, false));
        card.addView(identity, new LinearLayout.LayoutParams(0, WRAP, 1));
        return card;
    }

    private void editName() {
        if (pending != 0 || closed) return;
        EditText field = ui.field("请输入昵称", false, LIMIT * 2);
        field.setSingleLine();
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PERSON_NAME);
        field.setText(details.name);
        field.selectAll();
        LinearLayout body = ui.stack(true);
        body.setPadding(ui.dp(20), ui.dp(12), ui.dp(20), 0);
        ui.add(body, field, 0);
        ui.add(body, ui.label("最多 20 个字符，仅保存在本机。", 13, ui.theme().muted, false), 8);
        AlertDialog window = new AlertDialog.Builder(ui, ui.theme().dialogTheme)
                .setTitle("修改昵称").setView(body).setNegativeButton("取消", null)
                .setPositiveButton("保存", null).create();
        ui.present(window);
        window.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(v -> {
            String name = nickname(field.getText().toString());
            if (name == null) {
                field.setError("请输入 1 到 20 个可见字符");
                return;
            }
            window.dismiss();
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
        if (pending != 0 || closed) return;
        if (details.photo == null) { choosePhoto(); return; }
        ui.present(new AlertDialog.Builder(ui, ui.theme().dialogTheme).setTitle("更换头像")
                .setItems(new String[]{"选择照片", "恢复默认头像"}, (dialog, option) -> {
                    if (option == 0) choosePhoto();
                    else update(old -> new Details(old.name, null), "无法恢复默认头像，请重试。");
                }).setNegativeButton("取消", null).create());
    }

    private void choosePhoto() {
        Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("image/*");
        try {
            ui.startActivityForResult(pick, PICK);
        } catch (RuntimeException unavailable) {
            Toast.makeText(ui, "系统无法打开图片选择器。", Toast.LENGTH_SHORT).show();
        }
    }

    boolean result(int request, int result, Intent data) {
        if (request != PICK) return false;
        if (closed || result != Activity.RESULT_OK) return true;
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
        if (next != null) details = next;
        else Toast.makeText(ui, error, Toast.LENGTH_SHORT).show();
        ui.profileChanged();
    }

    void close() { closed = true; }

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
