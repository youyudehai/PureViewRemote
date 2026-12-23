package io.pureview.remote;

import java.io.ByteArrayOutputStream;
import java.nio.ByteBuffer;
import java.util.ArrayDeque;

/** PureView WebCodecs packets. Only the access unit, in Android's framing, enters MediaCodec. */
final class VideoFormat {
    static final int HEADER = 18;
    static final int MAX_PACKET = 8 * 1024 * 1024;
    static final int MAX_DESCRIPTION = 128 * 1024;
    private static final byte[] START = {0, 0, 0, 1};

    final String mime;
    final byte[] csd0;
    final byte[] csd1;
    private final int lengthBytes;

    private VideoFormat(String mime, byte[] csd0, byte[] csd1, int lengthBytes) {
        this.mime = mime;
        this.csd0 = csd0;
        this.csd1 = csd1;
        this.lengthBytes = lengthBytes;
    }

    private static void check(boolean valid) {
        if (!valid) throw new IllegalArgumentException("Invalid video stream");
    }

    static VideoFormat parse(String codec, byte[] config, boolean annexB) {
        // UDP keyframes already carry in-band parameter sets. Never treat the
        // start code as an MP4 NAL length, even when the host sent avcC/hvcC too.
        if (annexB && !codec.startsWith("av01")) {
            check(config.length <= MAX_DESCRIPTION);
            return parse(codec, new byte[0]);
        }
        return parse(codec, config);
    }

    static VideoFormat parse(String codec, byte[] config) {
        check(config.length <= MAX_DESCRIPTION);
        String tag = codec.contains(".") ? codec.substring(0, codec.indexOf('.')) : codec;
        if ("av01".equals(tag)) {
            // av1C is the complete decoder configuration record. AV1 samples are already OBUs.
            check(config.length == 0 || (config.length >= 4 && (config[0] & 255) == 0x81));
            return new VideoFormat("video/av01", config, null, 0);
        }
        boolean hevc = "hvc1".equals(tag) || "hev1".equals(tag);
        check(hevc || "avc1".equals(tag) || "avc3".equals(tag));
        if (config.length == 0) {
            // Only accept in-band Annex B when there is no MP4 configuration record.
            return new VideoFormat(hevc ? "video/hevc" : "video/avc", config, null, -1);
        }
        check(config[0] == 1 && config.length >= (hevc ? 23 : 7));
        ByteBuffer in = ByteBuffer.wrap(config);
        int length = (config[hevc ? 21 : 4] & 3) + 1;
        check(length != 3);
        ByteArrayOutputStream sps = new ByteArrayOutputStream();
        ByteArrayOutputStream pps = new ByteArrayOutputStream();
        if (!hevc) {
            in.position(5);
            readSets(in, in.get() & 31, false, 7, sps);
            check(in.hasRemaining());
            readSets(in, in.get() & 255, false, 8, pps);
            check(sps.size() > 0 && pps.size() > 0);
            return new VideoFormat("video/avc", sps.toByteArray(), pps.toByteArray(), length);
        }
        ByteArrayOutputStream vps = new ByteArrayOutputStream();
        in.position(22);
        int arrays = in.get() & 255;
        for (int i = 0; i < arrays; i++) {
            check(in.remaining() >= 3);
            int type = in.get() & 63;
            ByteArrayOutputStream out = type == 32 ? vps : type == 33 ? sps : type == 34 ? pps : null;
            readSets(in, in.getShort() & 65535, true, type, out);
        }
        check(vps.size() > 0 && sps.size() > 0 && pps.size() > 0 && !in.hasRemaining());
        // HEVC uses a single csd-0 in VPS, SPS, PPS order, regardless of hvcC array order.
        vps.write(sps.toByteArray(), 0, sps.size());
        vps.write(pps.toByteArray(), 0, pps.size());
        return new VideoFormat("video/hevc", vps.toByteArray(), null, length);
    }

    private static void readSets(ByteBuffer in, int count, boolean hevc, int type, ByteArrayOutputStream out) {
        for (int n = 0; n < count; n++) {
            check(in.remaining() >= 2);
            int length = in.getShort() & 65535;
            check(length >= (hevc ? 2 : 1) && length <= in.remaining());
            int first = in.get(in.position()) & 255;
            check((hevc ? (first >> 1) & 63 : first & 31) == type);
            if (out != null) {
                out.write(START, 0, START.length);
                out.write(in.array(), in.position(), length);
            }
            in.position(in.position() + length);
        }
    }

    // Some device decoders require an explicit configuration at configure()
    // time even with in-band Annex B. Keep only the headers for a retry, never
    // the picture. Limit scanning to the prefix of the first key of this stream.
    VideoFormat withInBandConfig(byte[] key) {
        if (lengthBytes != -1 || !valid(key) || key[1] != 1) return this;
        boolean hevc = mime.equals("video/hevc");
        byte[][] sets = new byte[hevc ? 3 : 2][];
        int limit = Math.min(key.length, HEADER + MAX_DESCRIPTION);
        int start = -1, count = 0;
        for (int i = HEADER + 2; i < limit; i++) {
            if (key[i] != 1 || key[i - 1] != 0 || key[i - 2] != 0) continue;
            if (start >= 0) {
                int end = i - 2;
                while (end > start && key[end - 1] == 0) end--;
                if (end - start < (hevc ? 3 : 2)) return this;
                int type = hevc ? (key[start] >> 1) & 63 : key[start] & 31;
                int slot = hevc ? type - 32 : type - 7;
                if (slot >= 0 && slot < sets.length && sets[slot] == null) {
                    byte[] nal = new byte[4 + end - start];
                    nal[3] = 1;
                    System.arraycopy(key, start, nal, 4, end - start);
                    sets[slot] = nal;
                    if (++count == sets.length) {
                        if (!hevc) return new VideoFormat(mime, sets[0], sets[1], -1);
                        ByteBuffer csd = ByteBuffer.allocate(sets[0].length + sets[1].length + sets[2].length);
                        for (byte[] set : sets) csd.put(set);
                        return new VideoFormat(mime, csd.array(), null, -1);
                    }
                }
            }
            start = i + 1;
        }
        return this;
    }

