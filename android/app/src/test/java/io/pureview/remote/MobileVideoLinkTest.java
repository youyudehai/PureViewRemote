package io.pureview.remote;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.SocketAddress;
import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.json.JSONException;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

/** UDP loopback only. Each fixture acts as the PC end of an already authorized session. */
public final class MobileVideoLinkTest {
    private static final String LOCAL = "127.0.0.1";
    private static final byte[] ID = {1, 2, 3, 4, 5, 6, 7, 8};
    private static final byte[] KEY = new byte[32];

    private static JSONObject offer() throws JSONException {
        return new JSONObject().put("id", "0102030405060708")
                .put("key", "00".repeat(32)).put("proof", "ab".repeat(32));
    }

    private static byte[] sign(byte[] packet) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        byte[] proof = new byte[32];
        Arrays.fill(proof, (byte)0xab);
        mac.init(new SecretKeySpec(proof, "HmacSHA256"));
        int length = packet.length - 32;
        byte[] tag = mac.doFinal(Arrays.copyOf(packet, length));
        System.arraycopy(tag, 0, packet, length, tag.length);
        return packet;
    }

    private static byte[] challenge(byte[] hello) throws Exception {
        byte[] reply = Arrays.copyOf(hello, 75);
        reply[2] = (byte)0xb0;
        Arrays.fill(reply, 27, 43, (byte)42);
        return sign(reply);
    }

    private static final class Peer implements AutoCloseable, MobileVideoLink.Listener {
        DatagramSocket server;
        final MobileVideoLink link;
        final LinkedBlockingQueue<Integer> frames = new LinkedBlockingQueue<>();
        final CountDownLatch ready = new CountDownLatch(1), failed = new CountDownLatch(1);
        final CountDownLatch keyRequest = new CountDownLatch(1);
        final AtomicInteger starts = new AtomicInteger(), failures = new AtomicInteger(), keys = new AtomicInteger();
        volatile boolean locked;
        volatile Runnable onFrame;
        volatile long failedAt;
        volatile int lastGeneration = -1;
        SocketAddress client;

        Peer() throws Exception {
            this(offer());
        }

        Peer(JSONObject session) throws Exception {
            server = new DatagramSocket(0, InetAddress.getByName(LOCAL));
            server.setSoTimeout(1700);
            link = new MobileVideoLink(LOCAL, server.getLocalPort(), session, this);
        }

        @Override public void close() { link.close(); server.close(); }
        @Override public void ready() {
            locked |= Thread.holdsLock(link);
            starts.incrementAndGet();
            ready.countDown();
        }
        @Override public void video(byte[] packet, int generation) {
            locked |= Thread.holdsLock(link);
            lastGeneration = generation;
            Runnable action = onFrame;
            frames.offer(ByteBuffer.wrap(packet).getInt(2));
            if (action != null) action.run();
        }
        @Override public void requestKey() {
            locked |= Thread.holdsLock(link);
            keys.incrementAndGet();
            keyRequest.countDown();
        }
        @Override public void failed() {
            locked |= Thread.holdsLock(link);
            failedAt = System.nanoTime();
            failures.incrementAndGet();
            failed.countDown();
        }

        byte[] read(int type) throws Exception {
            DatagramPacket packet = new DatagramPacket(new byte[128], 128);
            server.receive(packet);
            if (client == null) client = packet.getSocketAddress();
            assertEquals(client, packet.getSocketAddress());
            assertEquals(type == 0x30 ? 59 : 75, packet.getLength());
            byte[] bytes = Arrays.copyOf(packet.getData(), packet.getLength());
            assertArrayEquals(new byte[]{'P', 'V', (byte)type}, Arrays.copyOf(bytes, 3));
            assertArrayEquals(ID, Arrays.copyOfRange(bytes, 3, 11));
            assertArrayEquals(sign(bytes.clone()), bytes);
            return bytes;
        }

        void send(byte[] packet) throws Exception {
            server.send(new DatagramPacket(packet, packet.length, client));
        }

        void connect() throws Exception {
            link.start();
            send(challenge(read(0x30)));
            read(0x31);
            assertTrue(ready.await(1, TimeUnit.SECONDS));
        }

        void expect(int id) throws Exception {
            assertEquals(Integer.valueOf(id), frames.poll(1, TimeUnit.SECONDS));
        }
    }

    private static Peer trial() throws Exception {
        return new Peer(offer().put("type", "mobile_retry_offer"));
    }

    @Test public void recoveryRequiresFourDistinctFreshRepliesThenDeliversVideo() throws Exception {
        try (Peer peer = trial()) {
            peer.link.start();
            byte[] previous = null;
            for (int i = 0; i < 4; i++) {
                byte[] reply = challenge(peer.read(0x30));
                assertEquals(0, peer.starts.get());
                if (previous != null) {
                    assertFalse(Arrays.equals(previous, reply));
                    peer.send(previous);
                }
                peer.send(reply);
                peer.send(reply);
                previous = reply;
            }
            previous[2] = 0x31;
            assertArrayEquals(sign(previous), peer.read(0x31));
            assertTrue(peer.ready.await(1, TimeUnit.SECONDS));
            peer.link.configure(7, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 7, 1));
            peer.expect(1);
            assertEquals(1, peer.starts.get());
            assertEquals(0, peer.failures.get());
            assertFalse(peer.locked);
        }
    }

    @Test public void recoveryRejectsStaleForgedAndUnevenTrialsWithinOneDeadline() throws Exception {
        try (Peer stale = trial(); Peer forged = trial(); Peer uneven = trial()) {
            Peer[] peers = {stale, forged, uneven};
            for (Peer peer : peers) peer.link.start();
            byte[] late = null;
            for (int i = 0; i < 5; i++) {
                byte[] first = challenge(stale.read(0x30));
                byte[] second = challenge(forged.read(0x30));
                byte[] third = challenge(uneven.read(0x30));
                if (i == 2) {
                    // The missing third sample splits each sequence of five.
                    late = first;
                    second[74] ^= 1;
                } else {
                    if (i == 3) stale.send(late);
                    stale.send(first);
                }
                forged.send(second);
                if (i == 2) Thread.sleep(200);
                uneven.send(third);
            }
            for (Peer peer : peers) {
                assertTrue(peer.failed.await(1500, TimeUnit.MILLISECONDS));
                assertEquals(0, peer.starts.get());
                assertEquals(1, peer.failures.get());
                assertTrue(peer.frames.isEmpty());
            }
        }
    }

    @Test public void invalidSessionOrAddressCannotOpenATransport() throws Exception {
        for (String host : new String[]{"localhost", "127.0.0.2", "192.168.001.1", "10.999.1.1", "203.0.113.1"}) {
            assertThrows(JSONException.class, () -> new MobileVideoLink(host, 8443, offer(), null));
        }
        for (int port : new int[]{0, 65536}) {
            assertThrows(JSONException.class, () -> new MobileVideoLink(LOCAL, port, offer(), null));
        }
        for (String field : new String[]{"id", "key", "proof"}) {
            for (Object bad : new Object[]{JSONObject.NULL, 1234567812345678L, "a", "gg".repeat(32), "ab".repeat(33)}) {
                assertThrows(JSONException.class, () -> new MobileVideoLink(LOCAL, 8443, offer().put(field, bad), null));
            }
        }
    }

    @Test public void rejectsUnboundOrInvalidRepliesThenRetriesBothLegs() throws Exception {
        try (Peer peer = new Peer(); DatagramSocket other = new DatagramSocket(0, InetAddress.getByName(LOCAL))) {
            peer.link.start();
            peer.link.start();
            byte[] first = peer.read(0x30);
            byte[] response = challenge(first);
            other.send(new DatagramPacket(response, response.length, peer.client));
            for (int pos : new int[]{0, 2, 8, 11, 74}) {
                byte[] changed = response.clone();
                changed[pos] ^= 1;
                peer.send(pos == 74 ? changed : sign(changed));
            }
            peer.send(Arrays.copyOf(response, 76));
            byte[] second = peer.read(0x30);
            assertFalse(Arrays.equals(Arrays.copyOfRange(first, 11, 27), Arrays.copyOfRange(second, 11, 27)));
            assertEquals(0, peer.starts.get());
            peer.send(response); // delayed reply to the first, still live probe
            response[2] = 0x31;
            assertArrayEquals(sign(response), peer.read(0x31));
            assertArrayEquals(response, peer.read(0x31)); // first confirmation was lost
            assertEquals(1, peer.starts.get());
            assertFalse(peer.locked);
        }
    }

    @Test public void meshForwarderMayBindUdpAfterTheFirstProbe() throws Exception {
        try (Peer peer = new Peer()) {
            SocketAddress address = peer.server.getLocalSocketAddress();
            peer.server.close();
            peer.link.start();
            // A connected UDP socket may see ICMP port unreachable immediately.
            assertFalse(peer.failed.await(120, TimeUnit.MILLISECONDS));
            peer.server = new DatagramSocket(address);
            peer.server.setSoTimeout(1700);
            peer.connect();
            peer.link.configure(1, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 1));
            peer.expect(1);
            assertEquals(1, peer.starts.get());
            assertEquals(0, peer.failures.get());
        }
    }

    @Test public void meshKeepaliveOnlyRefreshesTheForwarderAndNeverCountsAsVideo() throws Exception {
        try (Peer peer = new Peer(); DatagramSocket source = new DatagramSocket(0, InetAddress.getByName(LOCAL))) {
            peer.connect();
            peer.link.configure(1, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 1));
            peer.expect(1);
            long sent = peer.link.keepMeshAlive(source, 10, 30_009);
            assertEquals(10, sent);
            sent = peer.link.keepMeshAlive(source, sent, 30_010);
            assertEquals(30_010, sent);
            assertEquals(sent, peer.link.keepMeshAlive(source, sent, 60_009));
            DatagramPacket hello = new DatagramPacket(new byte[128], 128);
            peer.server.receive(hello);
            assertArrayEquals(new byte[]{'P', 'V', 0x05}, Arrays.copyOf(hello.getData(), hello.getLength()));
            peer.send(new byte[]{'P', 'V', (byte)0x87});
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 1, 2));
            peer.expect(2);
            assertEquals(2, peer.link.receivedFrames());
            assertEquals(0, peer.link.lostFrames());
            peer.link.close();
            assertEquals(sent, peer.link.keepMeshAlive(source, sent, 60_010));
        }
        try (MobileVideoLink lan = new MobileVideoLink("192.168.1.2", 8443, offer(), null);
             DatagramSocket closed = new DatagramSocket(null)) {
            closed.close(); // The LAN path must not attempt a send.
            assertEquals(10, lan.keepMeshAlive(closed, 10, 60_010));
        }
    }

    @Test public void firstKeyframeMayArriveJustBeforeWssDescription() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.send(VideoDatagramsTest.keyPacket(KEY, 7, 1));
            assertNull(peer.frames.poll(20, TimeUnit.MILLISECONDS));
            peer.link.configure(7, 0);
            peer.expect(1);
            assertEquals(7, peer.lastGeneration);
            assertEquals(0, peer.link.lostFrames());
        }
    }

    @Test public void hdrRestartKeepsEarlyKeyAndDeltasUntilControlConfirmsNewCodec() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.link.configure(255, 1);
            for (byte[] bytes : VideoDatagramsTest.hevcKeyPackets(KEY, 255, 1)) peer.send(bytes);
            peer.expect(1);
            // HDR restart changes codec and wraps generation. UDP wins the
            // race with mobile_init, followed by an old reordered packet.
            peer.send(VideoDatagramsTest.keyPacket(KEY, 0, 2));
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 0, 3));
            for (byte[] bytes : VideoDatagramsTest.hevcKeyPackets(KEY, 255, 1)) peer.send(bytes);
            assertNull(peer.frames.poll(40, TimeUnit.MILLISECONDS));
            peer.link.configure(0, 0);
            peer.expect(2);
            peer.expect(3);
            assertEquals(0, peer.lastGeneration);
            assertEquals(0, peer.link.lostFrames());
        }
    }

    @Test public void earlyPacketsCannotInterruptVideoOrBypassControlAndAuthentication() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.link.configure(7, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 7, 1));
            peer.expect(1);
            byte[] bad = VideoDatagramsTest.keyPacket(KEY, 8, 3);
            bad[bad.length - 1] ^= 1;
            peer.send(bad);
            for (byte[] bytes : VideoDatagramsTest.hevcKeyPackets(KEY, 8, 4)) peer.send(bytes);
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 7, 2));
            peer.expect(2);
            peer.link.configure(8, 0);
            assertNull(peer.frames.poll(40, TimeUnit.MILLISECONDS));
            peer.send(VideoDatagramsTest.keyPacket(KEY, 8, 5));
            peer.expect(5);
            assertEquals(3, peer.link.receivedFrames());
        }
    }

    @Test public void onlyConfiguredGenerationFromConnectedPeerCanDeliverFrames() throws Exception {
        try (Peer peer = new Peer(); DatagramSocket other = new DatagramSocket(0, InetAddress.getByName(LOCAL))) {
            peer.connect();
            peer.send(VideoDatagramsTest.keyPacket(KEY, 254, 1));
            assertNull(peer.frames.poll(150, TimeUnit.MILLISECONDS));
            peer.link.configure(255, 0);
            byte[] otherFrame = VideoDatagramsTest.keyPacket(KEY, 255, 2);
            other.send(new DatagramPacket(otherFrame, otherFrame.length, peer.client));
            peer.send(VideoDatagramsTest.keyPacket(KEY, 254, 3));
            peer.send(VideoDatagramsTest.keyPacket(KEY, 255, 4));
            peer.expect(4);
            assertEquals(255, peer.lastGeneration);
            peer.link.configure(0, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 255, 5));
            peer.send(VideoDatagramsTest.keyPacket(KEY, 0, 6));
            peer.expect(6);
            assertEquals(0, peer.lastGeneration);
            assertEquals(2, peer.link.receivedFrames());
            assertEquals(4, peer.link.lostFrames());
            assertFalse(peer.locked);
        }
    }

    @Test public void drainsRepairsAndInvalidatesQueuedFramesDuringReconfiguration() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.link.configure(1, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 1));
            peer.expect(1);
            byte[] second = VideoDatagramsTest.deltaPacket(KEY, 1, 2);
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 1, 3));
            peer.send(second);
            peer.expect(2);
            peer.expect(3);
            peer.onFrame = () -> peer.link.configure(2, 0);
            byte[] fourth = VideoDatagramsTest.deltaPacket(KEY, 1, 4);
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 1, 5));
            peer.send(fourth);
            peer.expect(4);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 2, 6));
            peer.expect(6);
            assertFalse(peer.locked);
        }
    }

    @Test public void idleReceiveTickExpiresMissingReferenceWithoutAnotherDatagram() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.link.configure(1, 0);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 1));
            peer.expect(1);
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 1, 3)); // frame 2 never arrives
            assertTrue(peer.keyRequest.await(2, TimeUnit.SECONDS));
            assertTrue(peer.frames.isEmpty());
            assertEquals(2, peer.link.lostFrames());
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 4));
            peer.expect(4);
            assertFalse(peer.locked);
        }
    }

    @Test public void unchangedHostStaysOnUdpButNewFramesCannotMaskABrokenPath() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.link.configure(1, 0, true);
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 1));
            peer.expect(1);
            for (int i = 0; i < 5; i++) {
                peer.link.hostSent(1, System.nanoTime() / 1_000_000L);
                assertFalse(peer.failed.await(850, TimeUnit.MILLISECONDS));
            }
            assertEquals(0, peer.keys.get());
            peer.send(VideoDatagramsTest.deltaPacket(KEY, 1, 2));
            peer.expect(2);
            peer.link.hostSent(3, System.nanoTime() / 1_000_000L);
            assertTrue(peer.keyRequest.await(1, TimeUnit.SECONDS));
            assertTrue(peer.failed.await(5, TimeUnit.SECONDS));
            assertEquals(1, peer.failures.get());
        }
    }

    @Test public void closingDuringCallbackDoesNotWaitForTheWorkerOrTriggerFallback() throws Exception {
        try (Peer peer = new Peer()) {
            peer.connect();
            peer.link.configure(1, 0);
            CountDownLatch release = new CountDownLatch(1), done = new CountDownLatch(1);
            peer.onFrame = () -> {
                try { release.await(2, TimeUnit.SECONDS); }
                catch (InterruptedException interrupted) { Thread.currentThread().interrupt(); }
                finally { done.countDown(); }
            };
            peer.send(VideoDatagramsTest.keyPacket(KEY, 1, 1));
            peer.expect(1);
            peer.link.close();
            assertEquals(1, done.getCount());
            release.countDown();
            assertTrue(done.await(1, TimeUnit.SECONDS));
            peer.link.start();
            assertFalse(peer.failed.await(100, TimeUnit.MILLISECONDS));
            assertFalse(peer.locked);
        }
    }

    @Test public void boundedHandshakeConfigurationAndFrameTimeoutsEachFailOnlyOnce() throws Exception {
        try (Peer silent = new Peer(); Peer noConfig = new Peer(); Peer noFrame = new Peer()) {
            long start = System.nanoTime();
            silent.link.start();
            silent.read(0x30);
            noConfig.connect();
            noFrame.connect();
            noFrame.link.configure(1, 0);
            noFrame.send(new byte[1201]);
            assertTrue(silent.failed.await(3, TimeUnit.SECONDS));
            noFrame.link.configure(1, 0); // duplicate configuration cannot extend the timeout
            assertTrue(noFrame.failed.await(3, TimeUnit.SECONDS));
            assertTrue(noConfig.failed.await(3, TimeUnit.SECONDS));
            assertTrue(silent.failedAt - start >= 1_900_000_000L);
            assertTrue(noFrame.failedAt - start >= 3_900_000_000L);
            assertTrue(noConfig.failedAt - start >= 5_900_000_000L);
            assertEquals(0, silent.starts.get());
            assertEquals(0, noConfig.keys.get());
            assertTrue(noFrame.keys.get() > 0 && noFrame.keys.get() <= 8);
            for (Peer peer : new Peer[]{silent, noConfig, noFrame}) {
                peer.link.close();
                assertEquals(1, peer.failures.get());
                assertFalse(peer.locked);
            }
        }
    }
}
