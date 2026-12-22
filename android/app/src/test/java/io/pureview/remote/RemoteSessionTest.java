package io.pureview.remote;

import java.net.Proxy;
import java.security.GeneralSecurityException;
import java.security.cert.CertificateException;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;
import org.json.JSONObject;
import org.junit.After;
import org.junit.Test;
import static org.junit.Assert.*;

public final class RemoteSessionTest implements RemoteSession.Listener {
    private static final String MESH = "https://10.126.126.1:8443/" + PairingTest.SECURITY + "&mesh=1";
    private static final String STREAM = "{\"type\":\"video_init\",\"stream\":{\"width\":1280}}";
    private static final String OK = "{\"type\":\"auth_ok\"}";
    private static final ByteString FRAME = ByteString.decodeHex("0101012345ff000000000000000000000001abcdef");

    private static final class FakeSocket implements WebSocket, WebSocket.Factory {
        final CountDownLatch ready = new CountDownLatch(1);
        final List<String> text = new ArrayList<>();
        final List<ByteString> packets = new ArrayList<>();
        Request request;
        WebSocketListener receive;
        boolean closed, cancelled;

        @Override public WebSocket newWebSocket(Request request, WebSocketListener listener) {
            this.request = request;
            this.receive = listener;
            ready.countDown();
            return this;
        }
        @Override public Request request() { return request; }
        @Override public long queueSize() { return 0; }
        @Override public boolean send(String s) { text.add(s); return true; }
        @Override public boolean send(ByteString bytes) { packets.add(bytes); return true; }
        @Override public boolean close(int code, String reason) { closed = true; return true; }
        @Override public void cancel() { closed = cancelled = true; }
    }

    private final FakeSocket ws = new FakeSocket();
    private final Pairing target = Pairing.parse(PairingTest.LINK);
    private RemoteSession session;
    private int authenticated, width, closures, notices;
    private byte[] video;
    private String reason;
    private JSONObject runtime, settings;
    private int cursors;
    private float cursorX, cursorY;
    private boolean inFrame;

    @Override public void onCursor(float x, float y, boolean embedded) {
        cursors++;
        cursorX = x;
        cursorY = y;
        inFrame = embedded;
    }

    @Override public void onVideoState(JSONObject config, JSONObject info) {
        settings = config;
        runtime = info;
    }

    @Override public void onStatus(String text) { notices++; }
    @Override public void onAuthenticated() { authenticated++; }
    @Override public void onStream(JSONObject stream) { width = stream.optInt("width"); }
    @Override public void onVideo(byte[] packet) {
        assertEquals(ByteString.decodeHex("14012345ff"), ws.packets.get(0));
        video = packet;
    }
    @Override public void onClosed(String message) { closures++; reason = message; }

    @After public void disconnect() {
        if (session != null) session.close();
    }

    private void begin(String mode, String value) throws Exception {
        session = new RemoteSession(target, this, ws);
        session.connect(mode, value);
        assertTrue(ws.ready.await(3, TimeUnit.SECONDS));
        assertEquals("https://192.168.1.20:8443/ws", ws.request.url().toString());
        ws.receive.onOpen(ws, null);
    }

    @Test public void fileSocketRequiresAnAuthenticatedCapabilityAndClosesWithDesktop() throws Exception {
        begin("pin", "123456");
        assertEquals(1, new JSONObject(ws.text.get(0)).getInt("files_v"));
        assertFalse(session.filesEnabled());
        assertThrows(java.io.IOException.class, session::newTransfer);
        ws.receive.onMessage(ws, new JSONObject().put("type", "auth_ok")
                .put("files_token", "ab".repeat(32)).toString());
        assertTrue(session.filesEnabled());
        assertFalse(session.filesResumable());
        FileTransfer files = session.newTransfer();
        assertThrows(java.io.IOException.class, session::newTransfer);
        files.close();
        FileTransfer next = session.newTransfer();
        session.close();
        assertTrue(next.closed());
        assertThrows(java.io.IOException.class, session::newTransfer);
    }

