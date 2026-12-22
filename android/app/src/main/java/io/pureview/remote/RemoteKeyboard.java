package io.pureview.remote;

import android.app.AlertDialog;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.os.Build;
import android.text.Editable;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.view.Window;
import android.view.WindowManager.LayoutParams;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.EditText;
import android.widget.ImageButton;
import android.widget.LinearLayout;
import android.widget.TextView;

import static io.pureview.remote.MainActivity.*;
import static io.pureview.remote.RemoteDeck.*;

/** Keep IME composition local. Only explicit sends and remote key taps reach the PC. */
final class RemoteKeyboard {
    private RemoteKeyboard() {}

    @SuppressWarnings("deprecation")
    static void show(MainActivity ui, TouchController input) {
        if (ui.isFinishing() || ui.isDestroyed()) return;
        int width = Math.min(ui.dp(768), ui.getResources().getDisplayMetrics().widthPixels - ui.dp(20));
        // Even a 16:9, 320dp-tall phone should keep one row above its IME.
        boolean wide = width >= ui.dp(512);
        boolean compact = wide && width < ui.dp(592);
        EditText editor = ui.field(compact ? "输入文字" : "输入文字到电脑光标处", false, 2048);
        editor.setImeOptions(EditorInfo.IME_ACTION_NONE | EditorInfo.IME_FLAG_NO_ENTER_ACTION
                | EditorInfo.IME_FLAG_NO_FULLSCREEN | EditorInfo.IME_FLAG_NO_EXTRACT_UI
                | EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING);
        if (Build.VERSION.SDK_INT >= 30) {
            editor.setImportantForContentCapture(View.IMPORTANT_FOR_CONTENT_CAPTURE_NO_EXCLUDE_DESCENDANTS);
        }
        editor.setMaxLines(2);
        editor.setMinHeight(ui.dp(48));
        editor.setTextSize(15);
        editor.setGravity(Gravity.CENTER_VERTICAL | Gravity.START);
        editor.setPadding(ui.dp(12), ui.dp(6), ui.dp(12), ui.dp(6));
        GradientDrawable well = ui.shape(0xff09152b, 13);
        well.setStroke(ui.dp(1), 0xff496694);
        editor.setBackground(well);

        AlertDialog dialog = new AlertDialog(ui) {
            private boolean opening = true;

            @Override public void onWindowFocusChanged(boolean focused) {
                super.onWindowFocusChanged(focused);
                if (focused && opening) {
                    opening = false;
                    editor.requestFocus();
                    ui.getSystemService(InputMethodManager.class).showSoftInput(editor, InputMethodManager.SHOW_IMPLICIT);
                }
            }

            @Override protected void onStop() {
                editor.setText(null);
                super.onStop();
            }
        };
        LinearLayout bar = ui.stack(!wide);
        bar.setBackground(RemoteDeck.surface(ui));
        bar.setPadding(ui.dp(4), ui.dp(6), ui.dp(4), ui.dp(6));
        LinearLayout row = ui.stack(false);
        row.setBaselineAligned(false);
        ImageButton paste = icon(ui, R.drawable.home_paste, "从手机粘贴文字", () -> {
            editor.requestFocus();
            editor.onTextContextMenuItem(android.R.id.pasteAsPlainText);
        });
        row.addView(paste, ui.dp(48), ui.dp(48));
        row.addView(editor, new LinearLayout.LayoutParams(0, WRAP, 1));
        TextView send = ui.button("发送", COBALT, Color.WHITE, () -> {
            if (editor.length() == 0) return;
            input.text(editor.getText().toString());
            editor.setText(null);
            editor.requestFocus();
        });
        send.setContentDescription("发送文字到电脑");
        send.setMinWidth(ui.dp(68));
        send.setEnabled(false);
        send.setAlpha(.6f);
        editor.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int start, int count, int after) {}
            @Override public void onTextChanged(CharSequence s, int start, int before, int count) {}
            @Override public void afterTextChanged(Editable s) {
                send.setEnabled(s.length() > 0);
                send.setAlpha(send.isEnabled() ? 1f : .6f);
            }
        });
        LinearLayout.LayoutParams action = new LinearLayout.LayoutParams(WRAP, WRAP);
        action.setMarginStart(ui.dp(6));
        row.addView(send, action);

        LinearLayout keys = ui.stack(false);
        keys.setBaselineAligned(false);
        key(ui, keys, input, "Esc", "Escape");
        key(ui, keys, input, "Tab", "Tab");
        key(ui, keys, input, "退格", "Backspace");
        key(ui, keys, input, "回车", "Enter");
        ImageButton close = icon(ui, R.drawable.remote_close, "关闭键盘", dialog::dismiss);
        if (wide) {
            bar.addView(row, new LinearLayout.LayoutParams(0, WRAP, 1));
            LinearLayout.LayoutParams shortcuts = new LinearLayout.LayoutParams(ui.dp(compact ? 210 : 234), WRAP);
            shortcuts.setMarginStart(ui.dp(12));
            bar.addView(keys, shortcuts);
            bar.addView(close, ui.dp(48), ui.dp(48));
        } else {
            row.addView(close, ui.dp(48), ui.dp(48));
            ui.add(bar, row, 0);
            keys.setPadding(ui.dp(6), 0, ui.dp(6), 0);
            ui.add(bar, keys, 6);
        }
        dialog.setView(bar);
        Window window = dialog.getWindow();
        if (window == null) return;
        window.setGravity(Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL);
        window.setSoftInputMode(LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE | LayoutParams.SOFT_INPUT_ADJUST_RESIZE);
        window.setDimAmount(.2f);
        editor.requestFocus();
        // MainActivity owns dismissal on disconnect and restores immersive mode.
        ui.present(dialog);
        window.setBackgroundDrawable(new ColorDrawable(Color.TRANSPARENT));
        window.setLayout(width, WRAP);
    }

    private static ImageButton icon(MainActivity ui, int id, String label, Runnable action) {
        ImageButton button = new ImageButton(ui);
        button.setImageDrawable(ui.icon(id, SKY));
        button.setContentDescription(label);
        button.setTooltipText(label);
        button.setBackground(new RippleDrawable(ColorStateList.valueOf(0x33ffffff), ui.shape(0, 13), null));
        button.setOnClickListener(v -> action.run());
        return button;
    }

    private static void key(MainActivity ui, LinearLayout row, TouchController input, String label, String code) {
        TextView button = ui.button(label, 0xff1e3252, WHITE, () -> input.key(code));
        button.setContentDescription("电脑按键 " + label);
        button.setTextSize(14);
        button.setPadding(0, 0, 0, 0);
        ui.share(row, button);
    }
}
