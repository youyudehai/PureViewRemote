package io.pureview.remote;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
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
    private static final long CHUNK_NS = TimeUnit.SECONDS.toNanos(1) / 16; // 1 MiB/s, like the host
    private static final Object END = new Object();
    private final ArrayBlockingQueue<Object> replies = new ArrayBlockingQueue<>(8);
    private final WebSocket.Factory transport;
    private final Request endpoint;
    private String token;
    private volatile WebSocket socket;
    private volatile boolean cancelled;
    private volatile boolean complete;

    interface Progress { void report(long bytes, long size); }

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

    private synchronized void start(String op, Item file) throws IOException, JSONException {
        if (cancelled || token == null) throw new IOException();
        JSONObject request = new JSONObject().put("op", op).put("token", token);
        if (file != null) request.put("name", file.name).put("size", file.size);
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

    private Object next() throws IOException, JSONException, InterruptedException {
        if (cancelled) throw new IOException();
        Object data = replies.poll(25, TimeUnit.SECONDS);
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
        if (next() instanceof JSONObject msg && type.equals(msg.opt("type"))) return msg;
        throw new IOException();
    }

    Listing list() throws IOException, JSONException, InterruptedException {
        start("list", null);
        Listing list = new Listing(expect("list"));
        complete = true;
        return list;
    }

    private MessageDigest ready(String operation, Item item) throws IOException, JSONException, InterruptedException {
        start(operation, item);
        if (number(expect("ready"), "size") != item.size) throw new Problem("电脑上的文件已变化，请刷新。");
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

    void get(Item item, OutputStream temp, Progress progress) throws IOException, JSONException, InterruptedException {
        MessageDigest digest = ready("get", item);
        long received = 0;
        while (received < item.size) {
            Object data = next();
            if (!(data instanceof ByteString bytes) || bytes.size() > item.size - received) throw new IOException();
            digest.update(bytes.asByteBuffer());
            bytes.write(temp);
            received += bytes.size();
            progress.report(received, item.size);
        }
        finish(AuthProof.hex(digest.digest(), 32));
    }

    String put(Item item, InputStream input, Progress progress) throws IOException, JSONException, InterruptedException {
        MessageDigest digest = ready("put", item);
        byte[] data = new byte[CHUNK];
        long sent = 0;
        long nextSend = System.nanoTime();
        while (sent < item.size) {
            int count = (int) Math.min(CHUNK, item.size - sent);
            for (int pos = 0; pos < count;) {
                if (cancelled) throw new IOException();
                int read;
                try { read = input.read(data, pos, count - pos); }
                catch (IOException | RuntimeException failure) { throw new Problem("文件读取失败，请先下载到手机再重试。"); }
                if (read <= 0) throw new Problem("文件读取不完整，请重新选择。");
                pos += read;
            }
            digest.update(data, 0, count);
            // Pace within each ACK window as well. Never catch up with a
            // burst after a slow source or a delayed acknowledgement.
            long wait = nextSend - System.nanoTime();
            if (wait > 0) TimeUnit.NANOSECONDS.sleep(wait);
            if (cancelled || !socket.send(ByteString.of(data, 0, count))) throw new IOException();
            nextSend = System.nanoTime() + CHUNK_NS;
            sent += count;
            if (sent < item.size && sent % WINDOW == 0 && number(expect("ack"), "bytes") != sent)
                throw new IOException();
            progress.report(sent, item.size);
        }
        if (cancelled) throw new IOException();
        if (input.read() != -1) throw new Problem("文件大小已变化，请重新选择。");
        String hash = AuthProof.hex(digest.digest(), 32);
        if (cancelled || !socket.send(new JSONObject().put("type", "finish").put("sha256", hash).toString()))
            throw new IOException();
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
