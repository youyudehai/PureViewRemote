package io.pureview.remote;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Read-only projection of cloud_directory.account_merge and optional mobile pairing links. */
public final class DeviceList {
    private static final Pattern LIST = Pattern.compile("pva1-([0-9a-f]{32})\\.pvlist");
    // device_history.device_id strips PV, so a prefixed ID cannot be a canonical record key.
    private static final String ID = "(?!PV)[A-Z0-9]{4,32}";
    private static final Pattern DEVICE = Pattern.compile(ID);
    private static final Pattern LINK = Pattern.compile("pvm1-(" + ID + ")\\.pvlink");
    private static final int MAX_LISTS = 64, MAX_LINKS = 128;

    private DeviceList() {}

    public static final class Device {
        public final String id, label;
        /** Null when this PC hasn't published its mesh pairing link. */
        public final Pairing pairing;

        private Device(String id, String label, Pairing pairing) {
            this.id = id;
            this.label = label;
            this.pairing = pairing;
        }
    }

    public static boolean accepts(String filename) {
        return filename != null && (LIST.matcher(filename).matches() || LINK.matcher(filename).matches());
    }

    public static List<Device> merge(Map<String, byte[]> blobs) throws IOException {
        require(blobs != null && blobs.size() <= MAX_LISTS + MAX_LINKS);
        List<String> lists = new ArrayList<>();
        Map<String, Pairing> links = new HashMap<>();
        for (Map.Entry<String, byte[]> file : blobs.entrySet()) {
            String name = file.getKey();
            byte[] data = file.getValue();
            require(name != null && data != null && data.length > 0);
            Matcher link = LINK.matcher(name);
            if (link.matches()) {
                require(links.size() < MAX_LINKS && data.length <= 320);
                String id = link.group(1);
                String url = decode(data);
                // Pairing.parse permits whitespace for pasted links, never for a cloud file.
                require(url.equals(url.trim()));
                try {
                    Pairing pairing = Pairing.parse(url);
                    require(pairing.mesh && pairing.token.isEmpty() && pairing.deviceId.equals(id));
                    links.put(id, pairing);
                } catch (IllegalArgumentException malformed) {
                    throw invalid();
                }
            } else {
                require(LIST.matcher(name).matches() && lists.size() < MAX_LISTS && data.length <= 65_536);
                lists.add(name);
            }
        }

        // Ascending writer ID resolves equal counter / equal deletion status deterministically.
        Collections.sort(lists);
        Map<String, Row> rows = new TreeMap<>();
        for (String name : lists) {
            new Reader(decode(blobs.get(name))).mergeInto(name, rows);
        }
        List<Device> result = new ArrayList<>();
        for (Map.Entry<String, Row> entry : rows.entrySet()) {
            String id = entry.getKey(), label = entry.getValue().label;
            if (label != null) result.add(new Device(id, label, links.get(id)));
        }
        return Collections.unmodifiableList(result);
    }

    private static String decode(byte[] data) throws IOException {
        try {
            return StandardCharsets.UTF_8.newDecoder().decode(ByteBuffer.wrap(data)).toString();
        } catch (CharacterCodingException malformed) {
            throw invalid();
        }
    }

    private static IOException invalid() {
        return new IOException("设备列表或配对文件无效，请检查 OneDrive 文件和软件版本。");
    }

    private static void require(boolean ok) throws IOException {
        if (!ok) throw invalid();
    }

    // Match Python str.isprintable() and len(), including supplementary characters.
    private static boolean validLabel(String s) {
        if (s.isEmpty() || s.startsWith(" ") || s.endsWith(" ") || s.codePointCount(0, s.length()) > 32)
            return false;
        for (int pos = 0; pos < s.length();) {
            int cp = s.codePointAt(pos);
            pos += Character.charCount(cp);
            if (cp == ' ') continue;
            switch (Character.getType(cp)) {
                case Character.CONTROL, Character.FORMAT, Character.PRIVATE_USE, Character.SURROGATE,
                        Character.UNASSIGNED, Character.SPACE_SEPARATOR, Character.LINE_SEPARATOR,
                        Character.PARAGRAPH_SEPARATOR -> { return false; }
            }
        }
        return true;
    }

