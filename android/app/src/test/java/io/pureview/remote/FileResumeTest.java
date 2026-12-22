package io.pureview.remote;

import org.json.JSONObject;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.util.Random;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.Callable;
import java.util.concurrent.FutureTask;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

import okhttp3.Request;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;

import static io.pureview.remote.FileTransfer.CHUNK;
import static org.junit.Assert.*;

public final class FileResumeTest {
    private static final String TOKEN = "bc".repeat(32), SENDER = "ab".repeat(16);
    private static final FileTransfer.Progress IGNORE = (n, size) -> {};
    private static final int WINDOW = 8 * CHUNK;
    private static final Request ENDPOINT = new Request.Builder().url("wss://192.168.1.20:8443/ws/files").build();
    @Rule public final TemporaryFolder cache = new TemporaryFolder();

    private static final class Wire implements WebSocket.Factory, WebSocket {
        private final BlockingQueue<Object> messages = new LinkedBlockingQueue<>();
        WebSocketListener phone;

        FileTransfer open(FilePacing.Media media) {
            return new FileTransfer(this, ENDPOINT, TOKEN, true, media, SENDER);
        }
        @Override public WebSocket newWebSocket(Request request, WebSocketListener listener) {
            phone = listener;
            return this;
        }
        @Override public Request request() { return ENDPOINT; }
        @Override public long queueSize() { return 0; }
        @Override public boolean send(String text) { return messages.add(text); }
        @Override public boolean send(ByteString data) { return messages.add(data); }
        @Override public boolean close(int code, String reason) { return true; }
        @Override public void cancel() {}
        Object next() throws Exception {
            Object value = messages.poll(4, TimeUnit.SECONDS);
            assertNotNull(value);
            return value;
        }
        JSONObject text() throws Exception { return new JSONObject((String) next()); }
        void ready(int length, int offset, String prefix) throws Exception {
            phone.onMessage(this, new JSONObject().put("type", "ready").put("size", length)
                    .put("offset", offset).put("prefix", prefix).toString());
        }
        void done(String name, String hash) throws Exception {
            phone.onMessage(this, new JSONObject().put("type", "done").put("name", name)
                    .put("sha256", hash).toString());
        }
    }

    private static <T> FutureTask<T> background(Callable<T> work) {
        FutureTask<T> task = new FutureTask<>(work);
        Thread thread = new Thread(task);
        thread.setDaemon(true);
        thread.start();
        return task;
    }

    @Test public void uploadsResumeOnFullChunkEvenInsideAnAckWindowOrRestartOnMismatch() throws Exception {
        byte[] source = new byte[CHUNK + WINDOW + 13];
        new Random(93).nextBytes(source);
        String digest = ByteString.of(source).sha256().hex();
        FileTransfer.Item item = new FileTransfer.Item("笔记.zip", source.length);
        for (boolean match : new boolean[]{true, false}) {
            Wire wire = new Wire();
            try (FileTransfer transfer = wire.open(null)) {
                FutureTask<String> task = background(() -> transfer.put(item, new ByteArrayInputStream(source), IGNORE,
                        () -> new ByteArrayInputStream(source)));
                JSONObject request = wire.text();
                assertEquals(2, request.getInt("v"));
                assertEquals(SENDER, request.getString("sender"));
                assertEquals(TOKEN, request.getString("token"));
                wire.ready(source.length, CHUNK, match ? ByteString.of(source, 0, CHUNK).sha256().hex() : "0".repeat(64));
                JSONObject start = wire.text();
                assertEquals("start", start.getString("type"));
                int offset = match ? CHUNK : 0;
                assertEquals(offset, start.getInt("offset"));
                for (int pos = offset; pos < source.length; pos += CHUNK) {
                    assertEquals(ByteString.of(source, pos, Math.min(CHUNK, source.length - pos)), wire.next());
                    if (pos + CHUNK == offset + WINDOW)
                        wire.phone.onMessage(wire, "{\"type\":\"ack\",\"bytes\":" + (pos + CHUNK) + "}");
                }
                assertEquals(digest, wire.text().getString("sha256"));
                wire.done(item.name, digest);
                assertEquals(item.name, task.get(3, TimeUnit.SECONDS));
            }
        }
    }

