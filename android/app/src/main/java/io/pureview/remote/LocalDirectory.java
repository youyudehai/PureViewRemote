package io.pureview.remote;

import android.content.ClipData;
import android.content.ContentResolver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.UriPermission;
import android.database.Cursor;
import android.net.Uri;
import android.provider.DocumentsContract;
import android.provider.OpenableColumns;

import java.io.IOException;
import java.io.InputStream;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Read explicitly selected account documents through Android's storage access framework. */
public final class LocalDirectory {
    private static final int READ = Intent.FLAG_GRANT_READ_URI_PERMISSION;
    private static final int MAX_FILES = 64 + 128;
    private static final String INVALID = "请选择账号目录中的 .pvlist 文件，可同时选择 .pvlink 文件。";
    private static final String UNAVAILABLE = "无法读取设备文件，请检查 OneDrive 同步状态并重新选择。";
    private static final String NO_GRANT = "无法保留文件读取权限，请从支持持久授权的文件提供方重新选择。";
    private final Documents docs;

    public LocalDirectory(Context context) {
        this(new AndroidDocuments(context.getApplicationContext()));
    }

    LocalDirectory(Documents docs) { this.docs = docs; }

    public static Intent picker() {
        return new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE)
                .setType("*/*")
                .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
                .addFlags(READ | Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION);
    }

    public boolean enabled() { return !docs.files().isEmpty(); }

    public List<DeviceList.Device> attach(Intent result) throws IOException {
        Set<String> files = new LinkedHashSet<>();
        try {
            if (result == null || (result.getFlags() & READ) == 0) throw new IOException(NO_GRANT);
            if (result.getData() != null) files.add(result.getData().toString());
            ClipData clip = result.getClipData();
            if (clip != null) {
                if (clip.getItemCount() > MAX_FILES) throw new IOException(INVALID);
                for (int i = 0; i < clip.getItemCount(); i++) {
                    Uri uri = clip.getItemAt(i).getUri();
                    if (uri == null) throw new IOException(INVALID);
                    files.add(uri.toString());
                }
            }
        } catch (RuntimeException badResult) {
            throw new IOException(INVALID);
        }
        return replace(files);
    }

    // Keep the previous selection until the full replacement parses and all
    // required read grants are durable. Never claim another feature's grants.
    synchronized List<DeviceList.Device> replace(Set<String> files) throws IOException {
        List<DeviceList.Device> devices = read(files);
        Set<String> previousFiles = docs.files(), previous = docs.owned();
        Set<String> acquired = new HashSet<>();
        try {
            Set<String> granted = docs.persisted();
            for (String uri : files) {
                if (!granted.contains(uri)) {
                    docs.take(uri);
                    acquired.add(uri);
                }
            }
            Set<String> owned = new HashSet<>(previous);
            owned.retainAll(files);
            owned.addAll(acquired);
            if (!docs.persisted().containsAll(files)) throw new IOException(NO_GRANT);
            if (!docs.save(files, owned)) {
                // SharedPreferences updates its in-memory map even if the disk write fails.
                docs.save(previousFiles, previous);
                throw new IOException(NO_GRANT);
            }
        } catch (IOException | RuntimeException failed) {
            release(acquired, Collections.emptySet());
            throw new IOException(NO_GRANT);
        }
        release(previous, files);
        return devices;
    }

    public synchronized List<DeviceList.Device> refresh() throws IOException {
        return read(docs.files());
    }

    public synchronized void clear() {
        Set<String> owned = docs.owned();
        docs.save(Collections.emptySet(), Collections.emptySet());
        release(owned, Collections.emptySet());
    }

    private void release(Set<String> owned, Set<String> keep) {
        for (String uri : owned) {
            if (!keep.contains(uri)) {
                try { docs.release(uri); }
                catch (RuntimeException revoked) { /* Already removed or no longer installed. */ }
            }
        }
    }

    private List<DeviceList.Device> read(Set<String> files) throws IOException {
        if (files.isEmpty() || files.size() > MAX_FILES) throw new IOException(INVALID);
        Map<String, String> names = new LinkedHashMap<>();
        int lists = 0, links = 0;
        for (String uri : files) {
            if (!uri.startsWith("content://") || uri.contains("?") || uri.contains("#")) {
                throw new IOException(INVALID);
            }
            String name;
            try { name = docs.name(uri); }
            catch (RuntimeException failed) { throw new IOException(UNAVAILABLE); }
            if (name == null || !DeviceList.accepts(name) || names.put(name, uri) != null) {
                throw new IOException(INVALID);
            }
            if (name.endsWith(".pvlist")) lists++;
            else links++;
        }
        if (lists == 0) throw new IOException(INVALID);
        if (lists > 64 || links > 128) throw new IOException("最多选择 64 个列表和 128 个配对文件。");

        // Cloud providers may omit or misreport SIZE. Bound the actual stream
        // and reject an oversized document rather than parsing a truncated file.
        Map<String, byte[]> blobs = new LinkedHashMap<>();
        for (Map.Entry<String, String> entry : names.entrySet()) {
            String name = entry.getKey();
            try (InputStream in = docs.open(entry.getValue())) {
                blobs.put(name, bounded(in, name.endsWith(".pvlist") ? 65536 : 320));
            } catch (IOException | RuntimeException failed) {
                // Provider errors may contain private document IDs or account details.
                throw new IOException(UNAVAILABLE);
            }
        }
        return DeviceList.merge(blobs);
    }

    static byte[] bounded(InputStream in, int limit) throws IOException {
        if (in == null) throw new IOException(UNAVAILABLE);
        byte[] buffer = new byte[limit + 1];
        int size = 0;
        while (size <= limit) {
            int n = in.read(buffer, size, buffer.length - size);
            if (n < 0 && size > 0) return Arrays.copyOf(buffer, size);
            if (n <= 0) break;
            size += n;
        }
        throw new IOException(UNAVAILABLE);
    }

    interface Documents {
        Set<String> files();
        Set<String> owned();
        Set<String> persisted();
        boolean save(Set<String> files, Set<String> owned);
        String name(String uri);
        InputStream open(String uri) throws IOException;
        void take(String uri);
        void release(String uri);
    }

    private static final class AndroidDocuments implements Documents {
        private final Context context;
        private final ContentResolver resolver;
        private final SharedPreferences prefs;

        AndroidDocuments(Context context) {
            this.context = context;
            resolver = context.getContentResolver();
            prefs = context.getSharedPreferences("selected_documents", Context.MODE_PRIVATE);
        }

        public Set<String> files() { return prefs.getStringSet("files", Collections.emptySet()); }
        public Set<String> owned() { return prefs.getStringSet("owned", Collections.emptySet()); }

        public Set<String> persisted() {
            Set<String> result = new HashSet<>();
            for (UriPermission item : resolver.getPersistedUriPermissions()) {
                if (item.isReadPermission()) result.add(item.getUri().toString());
            }
            return result;
        }

        public boolean save(Set<String> files, Set<String> owned) {
            return prefs.edit().putStringSet("files", files).putStringSet("owned", owned).commit();
        }

        public String name(String value) {
            Uri uri = Uri.parse(value);
            if (!DocumentsContract.isDocumentUri(context, uri) || DocumentsContract.isTreeUri(uri)) return null;
            try (Cursor cursor = resolver.query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
                if (cursor == null || !cursor.moveToFirst()) return null;
                String name = cursor.getString(cursor.getColumnIndexOrThrow(OpenableColumns.DISPLAY_NAME));
                return cursor.moveToNext() ? null : name;
            }
        }

        public InputStream open(String uri) throws IOException { return resolver.openInputStream(Uri.parse(uri)); }
        public void take(String uri) { resolver.takePersistableUriPermission(Uri.parse(uri), READ); }
        public void release(String uri) { resolver.releasePersistableUriPermission(Uri.parse(uri), READ); }
    }
}