    @Test public void resumesOnlyWhenTheAuthenticatedPcAdvertisesV2() throws Exception {
        begin("pin", "123456");
        assertEquals(1, new JSONObject(ws.text.get(0)).getInt("files_v"));
        assertFalse(session.filesResumable());
        ws.receive.onMessage(ws, new JSONObject().put("type", "auth_ok").put("files_v", 2)
                .put("files_token", "ab".repeat(32)).toString());
        assertTrue(session.filesResumable());
        try (FileTransfer files = session.newTransfer()) { assertTrue(files.resumable); }
        session.close();
        assertFalse(session.filesResumable());
    }

    @Test public void oldPcOrMalformedFilesTokenCannotCreateAFileChannel() throws Exception {
        for (String token : new String[]{"", "no", "12".repeat(31), "AB".repeat(32), "aa".repeat(33)}) {
            FakeSocket mock = new FakeSocket();
            try (RemoteSession test = new RemoteSession(target, this, mock)) {
                test.connect("pin", "123456");
                assertTrue(mock.ready.await(3, TimeUnit.SECONDS));
                mock.receive.onOpen(mock, null);
                JSONObject ok = new JSONObject().put("type", "auth_ok");
                if (!token.isEmpty()) ok.put("files_token", token);
                mock.receive.onMessage(mock, ok.toString());
                assertFalse(test.filesEnabled());
                assertThrows(java.io.IOException.class, test::newTransfer);
            }
        }
    }

    @Test public void requiresLocalGrantThenAcksFramesAndReleasesOnClose() throws Exception {
        begin("token", target.token);
        assertEquals(target.token, new JSONObject(ws.text.get(0)).getString("token"));
        ws.receive.onMessage(ws, "{\"type\":\"auth_pending\"}");
        assertEquals(2, notices);
        assertEquals(0, authenticated);
        session.sendJson(new JSONObject().put("type", "key"));
        session.send(new byte[]{0x12, 1, 1});
        ws.receive.onMessage(ws, STREAM);
        ws.receive.onMessage(ws, FRAME);
        assertEquals(1, ws.text.size());
        assertTrue(ws.packets.isEmpty());
        assertNull(video);
        assertEquals(0, width);

        ws.receive.onMessage(ws, OK);
        assertEquals(1, authenticated);
        ws.receive.onMessage(ws, STREAM);
        assertEquals(1280, width);
        ws.receive.onMessage(ws, ByteString.decodeHex("0102"));
        assertNull(video);
        ws.receive.onMessage(ws, FRAME);
        assertArrayEquals(FRAME.toByteArray(), video);
        assertEquals(ByteString.decodeHex("14012345ff"), ws.packets.get(0));
        session.send(new byte[]{0x12, 1, 1});
        assertEquals(2, ws.packets.size());
        session.close();
        assertEquals("release_all", new JSONObject(ws.text.get(ws.text.size() - 2)).getString("type"));
        assertEquals("mobile_disconnect", new JSONObject(ws.text.get(ws.text.size() - 1)).getString("type"));
        session.send(new byte[]{0x12, 1, 1});
        assertEquals(2, ws.packets.size());
        assertTrue(ws.closed);
        ws.receive.onClosed(ws, 1000, "remote");
        assertEquals(1, closures);
    }

    @Test public void authenticatedRouteStaysAliveUntilCloseConfirmedExactlyOnce() throws Exception {
        begin("pin", "123456");
        ws.receive.onMessage(ws, OK);
        CountDownLatch release = new CountDownLatch(1);
        session.closeAndDrain().thenRun(release::countDown);
        assertTrue(ws.closed);
        assertFalse(ws.cancelled);
        assertEquals(1, closures);
        assertEquals(1, release.getCount());
        ws.receive.onClosed(new FakeSocket(), 1000, "stale");
        assertEquals(1, release.getCount());
        ws.receive.onClosing(ws, 1000, "remote");
        ws.receive.onClosed(ws, 1000, "remote");
        assertEquals(0, release.getCount());
        session.close();
        assertEquals(3, ws.text.size());
        assertEquals(1, closures);
    }

    @Test public void failedTransportReleasesClosingRoutePromptly() throws Exception {
        begin("pin", "123456");
        ws.receive.onMessage(ws, OK);
        var completion = session.closeAndDrain().toCompletableFuture();
        assertFalse(completion.isDone());
        ws.receive.onFailure(ws, new java.io.IOException(), null);
        assertTrue(completion.isDone());
        assertEquals(1, closures);
    }

