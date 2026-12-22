package io.pureview.remote;

import java.io.File;
import java.io.IOException;
import java.io.RandomAccessFile;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Comparator;
import java.util.concurrent.TimeUnit;

/** Private, bounded receive cache. A remote filename never determines a local path. */
final class FilePartial implements AutoCloseable {
    private static final long AGE = TimeUnit.DAYS.toMillis(7);
    private static final int COUNT = 4;
    private static File active;
    private final File path;
    final RandomAccessFile temp;
    final FileTransfer.Item item;

    private FilePartial(File path, FileTransfer.Item item) throws IOException {
        this.path = path;
        this.item = item;
        temp = new RandomAccessFile(path, "rw");
    }

    static synchronized FilePartial open(File cache, String peer, FileTransfer.Item item) throws IOException {
        if (active != null) throw new FileTransfer.Problem("上一项传输正在结束，请稍后重试。");
        File folder = new File(cache, "pv-receive");
        if (!folder.isDirectory() && !folder.mkdir()) throw new IOException();
        String identity = peer + "\0" + item.name + "\0" + item.size;
        String key = AuthProof.hex(FileTransfer.sha256().digest(identity.getBytes(StandardCharsets.UTF_8)), 32);
        File path = new File(folder, key + ".part");
        if (peer == null || path.length() > item.size || expired(path)) remove(path);
        prune(cache, path, item.size, false);
        if (folder.getUsableSpace() < item.size - path.length() + (16L << 20))
            throw new FileTransfer.Problem("手机缓存空间不足，请清理接收缓存。");
        FilePartial result = new FilePartial(path, item);
        active = path;
        if (peer == null) {
            try { result.verified(); } // An older host cannot resume. Unlink while open.
            catch (IOException error) { result.close(); throw error; }
        }
        return result;
    }

    private static boolean expired(File f) {
        long age = System.currentTimeMillis() - f.lastModified();
        return age > AGE || age < -TimeUnit.HOURS.toMillis(1);
    }

    private static void remove(File path) throws IOException {
        if (path.exists() && !path.delete()) throw new IOException();
    }

    static synchronized long clean(File cache, boolean clear) throws IOException {
        return prune(cache, active, active == null ? 0 : active.length(), clear);
    }

    private static long prune(File cache, File keep, long reserved, boolean clear) throws IOException {
        File[] paths = new File(cache, "pv-receive").listFiles(f -> f.getName().matches("[0-9a-f]{64}\\.part"));
        if (paths == null) return 0;
        Arrays.sort(paths, Comparator.comparingLong(File::lastModified).reversed());
        int count = keep == null ? 0 : 1;
        long retained = 0;
        for (File path : paths) {
            if (path.equals(keep)) continue;
            long size = path.length();
            if (clear || expired(path) || size == 0 || count >= COUNT || size > FileTransfer.LIMIT - reserved - retained) {
                remove(path);
            } else {
                retained += size;
                count++;
            }
        }
        return retained;
    }

    // The open descriptor remains usable for the save picker; verified data
    // cannot be retrieved from the cache after a crash, discard or sign-out.
    void verified() throws IOException { remove(path); }

    @Override public void close() {
        synchronized (FilePartial.class) {
            try { temp.close(); } catch (IOException ignored) {}
            if (active == path) active = null;
        }
    }
}