    static boolean valid(byte[] packet) {
        return packet != null && packet.length > HEADER && packet.length <= MAX_PACKET
                && packet[0] == 1 && (packet[1] & ~1) == 0 && packet[10] >= 0;
    }

    /** Write directly to the decoder input without allocating another frame-sized buffer. */
    long writeSample(byte[] packet, ByteBuffer destination) {
        check(valid(packet));
        ByteBuffer in = ByteBuffer.wrap(packet);
        long pts = in.getLong(10);
        in.position(HEADER);
        if (lengthBytes <= 0) {
            if (lengthBytes < 0) {
                check(in.remaining() > 3 && packet[HEADER] == 0 && packet[HEADER + 1] == 0
                        && (packet[HEADER + 2] == 1 || (in.remaining() > 4 && in.getInt(HEADER) == 1)));
            }
            check(in.remaining() <= destination.remaining());
            destination.put(in);
        } else {
            while (in.hasRemaining()) {
                check(in.remaining() >= lengthBytes);
                int size = 0;
                for (int i = 0; i < lengthBytes; i++) size = (size << 8) | (in.get() & 255);
                check(size > 0 && size <= in.remaining() && size <= destination.remaining() - 4);
                destination.put(START);
                destination.put(packet, in.position(), size);
                in.position(in.position() + size);
            }
        }
        return pts;
    }

    static final class Frame {
        final byte[] packet;
        final long receivedMs;

        Frame(byte[] packet, long receivedMs) {
            this.packet = packet;
            this.receivedMs = receivedMs;
        }
    }

    /** Called under the player's queue lock. Never skip a reference and resume on a delta. */
    static final class Frames {
        private static final int MAX_FRAMES = 6;
        // A single repair can unblock a full UDP window before the codec
        // worker runs. Permit these references without growing a paced queue.
        private static final int BURST_FRAMES = 12, BURST_MS = 48;
        private static final int RECOVERY_RETRY_MS = 600;
        // Prefer decoding a short burst to waiting for a periodic keyframe.
        private static final int MAX_AGE_MS = 180;
        private final ArrayDeque<Frame> queue = new ArrayDeque<>();
        private int bytes, next, requests;
        private long firstRequest, drainUntil;
        private boolean needsKey = true;

        void discard() {
            queue.clear();
            bytes = 0;
            drainUntil = 0;
            needsKey = true;
        }

        // A decoder that failed to start may still have a fresh, unconsumed
        // keyframe. Otherwise a new decoder cannot use any queued deltas.
        void forRestart(long now) {
            Frame first = queue.peekFirst();
            if (first == null || (first.packet[1] & 1) == 0 || expired(now)) {
                discard();
                requests = 0;
            }
        }

        private boolean expired(long now) {
            Frame first = queue.peekFirst();
            return first != null && now - first.receivedMs >= MAX_AGE_MS;
        }

        private boolean full(long now) {
            if (queue.size() >= BURST_FRAMES) return true;
            if (queue.size() < MAX_FRAMES || now < drainUntil) return false;
            // MediaCodec configuration can take longer than six frames.
            // Keep the pending IDR and its chain until the first dequeue.
            Frame first = queue.getFirst();
            return (first.packet[1] & 1) == 0 && now - first.receivedMs >= BURST_MS;
        }

        boolean offer(byte[] packet, long now) {
            if (!valid(packet)) {
                discard();
                return false;
            }
            int seq = ByteBuffer.wrap(packet).getInt(2);
            if ((packet[1] & 1) != 0) {
                queue.clear();
                bytes = 0;
                drainUntil = 0;
                needsKey = false;
                requests = 0;
            } else if (expired(now)) {
                discard();
                return false;
            } else if (needsKey || seq != next) {
                // A gap invalidates subsequent deltas, not the valid prefix.
                needsKey = true;
                return false;
            } else if (full(now) || bytes + packet.length > MAX_PACKET) {
                discard();
                return false;
            }
            next = seq + 1;
            queue.addLast(new Frame(packet, now));
            bytes += packet.length;
            return true;
        }

        Frame poll(long now) {
            if (expired(now)) discard();
            Frame frame = queue.pollFirst();
            if (frame != null) {
                bytes -= frame.packet.length;
                // Incoming deltas can race the first few decoder callbacks.
                // One fixed catch-up window, never extended by further polls.
                if (queue.size() < MAX_FRAMES) drainUntil = 0;
                else if (drainUntil == 0) drainUntil = now + BURST_MS;
            }
            return frame;
        }

        /** A second break can hit the shared 500 ms IDR cooldown. Retry once,
         * only while packets still arrive, and never after a fresh key. */
        boolean takeRecovery(long now) {
            if (!needsKey || requests >= 2) return false;
            if (requests == 0) firstRequest = now;
            else if (now - firstRequest < RECOVERY_RETRY_MS) return false;
            requests++;
            return true;
        }
    }
}
