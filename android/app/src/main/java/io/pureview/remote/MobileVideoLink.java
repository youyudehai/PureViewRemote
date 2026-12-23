package io.pureview.remote;

import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.PortUnreachableException;
import java.net.SocketTimeoutException;
import java.net.UnknownHostException;
import java.nio.ByteBuffer;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.ArrayList;
import java.util.Arrays;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.json.JSONException;
import org.json.JSONObject;

/** Single-use video transport. Authentication and stream selection stay on the pinned WSS session. */
final class MobileVideoLink implements AutoCloseable {
    interface Listener {
        void ready();
        void video(byte[] packet, int generation);
        void requestKey();
        default void repair(VideoDatagrams.Repair request, int generation) {}
        void failed();
    }

    private static final int RETRY_MS = 350;
    private static final int KEEPALIVE_MS = 30_000;
    private static final int EARLY_MS = 150, EARLY_PACKETS = 1024;
    private static final byte[] C_HELLO = {'P', 'V', 0x05};
    private static final int MAX_PACKET = 1200;
    private final InetSocketAddress destination;
    private final boolean mesh, recovering;
    private final byte[] id, key, proof;
    private final Listener listener;
    private boolean started;
    private DatagramSocket socket;
    private volatile boolean closed;
    private volatile Config requested;
    private volatile SentFrame sentFrame;
    private volatile long lost, received, repaired;

    private static final class Config {
        final int generation, codec;
        final boolean repairs;
        Config(int generation, int codec, boolean repairs) {
            this.generation = generation;
            this.codec = codec;
            this.repairs = repairs;
        }
    }

    private static final class SentFrame {
        final Config stream;
        final long id, probe;
        SentFrame(Config stream, long id, long probe) {
            this.stream = stream;
            this.id = id;
            this.probe = probe;
        }
    }

    MobileVideoLink(String host, int port, JSONObject offer, Listener listener) throws JSONException {
        // The host comes from the verified pairing or our own local forwarder.
        // Never take an endpoint from the offer or perform DNS resolution here.
        if (port < 1 || port > 65535 || host == null || !host.matches("[0-9]{1,3}(?:\\.[0-9]{1,3}){3}"))
            throw new JSONException("视频地址无效");
        String[] octets = host.split("\\.");
        byte[] ip = new byte[4];
        for (int i = 0; i < 4; i++) {
            int value = Integer.parseInt(octets[i]);
            if (value > 255 || !octets[i].equals(Integer.toString(value))) throw new JSONException("视频地址无效");
            ip[i] = (byte)value;
        }
        try {
            InetAddress address = InetAddress.getByAddress(ip);
            if (!address.isSiteLocalAddress() && !"127.0.0.1".equals(host)) throw new JSONException("视频地址无效");
            destination = new InetSocketAddress(address, port);
            mesh = address.isLoopbackAddress(); // Only our mesh forwarder uses loopback.
        } catch (UnknownHostException invalid) {
            throw new JSONException("视频地址无效");
        }
        id = field(offer, "id", 8);
        recovering = "mobile_retry_offer".equals(offer.optString("type"));
        key = field(offer, "key", 32);
        proof = field(offer, "proof", 32);
        this.listener = listener;
    }

    private static byte[] field(JSONObject offer, String name, int size) throws JSONException {
        Object value = offer == null ? null : offer.opt(name);
        if (!(value instanceof String)) throw new JSONException("视频通道参数无效");
        String hex = (String)value;
        if (hex.length() != size * 2 || !hex.matches("[0-9a-fA-F]+")) throw new JSONException("视频通道参数无效");
        byte[] result = new byte[size];
        for (int i = 0; i < size; i++) {
            int high = Character.digit(hex.charAt(i * 2), 16);
            result[i] = (byte)((high << 4) | Character.digit(hex.charAt(i * 2 + 1), 16));
        }
        return result;
    }

    synchronized void start() {
        if (closed || started) return;
        started = true;
        Thread worker = new Thread(this::run, "PureView-UDP");
        worker.setDaemon(true);
        worker.start();
    }

    void configure(int gen, int codecId) { configure(gen, codecId, false); }

    synchronized void configure(int gen, int codecId, boolean repairs) {
        if (closed || !started || gen < 0 || gen > 255 || codecId < 0 || codecId > 1) return;
        if (requested == null || gen != requested.generation || codecId != requested.codec) {
            requested = new Config(gen, codecId, repairs);
            notifyAll();
        }
    }

    // Only fresh, matched pongs on the pinned control socket can confirm that
    // the host has not enqueued any new frames. UDP probes never extend life.
    void hostSent(long id, long probe) {
        Config stream = requested;
        if (stream != null && id > 0 && id <= 0xffffffffL)
            sentFrame = new SentFrame(stream, id, probe);
    }

