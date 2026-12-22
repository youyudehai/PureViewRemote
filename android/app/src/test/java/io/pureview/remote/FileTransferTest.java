package io.pureview.remote;

import org.json.JSONObject;
import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.util.Random;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.FutureTask;
import java.util.concurrent.TimeUnit;

import okhttp3.Request;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;

import static org.junit.Assert.*;

public class FileTransferTest {
    private static final String TOKEN = "bc".repeat(32);
    private static final String NAME = "说明 🎧.txt";
    private static final Request ENDPOINT = new Request.Builder().url("wss://192.168.1.20:8443/ws/files").build();

    static final class Fake implements WebSocket.Factory, WebSocket {
        private WebSocketListener incoming;
        private final byte[] source;
        private int received;
        private long firstChunk, lastChunk;
        String response;
        boolean stalled, cancelled, completed, wrongHash, wrongAck;
        CountDownLatch started = new CountDownLatch(1);

        Fake(int size) {
            source = new byte[size];
            new Random(23).nextBytes(source);
        }
        FileTransfer create() { return new FileTransfer(this, ENDPOINT, TOKEN); }
        FileTransfer.Item file() throws IOException { return new FileTransfer.Item(NAME, source.length); }
        @Override public WebSocket newWebSocket(Request req, WebSocketListener listener) {
            assertEquals(ENDPOINT.url(), req.url());
            assertFalse(req.toString().contains(TOKEN));
            incoming = listener;
            return this;
        }
        @Override public Request request() { return ENDPOINT; }
        @Override public long queueSize() { return 0; }
        @Override public boolean send(String raw) {
            try { return handle(raw); }
            catch (org.json.JSONException invalid) { throw new AssertionError(invalid); }
        }
        private boolean handle(String raw) throws org.json.JSONException {
            JSONObject json = new JSONObject(raw);
            String hash = ByteString.of(source).sha256().hex();
            JSONObject done = new JSONObject().put("type", "done").put("sha256", wrongHash ? "0".repeat(64) : hash);
            if ("finish".equals(json.opt("type"))) {
                assertEquals(hash, json.getString("sha256"));
                assertEquals(received, source.length);
                incoming.onMessage(this, done.put("name", "说明 🎧 (1).txt").toString());
                return true;
            }
            assertEquals(TOKEN, json.getString("token"));
            started.countDown();
            if (stalled) return true;
            if (response != null) {
                incoming.onMessage(this, response);
                return true;
            }
            assertEquals(source.length, json.getLong("size"));
            assertEquals(NAME, json.getString("name"));
            incoming.onMessage(this, new JSONObject().put("type", "ready").put("size", source.length).toString());
            if ("get".equals(json.getString("op"))) {
                for (int pos = 0; pos < source.length; pos += FileTransfer.CHUNK) {
                    incoming.onMessage(this, ByteString.of(source, pos, Math.min(source.length-pos, FileTransfer.CHUNK)));
                }
                incoming.onMessage(this, done.toString());
            }
            return true;
        }
        @Override public boolean send(ByteString bytes) {
            lastChunk = System.nanoTime();
            if (received == 0) firstChunk = lastChunk;
            int count = Math.min(FileTransfer.CHUNK, source.length - received);
            assertEquals(count, bytes.size());
            assertEquals(ByteString.of(source, received, count), bytes);
            received += count;
            if (received < source.length && received % (8 * FileTransfer.CHUNK) == 0)
                incoming.onMessage(this, "{\"type\":\"ack\",\"bytes\":" + (wrongAck ? received - 1 : received) + "}");
            return true;
        }
        @Override public boolean close(int code, String reason) { completed = true; return true; }
        @Override public void cancel() { cancelled = true; }
    }

    @Test public void uploadHandlesShortReadsWindowBoundariesAndRenaming() throws Exception {
        for (int size : new int[]{0, 3, 65536, 524288, 524289, 1048587}) {
            Fake ws = new Fake(size);
            try (FileTransfer transfer = ws.create()) {
                ByteArrayInputStream input = new ByteArrayInputStream(ws.source) {
                    @Override public int read(byte[] buffer, int offset, int len) {
                        return super.read(buffer, offset, Math.min(len, 101));
                    }
                };
                assertEquals("说明 🎧 (1).txt", transfer.put(ws.file(), input, (sent, total) -> {
                    assertEquals(size, total);
                    assertEquals(ws.received, sent);
                }));
            }
            if (size == 524288)
                assertTrue("first window must be paced", ws.lastChunk - ws.firstChunk >= TimeUnit.MILLISECONDS.toNanos(375));
            assertTrue(ws.completed);
            assertFalse(ws.cancelled);
        }
    }

