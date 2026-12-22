package io.pureview.remote;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.RandomAccessFile;
import java.nio.channels.Channels;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

import okhttp3.Request;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;

/** One operation on a dedicated authenticated WSS. Storage and checksum work stay off the video reader. */
final class FileTransfer extends WebSocketListener implements AutoCloseable {
    static final int CHUNK = 65536;
    static final long LIMIT = 8L << 30;
    private static final int WINDOW = 8 * CHUNK;
    private static final long LEGACY_INTERVAL_NS = TimeUnit.SECONDS.toNanos(1) / 16;
    private final FilePacing.Media media;
    private final String sender;
    final boolean resumable;
    private static final Object END = new Object();
    private final ArrayBlockingQueue<Object> replies = new ArrayBlockingQueue<>(8);
    private final WebSocket.Factory transport;
    private final Request endpoint;
    private String token;
    private volatile WebSocket socket;
    private volatile boolean cancelled;
    private volatile boolean complete;

    interface Progress {
        void report(long bytes, long size);
        default void checking(long bytes) {}
        default void started(long offset, long size) {}
    }

    interface Reopen { InputStream open() throws IOException; }

    static final class Problem extends IOException {
        Problem(String safeMessage) { super(safeMessage); }
    }

    static final class Item {
        private static final Pattern INVALID = Pattern.compile("[\\p{C}<>:\"/\\\\|?*]");
        private static final Pattern RESERVED = Pattern.compile(
                "(?i)(?:CON|PRN|AUX|NUL|CONIN\\$|CONOUT\\$|(?:COM|LPT)[0-9¹²³]) *");
        private static final Pattern SHORTCUT = Pattern.compile("(?i)\\.(?:part|lnk|url|scf|library-ms|search-ms)$");
        final String name;
        final long size;

        Item(String name, long size) throws Problem {
            if (name == null || name.isEmpty() || name.startsWith(".") || name.startsWith(" ") || name.endsWith(".")
                    || name.endsWith(" ") || SHORTCUT.matcher(name).find()
                    || name.getBytes(StandardCharsets.UTF_8).length > 220 || INVALID.matcher(name).find()
                    || !StandardCharsets.UTF_8.newEncoder().canEncode(name)
                    || RESERVED.matcher(name.split("\\.", 2)[0]).matches())
                throw new Problem("文件名不兼容，请缩短或更改文件名。");
            if (size < 0 || size > LIMIT) throw new Problem("文件大小未知或超过 8 GB，请选择其他文件。");
            this.name = name;
            this.size = size;
        }
    }

    static final class Listing {
        final List<Item> items = new ArrayList<>();
        final boolean more;

        Listing(JSONObject data) throws JSONException, IOException {
            JSONArray array = data.getJSONArray("files");
            if (array.length() > 200) throw new IOException();
            for (int i = 0; i < array.length(); i++) {
                JSONObject row = array.getJSONObject(i);
                items.add(new Item(text(row, "name"), number(row, "size")));
            }
            more = data.getBoolean("more");
        }
    }

    FileTransfer(WebSocket.Factory transport, Request endpoint, String token) {
        this(transport, endpoint, token, false, null, null);
    }

    FileTransfer(WebSocket.Factory transport, Request endpoint, String token,
                 boolean resumable, FilePacing.Media media, String sender) {
        this.resumable = resumable;
        this.media = media;
        this.sender = sender;
        this.transport = transport;
        this.endpoint = endpoint;
        this.token = token;
    }

    private static String text(JSONObject json, String key) throws JSONException {
        if (json.opt(key) instanceof String value) return value;
        throw new JSONException("Missing string");
    }

    private static long number(JSONObject json, String key) throws JSONException {
        Object value = json.opt(key);
        if (value instanceof Integer || value instanceof Long) return ((Number) value).longValue();
        throw new JSONException("Missing integer");
    }

    private synchronized void start(String op, Item file, long offset, String prefix) throws IOException, JSONException {
        if (cancelled || token == null) throw new IOException();
        JSONObject request = new JSONObject().put("op", op).put("token", token);
        if (file != null) request.put("name", file.name).put("size", file.size);
        if (resumable && file != null) {
            request.put("v", 2);
            if ("get".equals(op)) request.put("offset", offset).put("prefix", prefix).put("health", health());
            else if (sender != null) request.put("sender", sender);
        }
        token = null;
        socket = transport.newWebSocket(endpoint, this);
        if (!socket.send(request.toString())) throw new IOException();
    }

