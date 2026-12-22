package io.pureview.remote;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.function.Consumer;

/** WSS input messages understood by PureViewServer._handle_binary_input and _handle_json_message. */
final class InputPackets {
    private InputPackets() {}

    private static int limit(int n, int max) {
        return Math.max(-max, Math.min(max, n));
    }

    private static byte[] pair(int command, int x, int y) {
        return new byte[]{(byte) command, (byte) (x >>> 8), (byte) x, (byte) (y >>> 8), (byte) y};
    }

    private static int coordinate(float position, int dimension) {
        float fraction = position / Math.max(1, dimension - 1);
        return Math.round(65535f * Math.min(1f, Math.max(0f, fraction)));
    }

    static byte[] absolute(float x, float y, int width, int height) {
        return pair(0x10, coordinate(x, width), coordinate(y, height));
    }

    static byte[] relative(int dx, int dy) {
        return pair(0x11, limit(dx, 32767), limit(dy, 32767));
    }

    static byte[] button(int button, boolean down) {
        return new byte[]{0x12, (byte) button, (byte) (down ? 1 : 0)};
    }

    static byte[] wheel(int dy) {
        return pair(0x13, 0, limit(dy, 1200));
    }

    // The host accepts browser deltaY, which is the inverse of Win32 wheel ticks.
    static byte[] padWheel(int windowsDelta) {
        return wheel(-limit(windowsDelta, 1200));
    }

    static JSONObject showDesktop() {
        return message("combo", "codes", new JSONArray().put("MetaLeft").put("KeyD"));
    }

    static JSONObject taskView() {
        return message("combo", "codes", new JSONArray().put("MetaLeft").put("Tab"));
    }

    enum EditKey {
        SELECT_ALL("全选", "KeyA"), COPY("复制", "KeyC"), PASTE("粘贴", "KeyV"), UNDO("撤销", "KeyZ");
        final String label, code;
        EditKey(String label, String code) { this.label = label; this.code = code; }
        JSONObject packet() {
            return message("combo", "codes", new JSONArray().put("ControlLeft").put(code));
        }
    }

    private static JSONObject message(String type, Object... fields) {
        try {
            JSONObject msg = new JSONObject().put("type", type);
            for (int i = 0; i < fields.length; i += 2) {
                msg.put((String) fields[i], fields[i + 1]);
            }
            return msg;
        } catch (JSONException impossible) {
            // Only constant field names, strings and booleans are used.
            throw new IllegalArgumentException(impossible);
        }
    }

    static JSONObject releaseAll() {
        return message("release_all");
    }

    static void key(String code, Consumer<JSONObject> send) {
        if (code == null || code.isEmpty()) return;
        send.accept(message("key", "code", code, "down", true));
        send.accept(message("key", "code", code, "down", false));
    }

    static void text(String text, Consumer<JSONObject> send) {
        if (text == null || text.isEmpty()) return;
        // The host batches Unicode input but dispatches Enter immediately.
        // Keep each newline between its surrounding text messages.
        String value = text.replace("\r\n", "\n").replace('\r', '\n');
        int start = 0;
        while (start < value.length()) {
            if (value.charAt(start) == '\n') {
                key("Enter", send);
                start++;
                continue;
            }
            int end = start;
            while (end < value.length() && end - start < 512 && value.charAt(end) != '\n') {
                end += Character.charCount(value.codePointAt(end));
            }
            send.accept(message("text", "text", value.substring(start, end)));
            start = end;
        }
    }
}