    private static final class Row {
        long seq;
        String label;
    }

    // Android's JSONObject silently replaces duplicate keys and coerces numeric literals.
    // Read just the three fixed object levels in schema v1, with no recursive JSON descent.
    private static final class Reader {
        private final String text;
        private int pos;

        Reader(String text) { this.text = text; }

        void mergeInto(String filename, Map<String, Row> rows) throws IOException {
            int fields = object(key -> {
                switch (key) {
                    case "schema" -> require("PureViewRemote/account-directory".equals(string()));
                    case "version" -> require(counter() == 1);
                    case "writer" -> require(filename.equals("pva1-" + string() + ".pvlist"));
                    case "records" -> object(id -> {
                        require(DEVICE.matcher(id).matches());
                        Row next = row(), old = rows.get(id);
                        // At equal sequence a removal wins even if the other writer sorts later.
                        if (old == null || next.seq > old.seq || (next.seq == old.seq && old.label != null))
                            rows.put(id, next);
                    });
                    default -> throw invalid();
                }
            });
            whitespace();
            require(fields == 4 && pos == text.length());
        }

        private Row row() throws IOException {
            Row row = new Row();
            int fields = object(key -> {
                switch (key) {
                    case "seq" -> row.seq = counter();
                    case "label" -> {
                        whitespace();
                        if (text.startsWith("null", pos)) pos += 4;
                        else {
                            row.label = string();
                            require(validLabel(row.label));
                        }
                    }
                    default -> throw invalid();
                }
            });
            require(fields == 2);
            return row;
        }

        private interface Field { void read(String key) throws IOException; }

        private int object(Field field) throws IOException {
            require(take('{'));
            if (take('}')) return 0;
            Set<String> seen = new HashSet<>();
            do {
                String key = string();
                require(seen.add(key) && take(':'));
                field.read(key);
            } while (take(','));
            require(take('}'));
            return seen.size();
        }

        private void whitespace() {
            while (pos < text.length() && " \t\r\n".indexOf(text.charAt(pos)) >= 0) pos++;
        }

        private boolean take(char expected) {
            whitespace();
            if (pos == text.length() || text.charAt(pos) != expected) return false;
            pos++;
            return true;
        }

        private long counter() throws IOException {
            whitespace();
            int start = pos;
            while (pos < text.length() && text.charAt(pos) >= '0' && text.charAt(pos) <= '9') pos++;
            require(pos > start && pos - start <= 19 && text.charAt(start) != '0');
            try {
                return Long.parseLong(text.substring(start, pos));
            } catch (NumberFormatException overflow) {
                throw invalid();
            }
        }

        private String string() throws IOException {
            require(take('"'));
            StringBuilder value = new StringBuilder();
            while (pos < text.length()) {
                char c = text.charAt(pos++);
                if (c == '"') return value.toString();
                require(c >= 0x20);
                if (c == '\\') {
                    require(pos < text.length());
                    c = text.charAt(pos++);
                    if (c == 'u') {
                        require(text.length() - pos >= 4);
                        int code = 0;
                        for (int i = 0; i < 4; ++i) {
                            char hex = text.charAt(pos++);
                            int digit = Character.digit(hex, 16);
                            require(hex < 128 && digit >= 0);
                            code = (code << 4) | digit;
                        }
                        c = (char) code;
                    } else {
                        // Escaped controls (\t, \n, etc.) are invalid in every schema field.
                        require(c == '"' || c == '\\' || c == '/');
                    }
                }
                value.append(c);
            }
            throw invalid();
        }
    }
}