    // UDP may overtake the WSS description for the very first keyframe.
    // Keep the current datagram in place and let the socket buffer the rest
    // briefly. Only configure() from the pinned connection can choose a codec.
    private synchronized void awaitInitialConfig() throws IOException {
        long end = millis() + 100;
        while (!closed && requested == null) {
            long remaining = end - millis();
            if (remaining <= 0) break;
            try { wait(remaining); }
            catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                throw new IOException(interrupted);
            }
        }
    }

    long lostFrames() { return lost; }
    long receivedFrames() { return received; }
    long repairedFrames() { return repaired; }

    private static long millis() { return System.nanoTime() / 1_000_000L; }

    private static int receive(DatagramSocket link, DatagramPacket packet) throws IOException {
        // DatagramPacket retains the length of the previous receive. Keep one
        // extra byte so an oversized datagram can never pass as a valid one.
        packet.setLength(MAX_PACKET + 1);
        try {
            link.receive(packet);
            return packet.getLength();
        } catch (SocketTimeoutException idle) {
            return 0;
        }
    }

    private void send(DatagramSocket link, byte[] packet) throws IOException {
        link.send(new DatagramPacket(packet, packet.length, destination));
    }

    // Video travels mostly inbound. Keep the forwarder's outbound UDP mapping
    // alive without replaying a proof, starting another timer or extending the
    // video deadline. The three-byte S_HELLO_OK is never accepted as a frame.
    long keepMeshAlive(DatagramSocket link, long lastSent, long now) throws IOException {
        if (!mesh || closed || now - lastSent < KEEPALIVE_MS) return lastSent;
        send(link, C_HELLO);
        return now;
    }

    private byte[] handshake(DatagramSocket link, DatagramPacket packet)
            throws IOException, GeneralSecurityException {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(proof, "HmacSHA256"));
        SecureRandom random = new SecureRandom();
        byte[] nonce = new byte[16];
        // The host keeps each challenge alive for two seconds. A reply to
        // any of this handshake's six probes may arrive after a later probe.
        ArrayList<byte[]> probes = new ArrayList<>(6);
        byte[] hello = ByteBuffer.allocate(59).put((byte)'P').put((byte)'V').put((byte)0x30).put(id).array();
        link.setSoTimeout(50);
        long retry = millis(), deadline = retry + 2000;
        int streak = 0, previous = 0;
        long low = Long.MAX_VALUE, high = 0;
        while (!closed && millis() < deadline) {
            try {
                if (millis() >= retry) {
                    retry = millis() + RETRY_MS;
                    random.nextBytes(nonce);
                    System.arraycopy(nonce, 0, hello, 11, nonce.length);
                    mac.update(hello, 0, 27);
                    mac.doFinal(hello, 27);
                    send(link, hello);
                    probes.add(Arrays.copyOfRange(hello, 3, 27));
                }
                if (receive(link, packet) != 75 || closed || millis() >= deadline) continue;
                byte[] challenge = packet.getData();
                if (challenge[0] != 'P' || challenge[1] != 'V' || challenge[2] != (byte)0xb0) continue;
                byte[] echo = Arrays.copyOfRange(challenge, 3, 27);
                boolean known = false;
                for (byte[] probe : probes) if (Arrays.equals(probe, echo)) known = true;
                if (!known) continue;
                mac.update(challenge, 0, 43);
                if (!MessageDigest.isEqual(mac.doFinal(), Arrays.copyOfRange(challenge, 43, 75))) continue;
                if (recovering) {
                    // During a retry WSS stays live. Require consecutive fresh
                    // round trips, never counting old or duplicate challenges.
                    int index = probes.size();
                    long rtt = millis() - (retry - RETRY_MS);
                    if (previous == index || rtt > 300 || !Arrays.equals(probes.get(index - 1), echo))
                        continue;
                    if (index != previous + 1 || Math.max(high, rtt) - Math.min(low, rtt) > 120) {
                        streak = 0;
                        low = Long.MAX_VALUE;
                        high = 0;
                    }
                    previous = index;
                    low = Math.min(low, rtt);
                    high = Math.max(high, rtt);
                    if (++streak < 4) continue;
                }
                byte[] confirm = Arrays.copyOf(challenge, 75);
                confirm[2] = 0x31;
                mac.update(confirm, 0, 43);
                mac.doFinal(confirm, 43);
                send(link, confirm);
                return confirm;
            } catch (PortUnreachableException starting) {
                // TCP may be listening before EasyTier binds its UDP port.
                // Retry on the existing cadence within the original deadline.
                if (!mesh) throw starting;
            }
        }
        return null;
    }

    private void stream(DatagramSocket link, DatagramPacket packet, byte[] confirm, VideoDatagrams video)
            throws IOException {
        long sent = millis(), retry = sent + RETRY_MS, deadline = sent + 6000;
        long nextKey = sent, lastSent = sent;
        ArrayList<byte[]> early = new ArrayList<>();
        long earlyUntil = 0;
        Config active = null;
        listener.ready();
        while (!closed && millis() < deadline) {
            long now = millis();
            if ((requested == null || recovering && received == 0) && now >= retry && now - sent < 2000) {
                send(link, confirm);
                retry = now + RETRY_MS;
            }
            int size = receive(link, packet);
            if (requested == null && size > 17 && size <= MAX_PACKET
                    && packet.getData()[2] == (byte)0x91) awaitInitialConfig();
            now = millis();
            Config latest = requested;
            if (closed || now >= deadline) return;
            if (latest == null) continue;
            lastSent = keepMeshAlive(link, lastSent, now);
            if (!early.isEmpty() && now >= earlyUntil) early.clear();
            if (active != latest) {
                if (active == null) {
                    link.setSoTimeout(15);
                    deadline = now + 4000;
                }
                // An encoder change can end a long static period. Give its
                // first new reference the usual deadline, once per output.
                if (video.deliveredId() != 0) deadline = now + 4000;
                video.configure(latest.generation, latest.codec);
                // Only mobile_init selects the generation. Reapply all normal
                // frame validation, authentication and replay checks.
                for (byte[] bytes : early) video.accept(bytes, bytes.length, now);
                early.clear();
                active = latest;
                nextKey = Math.max(nextKey, now + 300);
            }
            if (size > 17 && size <= MAX_PACKET) {
                byte[] data = packet.getData();
                // An HDR/codec restart can send its keyframe over UDP before
                // mobile_init arrives on WSS. Hold at most 1.2 MiB of sealed
                // packets for the next generation without blocking live video.
                if ((data[4] & 255) == ((active.generation + 1) & 255)
                        && data[0] == 'P' && data[1] == 'V'
                        && (data[2] == (byte)0x91 || data[2] == (byte)0x93)
                        && early.size() < EARLY_PACKETS) {
                    if (early.isEmpty()) earlyUntil = now + EARLY_MS;
                    early.add(Arrays.copyOf(data, size));
                } else {
                    video.accept(data, size, now);
                }
            }
            // A repair can release several dependent frames. An idle tick can
            // also expire a missing reference. Only this thread owns video.
            while (!closed && active == requested) {
                byte[] frame = video.poll(now);
                if (frame != null) {
                    received = video.receivedFrames();
                    repaired = video.repairedFrames();
                }
                if (lost != video.lostFrames()) lost = video.lostFrames();
                if (frame == null || closed || active != requested) break;
                deadline = now + 4000;
                listener.video(frame, active.generation);
            }
            if (closed || active != requested) continue;
            SentFrame host = sentFrame;
            boolean idle = host != null && host.stream == active && host.id == video.deliveredId()
                    && now - host.probe < 2200;
            if (idle) {
                // The decoder already has the latest desktop. Use the time of
                // the probe so a stale reply cannot indefinitely hide a cut.
                deadline = Math.max(deadline, host.probe + 4000);
            } else if (host != null && host.stream == active && video.deliveredId() > 0
                    && host.id > video.deliveredId() && now - host.probe < 2200
                    && deadline - now < 2400 && !video.keyArriving(now)) {
                // The PC confirms newer frames on the control channel. Give
                // repairs and IDR requests 1.6 s, not a full idle timeout.
                return;
            }
            if (active.repairs) {
                VideoDatagrams.Repair request = video.repair(now);
                if (request != null) listener.repair(request, active.generation);
            }
            if (!idle && now >= nextKey && video.needsKeyframe() && !video.keyArriving(now)) {
                nextKey = now + 500;
                listener.requestKey();
            }
        }
    }

    private void run() {
        try (DatagramSocket link = new DatagramSocket()) {
            synchronized (this) {
                if (closed) return;
                socket = link;
            }
            link.setBroadcast(false);
            link.setReceiveBufferSize(2 * 1024 * 1024);
            link.connect(destination);
            DatagramPacket packet = new DatagramPacket(new byte[MAX_PACKET + 1], MAX_PACKET + 1);
            byte[] confirm = handshake(link, packet);
            if (confirm == null || closed) return;
            VideoDatagrams video = new VideoDatagrams(key);
            try {
                clearSecrets();
                if (!closed) stream(link, packet, confirm, video);
            } finally {
                video.close();
            }
        } catch (IOException | GeneralSecurityException | RuntimeException failure) {
            // The authenticated WSS owner handles fallback. Do not log session material.
        } finally {
            clearSecrets();
            boolean notify;
            synchronized (this) {
                socket = null;
                notify = !closed;
                closed = true;
            }
            if (notify) listener.failed();
        }
    }

    private void clearSecrets() {
        Arrays.fill(key, (byte)0);
        Arrays.fill(proof, (byte)0);
    }

    @Override public void close() {
        DatagramSocket current;
        synchronized (this) {
            if (closed) return;
            closed = true;
            notifyAll();
            current = socket;
            if (!started) clearSecrets();
        }
        if (current != null) current.close(); // unblocks receive, never joins the worker
    }
}