    // Bounded reader backpressure applies only to this file socket. OkHttp still
    // services the desktop on its own connection while a document provider is slow.
    private void enqueue(Object message) {
        try {
            if (!cancelled && !replies.offer(message, 12, TimeUnit.SECONDS)) close();
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
            close();
        }
    }

    @Override public void onMessage(WebSocket ws, String value) {
        if (value.length() > 256 * 1024) close();
        else enqueue(value);
    }
    @Override public void onMessage(WebSocket ws, ByteString value) {
        if (value.size() == 0 || value.size() > CHUNK) close();
        else enqueue(value);
    }
    @Override public void onClosing(WebSocket ws, int code, String reason) {
        ws.close(1000, null);
        enqueue(END);
    }
    @Override public void onFailure(WebSocket ws, Throwable failure, Response response) { enqueue(END); }

    private Object next(int timeout) throws IOException, JSONException, InterruptedException {
        if (cancelled) throw new IOException();
        Object data = replies.poll(timeout, TimeUnit.SECONDS);
        if (cancelled || data == null || data == END) throw new IOException();
        if (data instanceof String raw) {
            JSONObject msg = new JSONObject(raw);
            if ("error".equals(msg.opt("type"))) {
                String error = msg.optString("message");
                if (error.isEmpty() || error.length() > 160) throw new IOException();
                throw new Problem("电脑提示 · " + error);
            }
            return msg;
        }
        return data;
    }

    private JSONObject expect(String type) throws IOException, JSONException, InterruptedException {
        if (next(resumable && "ready".equals(type) ? 180 : 25) instanceof JSONObject msg && type.equals(msg.opt("type"))) return msg;
        throw new IOException();
    }

    Listing list() throws IOException, JSONException, InterruptedException {
        start("list", null, 0, "");
        Listing list = new Listing(expect("list"));
        complete = true;
        return list;
    }

    private JSONObject ready(String op, Item item, long offset, String prefix)
            throws IOException, JSONException, InterruptedException {
        start(op, item, offset, prefix);
        JSONObject reply = expect("ready");
        if (number(reply, "size") != item.size) throw new Problem("电脑上的文件已变化，请刷新。");
        return reply;
    }