    @Test public void interruptedDownloadReusesOnlyAlignedBytesAndReportsVideoPressure() throws Exception {
        byte[] data = new byte[CHUNK + WINDOW + 33];
        new Random(7).nextBytes(data);
        FileTransfer.Item item = new FileTransfer.Item("download.dat", data.length);
        for (boolean accepted : new boolean[]{false, true}) {
            try (FilePartial first = FilePartial.open(cache.getRoot(), "pcA", item)) {
                first.temp.write(data, 0, CHUNK + 4);
            }
            try (FilePartial other = FilePartial.open(cache.getRoot(), "pcB", item)) {
                assertEquals(0, other.temp.length());
            }
            Wire wire = new Wire();
            FilePacing.Media health = new FilePacing.Media();
            health.sample(System.nanoTime() / 1_000_000L, 350, 12, 0, 12, 14);
            try (FilePartial retry = FilePartial.open(cache.getRoot(), "pcA", item);
                 FileTransfer transfer = wire.open(health)) {
                FutureTask<Boolean> task = background(() -> {
                    transfer.get(item, retry.temp, IGNORE);
                    retry.verified();
                    return true;
                });
                JSONObject request = wire.text();
                assertEquals("get", request.getString("op"));
                assertEquals(CHUNK, request.getInt("offset"));
                assertEquals(ByteString.of(data, 0, CHUNK).sha256().hex(), request.getString("prefix"));
                assertFalse(request.has("sender"));
                int offset = accepted ? CHUNK : 0;
                wire.ready(data.length, offset, "");
                for (int pos = offset; pos < data.length; pos += CHUNK) {
                    wire.phone.onMessage(wire, ByteString.of(data, pos, Math.min(CHUNK, data.length - pos)));
                    if (pos + CHUNK == offset + WINDOW) {
                        JSONObject ack = wire.text();
                        assertEquals("ack", ack.getString("type"));
                        assertEquals(offset + WINDOW, ack.getInt("bytes"));
                        assertEquals("bad", ack.getString("health"));
                    }
                }
                wire.done(item.name, ByteString.of(data).sha256().hex());
                assertTrue(task.get(3, TimeUnit.SECONDS));
                retry.temp.seek(0);
                byte[] verified = new byte[data.length];
                retry.temp.readFully(verified);
                assertArrayEquals(data, verified);
            }
            assertEquals(0, FilePartial.clean(cache.getRoot(), false));
        }
    }

    @Test public void rejectInventedOrMisalignedOffsets() throws Exception {
        for (boolean upload : new boolean[]{false, true}) {
            Wire wire = new Wire();
            FileTransfer.Item item = new FileTransfer.Item("x.txt", 2 * CHUNK);
            try (FileTransfer transfer = wire.open(null);
                 FilePartial partial = FilePartial.open(cache.getRoot(), "pc", item)) {
                FutureTask<Boolean> task = background(() -> {
                    if (upload) assertThrows(IOException.class, () ->
                            transfer.put(item, new ByteArrayInputStream(new byte[2 * CHUNK]), IGNORE));
                    else assertThrows(IOException.class, () -> transfer.get(item, partial.temp, IGNORE));
                    return true;
                });
                wire.text();
                wire.ready(2 * CHUNK, upload ? 9 : CHUNK, "0".repeat(64));
                assertTrue(task.get(3, TimeUnit.SECONDS));
                assertEquals(0, partial.temp.length());
                assertTrue(wire.messages.isEmpty());
            }
        }
    }

    @Test public void boundedCacheCanBePrunedWithoutTouchingAnotherFile() throws Exception {
        File cacheRoot = cache.getRoot();
        FileTransfer.Item item = new FileTransfer.Item("x.txt", 10);
        for (int i = 0; i < 7; i++) {
            try (FilePartial f = FilePartial.open(cacheRoot, "pin" + i, item)) { f.temp.write(9); }
        }
        assertEquals(4, FilePartial.clean(cacheRoot, false));
        File folder = new File(cacheRoot, "pv-receive");
        File unrelated = new File(folder, "other.part");
        Files.write(unrelated.toPath(), new byte[]{9});
        File stale = new File(folder, "0".repeat(64) + ".part");
        Files.write(stale.toPath(), new byte[]{9});
        assertTrue(stale.setLastModified(1234));
        assertEquals(4, FilePartial.clean(cacheRoot, false));
        assertFalse(stale.exists());
        assertEquals(0, FilePartial.clean(cacheRoot, true));
        assertTrue(unrelated.isFile());
    }

    @Test public void adaptiveRateTracksQueueAndPressureWithoutPenalizingAStillScreen() {
        FilePacing.Media video = new FilePacing.Media();
        video.sample(100, 18, 1, 0, 0, -1);
        assertEquals("good", video.read(120));
        video.sample(200, 65, 12, 0, 12, 15);
        assertEquals("bad", video.read(210));
        video.sample(300, 20, 12, 0, 0, -1);
        assertEquals("bad", video.read(310));
        video.sample(400, 19, 32, 1, 32, 11);
        assertEquals("busy", video.read(410));
        FilePacing rate = new FilePacing("good");
        long initial = rate.intervalNs(CHUNK);
        assertTrue(initial < TimeUnit.SECONDS.toNanos(1) / 16);
        rate.ack(320_000_000, WINDOW, 15_000_000, "good", "good");
        assertTrue(rate.intervalNs(CHUNK) < initial);
        rate.ack(400_000_000, WINDOW, 110_000_000, "good", "good");
        long slow = rate.intervalNs(CHUNK);
        assertTrue(slow > initial);
        rate.ack(500_000_000, WINDOW, 15_000_000, "good", "bad");
        assertTrue(rate.intervalNs(CHUNK) > slow);
        assertEquals("bad", video.read(4900));
    }
}