    @Test public void missingCloseAckCannotLeakAnEasyTierProcess() throws Exception {
        begin("pin", "123456");
        ws.receive.onMessage(ws, OK);
        session.closeAndDrain().toCompletableFuture().get(3, TimeUnit.SECONDS);
        assertTrue(ws.cancelled);
        assertEquals(1, closures);
    }

    @Test public void cancellingBeforeAuthenticationRequiresNoDrainOrDisconnectMessage() throws Exception {
        begin("pin", "123456");
        assertTrue(session.closeAndDrain().toCompletableFuture().isDone());
        assertTrue(ws.cancelled);
        assertEquals(1, ws.text.size());
        assertEquals(1, closures);
    }

    @Test public void keyframeRecoveryIsRateLimitedAndNeverRestartsTheHost() throws Exception {
        begin("token", target.token);
        session.requestKeyFrame();
        assertEquals(1, ws.text.size());
        ws.receive.onMessage(ws, OK);
        for (int i = 0; i < 10; i++) session.requestKeyFrame();
        assertEquals(2, ws.text.size());
        JSONObject request = new JSONObject(ws.text.get(1));
        assertEquals("request_keyframe", request.getString("type"));
        assertFalse(request.has("force_restart"));
        session.close();
        int afterClose = ws.text.size();
        session.requestKeyFrame();
        assertEquals(afterClose, ws.text.size());
    }

    @Test public void cursorIsOptInAuthenticatedAndOptionalEvenAcrossTransportChanges() throws Exception {
        begin("pin", "123456");
        assertEquals(1, new JSONObject(ws.text.get(0)).getInt("mobile_cursor"));
        JSONObject report = new JSONObject().put("type", "mobile_cursor")
                .put("x", .25).put("y", .875).put("embedded", false);
        ws.receive.onMessage(ws, report.toString());
        assertEquals(0, cursors);
        ws.receive.onMessage(ws, OK);
        ws.receive.onMessage(new FakeSocket(), report.toString());
        assertEquals(0, cursors);
        ws.receive.onMessage(ws, report.toString());
        assertEquals(1, cursors);
        assertEquals(.25f, cursorX, 0);
        assertEquals(.875f, cursorY, 0);
        assertFalse(inFrame);
        for (Object bad : new Object[]{-0.01, 1.1, "0", true, JSONObject.NULL}) {
            ws.receive.onMessage(ws, report.put("y", bad).toString());
        }
        ws.receive.onMessage(ws, report.put("y", 1).put("embedded", "false").toString());
        ws.receive.onMessage(ws, report.put("embedded", true).put("x", -1).toString());
        assertEquals(1, cursors);
        assertEquals(0, closures);
        ws.receive.onMessage(ws, "{\"type\":\"mobile_wss\"}");
        ws.receive.onMessage(ws, STREAM);
        ws.receive.onMessage(ws, report.put("x", 0).toString());
        assertEquals(2, cursors);
        assertEquals(0, cursorX, 0);
        assertEquals(1, cursorY, 0);
        assertTrue(inFrame);
        assertTrue(ws.packets.isEmpty());
        session.close();
        ws.receive.onMessage(ws, report.toString());
        assertEquals(2, cursors);
    }

    @Test public void invalidOfferFallsBackOnceWithoutReauthOrArbitraryUdp() throws Exception {
        begin("token", target.token);
        assertEquals(1, new JSONObject(ws.text.get(0)).getInt("mobile_video"));
        assertTrue(new JSONObject(ws.text.get(0)).getBoolean("mobile_annex_b"));
        String invalid = "{\"type\":\"mobile_offer\",\"id\":\"invalid\",\"host\":\"invalid.invalid\"}";
        ws.receive.onMessage(ws, invalid);
        assertEquals(1, ws.text.size());
        ws.receive.onMessage(ws, OK);
        ws.receive.onMessage(ws, invalid);
        ws.receive.onMessage(ws, invalid);
        assertEquals(2, ws.text.size());
        assertEquals("mobile_fallback", new JSONObject(ws.text.get(1)).getString("type"));
        ws.receive.onMessage(ws, "{\"type\":\"mobile_wss\"}");
        ws.receive.onMessage(ws, "{\"type\":\"mobile_init\",\"stream\":{\"width\":4096}}");
        assertEquals(0, width);
        assertFalse(session.isUdpVideo());
        ws.receive.onMessage(ws, STREAM);
        ws.receive.onMessage(ws, FRAME);
        assertArrayEquals(FRAME.toByteArray(), video);
        assertEquals(1, authenticated);
        assertEquals(0, closures);
        assertEquals(0, session.lostFrames());
        assertEquals(1, session.receivedFrames());
        assertFalse(session.isNativeWss());
        assertEquals("UDP 通道未建立", session.fallbackReason());
    }