    @Test public void downloadChecksBytesAndZeroLength() throws Exception {
        for (int size : new int[]{0, 3, 65536, 196609}) {
            Fake ws = new Fake(size);
            try (FileTransfer transfer = ws.create()) {
                ByteArrayOutputStream output = new ByteArrayOutputStream();
                transfer.get(ws.file(), output, (seen, total) -> assertEquals(output.size(), seen));
                assertArrayEquals(ws.source, output.toByteArray());
            }
            assertTrue(ws.completed);
        }
    }

    @Test public void wrongDigestOrWrongAcknowledgementAborts() throws Exception {
        Fake ws = new Fake(270);
        ws.wrongHash = true;
        try (FileTransfer transfer = ws.create()) {
            assertThrows(FileTransfer.Problem.class,
                    () -> transfer.get(ws.file(), new ByteArrayOutputStream(), (a, b) -> {}));
        }
        assertTrue(ws.cancelled);
        Fake other = new Fake(524289);
        other.wrongAck = true;
        try (FileTransfer transfer = other.create()) {
            assertThrows(IOException.class, () -> transfer.put(other.file(), new ByteArrayInputStream(other.source),
                    (a, b) -> {}));
        }
        assertTrue(other.cancelled);
        assertEquals(524288, other.received);
    }

    @Test public void unreadableOrChangedDocumentAbortsBeforeFinish() throws Exception {
        for (java.io.InputStream source : new java.io.InputStream[]{
                new ByteArrayInputStream(new byte[1]), new ByteArrayInputStream(new byte[4]),
                new java.io.InputStream() {
                    @Override public int read() throws IOException { throw new IOException("provider unavailable"); }
                }}) {
            Fake ws = new Fake(3);
            java.util.Arrays.fill(ws.source, (byte) 0);
            try (FileTransfer transfer = ws.create()) {
                assertThrows(FileTransfer.Problem.class, () -> transfer.put(ws.file(), source, (a,b) -> {}));
            }
            assertTrue(ws.cancelled);
            assertFalse(ws.completed);
        }
    }

    @Test public void invalidNamesAndSizesAreRejectedBeforeNetwork() throws Exception {
        for (String name : new String[]{"", "..", " test", ".hidden", "abc.", "nul", "PRN .txt", "COM1.dat",
                "aa\\bb", "D:/aaa.pdf", "bad:name", "../files", "file\n", "file.paRT", "a.lNk", "b.url",
                "报告".repeat(37), "x\u202Egpj.exe"})
            assertThrows(FileTransfer.Problem.class, () -> new FileTransfer.Item(name, 2));
        new FileTransfer.Item("x".repeat(220), FileTransfer.LIMIT);
        assertThrows(FileTransfer.Problem.class, () -> new FileTransfer.Item(NAME, FileTransfer.LIMIT + 1));
        assertThrows(FileTransfer.Problem.class, () -> new FileTransfer.Item(NAME, -1));
    }

    @Test public void listValidatesNamesAndSizesAndReportsTruncation() throws Exception {
        Fake ws = new Fake(0);
        ws.response = "{\"type\":\"list\",\"files\":[{\"name\":\"文档.doc\",\"size\":8589934592}],\"more\":true}";
        try (FileTransfer transfer = ws.create()) {
            FileTransfer.Listing listing = transfer.list();
            assertEquals("文档.doc", listing.items.get(0).name);
            assertEquals(FileTransfer.LIMIT, listing.items.get(0).size);
            assertTrue(listing.more);
            assertThrows(IOException.class, transfer::list);
        }
        ws.response = ws.response.replace("文档.doc", "../文档.doc");
        try (FileTransfer transfer = ws.create()) {
            assertThrows(FileTransfer.Problem.class, transfer::list);
        }
    }

    @Test public void cancellationUnblocksWaitingReader() throws Exception {
        Fake ws = new Fake(5);
        ws.stalled = true;
        try (FileTransfer transfer = ws.create()) {
            FutureTask<Boolean> waiting = new FutureTask<>(() -> {
                assertThrows(IOException.class, transfer::list);
                return true;
            });
            new Thread(waiting).start();
            assertTrue(ws.started.await(2, TimeUnit.SECONDS));
            transfer.close();
            assertTrue(waiting.get(2, TimeUnit.SECONDS));
            assertTrue(ws.cancelled);
        }
    }
}