    static MessageDigest sha256() throws IOException {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException impossible) {
            throw new IOException(impossible);
        }
    }

    private JSONObject finish(String digest) throws IOException, JSONException, InterruptedException {
        JSONObject done = expect("done");
        if (!digest.equals(text(done, "sha256"))) throw new Problem("文件校验失败，请重试。");
        complete = true;
        return done;
    }

    private void send(JSONObject message) throws IOException {
        if (cancelled || !socket.send(message.toString())) throw new IOException();
    }

    private String health() {
        return media == null ? "good" : media.read(TimeUnit.NANOSECONDS.toMillis(System.nanoTime()));
    }

    // Prefix validation also seeds the full-file digest. Do not assume the
    // platform's SHA-256 provider supports cloning a MessageDigest.
    private String prefix(InputStream input, long offset, MessageDigest full, Progress progress) throws IOException {
        if (offset == 0) return "";
        progress.checking(offset);
        MessageDigest partial = sha256();
        byte[] data = new byte[CHUNK];
        while (offset > 0) {
            int count = (int)Math.min(offset, CHUNK);
            readFully(input, data, count);
            full.update(data, 0, count);
            partial.update(data, 0, count);
            offset -= count;
        }
        return AuthProof.hex(partial.digest(), 32);
    }

    void get(Item item, OutputStream temp, Progress progress) throws IOException, JSONException, InterruptedException {
        get(item, temp, null, progress);
    }

    void get(Item item, RandomAccessFile temp, Progress progress) throws IOException, JSONException, InterruptedException {
        get(item, Channels.newOutputStream(temp.getChannel()), temp, progress);
    }

    private void get(Item item, OutputStream temp, RandomAccessFile cached, Progress progress)
            throws IOException, JSONException, InterruptedException {
        long proposed = 0;
        String hash = "";
        MessageDigest digest = sha256();
        if (resumable && cached != null) {
            proposed = cached.length();
            if (proposed > item.size) proposed = 0;
            if (proposed != item.size) proposed -= proposed % CHUNK;
            cached.seek(0);
            hash = prefix(Channels.newInputStream(cached.getChannel()), proposed, digest, progress);
        }
        JSONObject reply = ready("get", item, proposed, hash);
        long offset = resumable ? number(reply, "offset") : 0;
        if (offset != 0 && offset != proposed) throw new IOException();
        if (offset == 0) digest.reset();
        if (cached != null) {
            cached.setLength(offset);
            cached.seek(offset);
        }
        progress.started(offset, item.size);
        long received = offset;
        while (received < item.size) {
            Object data = next(25);
            if (!(data instanceof ByteString bytes) || bytes.size() > item.size - received
                    || (resumable && bytes.size() != Math.min(CHUNK, item.size - received))) throw new IOException();
            digest.update(bytes.asByteBuffer());
            bytes.write(temp);
            received += bytes.size();
            if (resumable && received < item.size && (received - offset) % WINDOW == 0) {
                send(new JSONObject().put("type", "ack").put("bytes", received).put("health", health()));
            }
            progress.report(received, item.size);
        }
        finish(AuthProof.hex(digest.digest(), 32));
    }

    private void readFully(InputStream input, byte[] data, int count) throws IOException {
        for (int pos = 0; pos < count;) {
            if (cancelled) throw new IOException();
            int read;
            try { read = input.read(data, pos, count - pos); }
            catch (IOException | RuntimeException failure) { throw new Problem("文件读取失败，请先下载到手机再重试。"); }
            if (read <= 0) throw new Problem("文件读取不完整，请重新选择。");
            pos += read;
        }
    }

    String put(Item item, InputStream input, Progress progress) throws IOException, JSONException, InterruptedException {
        return put(item, input, progress, null);
    }

    String put(Item item, InputStream input, Progress progress, Reopen reopen)
            throws IOException, JSONException, InterruptedException {
        JSONObject reply = ready("put", item, 0, "");
        MessageDigest digest = sha256();
        long offset = resumable ? number(reply, "offset") : 0;
        if (offset < 0 || offset > item.size || (offset != item.size && offset % CHUNK != 0)) throw new IOException();
        if (resumable) {
            String expected = text(reply, "prefix");
            if (offset == 0 ? !expected.isEmpty() : !expected.matches("[0-9a-f]{64}")) throw new IOException();
            if (!expected.equals(prefix(input, offset, digest, progress))) {
                // Same filename and length but different contents. A provider may
                // expose a non-seekable pipe, so reopen the user-granted URI.
                if (reopen == null) throw new IOException();
                input.close();
                try (InputStream fresh = reopen.open()) {
                    if (fresh == null) throw new IOException();
                    return upload(item, fresh, progress, 0, sha256());
                }
            }
        }
        return upload(item, input, progress, offset, digest);
    }

    private String upload(Item item, InputStream input, Progress progress, long offset, MessageDigest digest)
            throws IOException, JSONException, InterruptedException {
        if (resumable) send(new JSONObject().put("type", "start").put("offset", offset));
        progress.started(offset, item.size);
        byte[] data = new byte[CHUNK];
        FilePacing rate = new FilePacing(health());
        long sent = offset;
        long nextSend = System.nanoTime(), windowStart = nextSend;
        while (sent < item.size) {
            int count = (int) Math.min(CHUNK, item.size - sent);
            readFully(input, data, count);
            digest.update(data, 0, count);
            long wait = nextSend - System.nanoTime();
            if (wait > 0) TimeUnit.NANOSECONDS.sleep(wait);
            if (cancelled || !socket.send(ByteString.of(data, 0, count))) throw new IOException();
            long queued = System.nanoTime();
            sent += count;
            if (sent < item.size && (sent - offset) % WINDOW == 0) {
                JSONObject ack = expect("ack");
                if (number(ack, "bytes") != sent) throw new IOException();
                if (resumable) {
                    long now = System.nanoTime();
                    rate.ack(now - windowStart, WINDOW, now - queued, health(), ack.optString("health", "good"));
                    windowStart = now;
                }
            }
            nextSend = queued + (resumable ? rate.intervalNs(count) : LEGACY_INTERVAL_NS);
            progress.report(sent, item.size);
        }
        if (cancelled) throw new IOException();
        if (input.read() != -1) throw new Problem("文件大小已变化，请重新选择。");
        String hash = AuthProof.hex(digest.digest(), 32);
        send(new JSONObject().put("type", "finish").put("sha256", hash));
        return new Item(text(finish(hash), "name"), item.size).name;
    }

    boolean closed() { return cancelled; }

    @Override public synchronized void close() {
        if (cancelled) return;
        cancelled = true;
        token = null;
        if (socket != null) {
            if (complete) socket.close(1000, null);
            else socket.cancel();
        }
        replies.clear();
        replies.offer(END);
    }
}