    @Test public void nativeWssUsesTheExistingAuthenticatedSocketAndResetsWithMp4() throws Exception {
        begin("pin", "123456");
        ws.receive.onMessage(ws, OK);
        ws.receive.onMessage(ws, "{\"type\":\"mobile_wss\"}");
        JSONObject init = new JSONObject(STREAM);
        init.getJSONObject("stream").put("annex_b", true).put("codec", "hvc1");
        ws.receive.onMessage(ws, init.toString());
        assertTrue(session.isNativeWss());
        assertFalse(session.isUdpVideo());
        ws.receive.onMessage(ws, FRAME);
        ws.receive.onMessage(ws, "{\"type\":\"pong\",\"t\":-1,\"dropped\":500}");
        assertEquals(0, session.lostFrames());
        assertEquals(1, session.receivedFrames());
        ws.receive.onMessage(ws, STREAM);
        assertFalse(session.isNativeWss());
        assertEquals(1, authenticated);
        assertEquals(0, closures);
    }

    @Test public void trialNeedsAdvertisedMatchingSupportAndOutstandingRequest() throws Exception {
        begin("pin", "123456");
        assertEquals(1, new JSONObject(ws.text.get(0)).getInt("mobile_recovery"));
        ws.receive.onMessage(ws, OK);
        JSONObject init = new JSONObject(STREAM).put("mobile_recovery", 1)
                .put("generation", 7).put("codec_id", 1);
        JSONObject stream = init.getJSONObject("stream").put("annex_b", true).put("codec", "hvc1");
        ws.receive.onMessage(ws, init.toString());
        assertTrue(session.recoveryStatus().isEmpty());
        stream.put("stream_gen", 7);
        ws.receive.onMessage(ws, init.toString());
        assertTrue(session.recoveryStatus().contains("重试 UDP"));
        JSONObject trial = new JSONObject().put("type", "mobile_retry_offer")
                .put("generation", 7).put("codec_id", 1);
        ws.receive.onMessage(ws, trial.toString());
        ws.receive.onMessage(ws, FRAME);
        assertEquals(1, session.receivedFrames());
        assertTrue(session.isNativeWss());
        assertEquals(1, ws.text.size());
        ws.receive.onMessage(ws, STREAM);
        assertTrue(session.recoveryStatus().isEmpty());
    }

    @Test public void changingQualityOnWssDoesNotCountAsAnotherUdpOutage() throws Exception {
        begin("pin", "123456");
        assertEquals(1, new JSONObject(ws.text.get(0)).getInt("mobile_compare"));
        ws.receive.onMessage(ws, OK);
        ws.receive.onMessage(ws, new JSONObject().put("type", "mobile_wss").toString());
        JSONObject init = new JSONObject(STREAM).put("mobile_recovery", 1)
                .put("mobile_compare", 1).put("codec_id", 0);
        for (int gen = 1; gen <= 2; gen++) {
            init.put("generation", gen);
            init.getJSONObject("stream").put("annex_b", true).put("codec", "avc1")
                    .put("stream_gen", gen).put("width", gen * 960);
            ws.receive.onMessage(ws, init.toString());
            assertTrue(session.isNativeWss());
            assertTrue(session.recoveryStatus().contains("重试 UDP"));
        }
        assertEquals(1, authenticated);
    }

    @Test public void streamAndChangesExposeOnlyVideoState() throws Exception {
        begin("pin", "123456");
        ws.receive.onMessage(ws, OK);
        ws.receive.onMessage(ws, new JSONObject(STREAM).put("runtime",
                new JSONObject().put("hdr_detected", true).put("viewer_count", 1)).toString());
        assertEquals(1, runtime.getInt("viewer_count"));
        assertTrue(runtime.getBoolean("hdr_detected"));
        assertEquals(0, settings.length());
        ws.receive.onMessage(ws, "{\"type\":\"config_updated\",\"hot_bitrate\":true,"
                + "\"video_config\":{\"bitrate_mbps\":24}}");
        assertEquals(24, settings.getInt("bitrate_mbps"));
        assertTrue(runtime.getBoolean("hot_bitrate"));
    }

    @Test public void delayedPongsExposeStallsAndStaleMeasurementsExpire() {
        RemoteSession.RoundTrips probes = new RemoteSession.RoundTrips();
        probes.sent(1000);
        assertTrue(probes.reply(1000, 1008));
        assertEquals(8, probes.take(1050));
        assertEquals(0, probes.take(1100));
        assertEquals(8, probes.read(1100));
        probes.sent(2000);
        probes.sent(3000);
        assertFalse(probes.reply(3001, 3002));
        assertTrue(probes.reply(2000, 3450));
        assertEquals(1450, probes.read(3500));
        assertEquals(0, probes.take(5050));
        assertFalse(probes.reply(2000, 3550));
        assertEquals(0, probes.read(6800));
        for (long t = 7000; t < 22000; t += 1000) probes.sent(t);
        assertFalse(probes.reply(7000, 22000));
        assertTrue(probes.reply(21000, 22000));
        assertFalse(probes.reply(20000, 22050));
    }

    @Test public void rejectsEarlyGrantWithoutPasswordChallenge() throws Exception {
        begin("password", "private-password");
        assertFalse(ws.text.get(0).contains("private-password"));
        ws.receive.onMessage(ws, OK);
        assertEquals(0, authenticated);
        assertTrue(ws.closed);
        assertEquals(1, closures);
    }

    @Test public void answerIsSentOnlyForTheScannedDevice() throws Exception {
        begin("password", "private-password");
        String challenge = new JSONObject().put("type", "auth_challenge").put("proof_mode", "password")
                .put("device_id", "22223333").put("nonce", "ab".repeat(32)).toString();
        ws.receive.onMessage(ws, challenge);
        assertTrue(ws.closed);
        assertEquals(1, ws.text.size());
        assertEquals(0, authenticated);
    }

    @Test public void noRetryOrRemoteErrorEchoAfterFailure() throws Exception {
        begin("pin", "833322");
        ws.receive.onMessage(ws, "{\"type\":\"auth_fail\",\"reason\":\"do-not-display-833322\"}");
        assertFalse(reason.contains("833322"));
        ws.receive.onMessage(ws, OK);
        assertEquals(0, authenticated);
        assertEquals(1, closures);
        assertThrows(IllegalStateException.class, () -> session.connect("pin", "833322"));
    }

    @Test public void meshOnlyUsesLocalForwarderAndPinnedTls() throws Exception {
        Pairing mesh = Pairing.parse(MESH);
        assertThrows(IllegalArgumentException.class, () -> new RemoteSession(mesh, this));
        assertThrows(IllegalArgumentException.class, () -> new RemoteSession(mesh, this, 65536));
        assertThrows(IllegalArgumentException.class, () -> new RemoteSession(target, this, 9000));
        assertThrows(GeneralSecurityException.class, () -> RemoteSession.client(mesh, 0));
        OkHttpClient client = RemoteSession.client(mesh, 23456);
        assertTrue(client.socketFactory() instanceof RemoteSession.LoopbackTransport);
        assertEquals(Proxy.NO_PROXY, client.proxy());
        assertFalse(client.retryOnConnectionFailure());
        assertFalse(client.followRedirects());
        assertFalse(client.followSslRedirects());
        assertSame(new OkHttpClient().hostnameVerifier(), client.hostnameVerifier());
        assertThrows(CertificateException.class, () -> new RemoteSession.PinnedTrust(mesh)
                .checkServerTrusted(null, "EC"));
    }
}
