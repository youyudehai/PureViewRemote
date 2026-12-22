package io.pureview.remote;

import java.nio.ByteBuffer;
import java.security.GeneralSecurityException;
import java.util.ArrayList;
import java.util.Arrays;

import javax.crypto.Cipher;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * Single-owner UDP receive window. Only authenticated frames may advance the
 * session's sequence number or affect decoder continuity. The ordered control
 * channel, never a UDP header, selects the generation and codec.
 */
final class VideoDatagrams {
    private static final int CHUNK = 1180, GROUP = 8, DATA_HEADER = 17, FEC_HEADER = 20;
    private static final int TAG = 16, MAX_SEALED = VideoFormat.MAX_PACKET + TAG;
    private static final int MAX_CHUNKS = (MAX_SEALED + CHUNK - 1) / CHUNK;
    // Bound the reorder window; allow a short, larger burst while repairing
    // a partial IDR so later deltas cannot evict the referenced key too soon.
    private static final int WINDOW = 6, MAX_FRAMES = 10, MAX_BYTES = 12 * 1024 * 1024;
    private static final int REORDER_MS = 70, REPAIR_MS = 140, KEY_MS = 300;

    private final byte[] key;
    private final ArrayList<Assembly> frames = new ArrayList<>(MAX_FRAMES);
    private boolean closed, stalled, waiting = true;
    private int generation = -1, codec, buffered;
    private long through, received, repaired, lost, lastOutput;
    private long nextRepair, lastRepair, aheadRepair;
    private int tries;

    VideoDatagrams(byte[] key) {
        if (key == null || key.length != 32) throw new IllegalArgumentException("Expected AES-256 key");
        this.key = key.clone();
    }

    void configure(int generation, int codecId) {
        if (closed) return;
        if (generation < 0 || generation > 255 || (codecId != 0 && codecId != 1)) {
            throw new IllegalArgumentException("Invalid stream generation or codec");
        }
        if (this.generation == generation && codec == codecId) return;
        // A control message may win a race with poll(). Even when the 8-bit
        // generation wraps, an authenticated old frame must not be replayed.
        for (Assembly frame : frames) {
            if (frame.plain != null && frame.id > through) {
                lost += frame.id - through;
                through = frame.id;
            }
        }
        this.generation = generation;
        codec = codecId;
        clearWindow(); // The frame ID, and hence the GCM nonce, never resets with a codec change.
    }

    private static int u16(byte[] data, int pos) {
        return ((data[pos] & 255) << 8) | (data[pos + 1] & 255);
    }

    private static long u32(byte[] data, int pos) {
        return ((long) u16(data, pos) << 16) | u16(data, pos + 2);
    }

    /** The caller can immediately reuse its receive buffer, including for a shorter datagram. */
    void accept(byte[] packet, int length, long nowMs) {
        if (closed || packet == null || length > packet.length || length <= DATA_HEADER
                || packet[0] != 'P' || packet[1] != 'V' || (packet[4] & 255) != generation) return;
        int type = packet[2] & 255, flags = packet[3] & 255;
        boolean fec = type == 0x93;
        if (flags >>> 1 != codec || (!fec && type != 0x91)) return;
        if (fec ? length != FEC_HEADER + CHUNK : length > DATA_HEADER + CHUNK) return;
        long id = u32(packet, 5);
        if (id <= through) return; // Includes ID zero and a wrapped sequence.
        int index = u16(packet, 9), total = u16(packet, fec ? 12 : 11);
        if (total > MAX_CHUNKS || index >= total) return;
        long capture = u32(packet, fec ? 14 : 13);
        int group = 0;
        if (fec) {
            int count = packet[11] & 255;
            // pack_video_chunks overlaps the preceding group by one chunk
            // when the final parity group would otherwise have a single part.
            if (count < 2 || count > GROUP || index + count > total) return;
            group = (index + count - 1) / GROUP;
            int end = Math.min(total, (group + 1) * GROUP);
            if (index != Math.min(group * GROUP, end - 2) || index + count != end) return;
        } else if (!validSize(index, total, length - DATA_HEADER)) {
            return;
        }

        Assembly frame = null;
        for (int i = frames.size() - 1; i >= 0; --i) {
            Assembly f = frames.get(i);
            if (f.plain == null && f.expired(nowMs)) remove(i);
            else if (f.id == id) frame = f;
        }
        if (frame == null) {
            if (frames.size() >= MAX_FRAMES || buffered + CHUNK > MAX_BYTES) return;
            frame = new Assembly(id, capture, flags, total, nowMs);
            frames.add(frame);
        }
        if (frame.plain != null || frame.flags != flags || frame.capture != capture
                || frame.parts.length != total || buffered + CHUNK > MAX_BYTES) return;
        if (fec) {
            if (frame.parity[group] != null) return;
            frame.parity[group] = Arrays.copyOfRange(packet, FEC_HEADER, length);
            frame.sizes[group] = u16(packet, 18);
        } else {
            if (frame.parts[index] != null) return;
            frame.parts[index] = Arrays.copyOfRange(packet, DATA_HEADER, length);
            frame.count++;
            group = index / GROUP;
        }
        // Reserve one full chunk per retained packet. A recovered chunk uses
        // its parity block's reservation and may even use the block itself.
        frame.bytes += CHUNK;
        frame.progress = nowMs;
        buffered += CHUNK;
        frame.repair(group);
        if (frame.count == total) {
            frame.plain = open(frame);
            if (frame.plain == null) {
                remove(frames.indexOf(frame));
            } else {
                frame.parts = frame.parity = null;
            }
        }
    }

    private static boolean validSize(int index, int total, int size) {
        if (index != total - 1) return size == CHUNK;
        int length = index * CHUNK + size;
        return size > 0 && size <= CHUNK && length > VideoFormat.HEADER + TAG && length <= MAX_SEALED;
    }

    private byte[] open(Assembly frame) {
        byte[] sealed = frame.join();
        byte[] nonce = ByteBuffer.allocate(12).putLong(0).putInt((int) frame.id).array();
        byte[] aad = ByteBuffer.allocate(10).put((byte) frame.flags).put((byte) generation)
                .putInt((int) frame.id).putInt((int) frame.capture).array();
        byte[] plain;
        try {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, new SecretKeySpec(key, "AES"), new GCMParameterSpec(128, nonce));
            cipher.updateAAD(aad);
            plain = cipher.doFinal(sealed);
        } catch (GeneralSecurityException invalid) {
            return null;
        }
        if (!VideoFormat.valid(plain) || plain[1] != (frame.flags & 1)
                || u32(plain, 2) != frame.id || u32(plain, 6) != frame.capture) return null;
        int p = VideoFormat.HEADER;
        if (plain.length < p + 4 || plain[p] != 0 || plain[p + 1] != 0) return null;
        int start = plain[p + 2] == 1 ? 3 : u16(plain, p + 2) == 1 ? 4 : 0;
        return start > 0 && plain.length >= p + start + (codec == 1 ? 2 : 1) ? plain : null;
    }

    /** Drain until null after each datagram and on receive timeouts, using a monotonic clock. */
    byte[] poll(long nowMs) {
        Assembly next = null;
        long newest = through;
        int ready = 0;
        boolean expired = false;
        long oldest = nowMs;
        long pendingKey = 0;
        for (int i = frames.size() - 1; i >= 0; --i) {
            Assembly f = frames.get(i);
            if (f.plain == null) {
                if (f.expired(nowMs)) remove(i);
                else if (f.isKey() && f.count > 0) pendingKey = Math.max(pendingKey, f.id);
                continue;
            }
            ready++;
            oldest = Math.min(oldest, f.created);
            newest = Math.max(newest, f.id);
            if (f.expired(nowMs)) expired = true;
            else if (f.isKey() && (next == null || f.id > next.id)) next = f;
            else if (next == null && !waiting && f.id == through + 1) next = f;
        }
        if (next != null) {
            lost += next.id - through - 1;
            received++;
            if (next.repaired) repaired++;
            lastOutput = nowMs;
            waiting = stalled = false;
            discardThrough(next.id);
            return next.plain;
        }
        // In a newly configured stream, a delta may precede its key and the
        // previous generation may have ended with an arbitrarily large gap.
        // A requested repair on cellular can take longer than the normal
        // 70 ms reorder window. Only give the blocked chain this grace;
        // complete frames in order are always returned immediately above.
        boolean requested = lastRepair == through + 1 || aheadRepair == through + 1;
        long pending = pendingKey > 0 ? pendingKey : !waiting && requested ? through + 1 : 0;
        boolean hold = pending > 0 && pending < newest && newest - pending < MAX_FRAMES
                && ready < MAX_FRAMES - 1 && nowMs - oldest < REPAIR_MS;
        if (hold) {
            for (int i = 0; i < frames.size(); i++) {
                Assembly f = frames.get(i);
                if (f.id > pending && f.id - pending < MAX_FRAMES) f.repairWindow = true;
            }
        }
        if (!hold && (expired || ready >= WINDOW || (!waiting && newest - through > WINDOW))) {
            // Never hand the decoder dependent frames following a lost reference.
            lost += newest - through;
            waiting = true;
            discardThrough(newest);
        }
        // A lost final frame may leave no further packets to demonstrate a
        // sequence gap. Ask for an IDR, but still accept a delayed reference.
        stalled = !waiting && nowMs - lastOutput >= KEY_MS;
        return null;
    }

    private void discardThrough(long id) {
        through = id;
        for (int i = frames.size() - 1; i >= 0; --i) {
            if (frames.get(i).id <= id) remove(i);
        }
    }

    private void remove(int index) {
        buffered -= frames.remove(index).bytes;
    }

    boolean needsKeyframe() { return !closed && generation >= 0 && (waiting || stalled); }
    long deliveredId() { return waiting ? 0 : through; }

    static final class Repair {
        final long id;
        final int[] parts;

        Repair(long id, int[] parts) {
            this.id = id;
            this.parts = parts;
        }
    }

    private static boolean canOverlap(Assembly frame, long successor, long now) {
        if (frame == null) return successor <= now - 8;
        return frame.plain == null && !frame.isKey() && !frame.expired(now)
                && now - frame.progress >= 8 && frame.count > 0 && frame.parts.length - frame.count <= 12
                && (frame.parts[frame.parts.length - 1] != null || successor <= now - 8);
    }

    /** Leave time for reordering and local XOR repair. Keep at most two repairs in flight. */
    Repair repair(long now) {
        if (closed || frames.isEmpty() || now < nextRepair) return null;
        nextRepair = now + 5; // Bound scans even during a large keyframe.
        Assembly blocked = null, following = null;
        long id = through + 1;
        long successor = Long.MAX_VALUE;
        for (int i = 0; i < frames.size(); i++) {
            Assembly f = frames.get(i);
            if (f.id == through + 2) following = f;
            if (f.plain != null) {
                if (f.id > id) successor = Math.min(successor, f.created);
            } else if (f.id == id || (f.isKey() && f.id > id)) {
                blocked = f;
                id = f.id;
            }
        }
        if (id == aheadRepair) {
            lastRepair = id;
            aheadRepair = 0;
            tries = 1;
        }
        if (id == lastRepair && tries >= 2) return null;
        // A mobile round trip may exceed the 50 ms retry interval. If both
        // adjacent deltas have ended with holes, fix the next one in parallel
        // rather than spending the second slot on an in-flight retransmit.
        boolean overlap = !waiting && id == lastRepair && tries == 1 && aheadRepair == 0
                && now - (blocked == null ? successor : blocked.created) < REORDER_MS
                && canOverlap(blocked, successor, now) && canOverlap(following, successor, now);
        if (overlap) {
            blocked = following;
            id++;
        }
        int[] parts;
        if (blocked == null) {
            // A complete, authenticated successor demonstrates a gap even
            // when the (often single datagram) reference was entirely lost.
            if (waiting || successor > now - 8) return null;
            parts = new int[0];
        } else {
            if (blocked.expired(now) || (waiting && !blocked.isKey())
                    || now - blocked.progress < 8 || blocked.count == 0) return null;
            int holes = blocked.parts.length - blocked.count;
            if (holes > 24 || holes <= 0) return null;
            blocked.repairWindow = true;
            parts = new int[Math.min(holes, 12)];
            // The two 12-part requests must cover up to 24 holes even when
            // the first response hasn't arrived yet.
            for (int k = 0, n = 0; k < blocked.parts.length && n < parts.length; k++) {
                int i = blocked.repairCursor + k;
                if (i >= blocked.parts.length) i -= blocked.parts.length;
                if (blocked.parts[i] == null) parts[n++] = i;
            }
            blocked.repairCursor = parts[parts.length - 1] + 1;
        }
        if (overlap) {
            aheadRepair = id;
        } else {
            tries = id == lastRepair ? tries + 1 : 1;
            if (id != lastRepair) aheadRepair = 0;
            lastRepair = id;
        }
        nextRepair = now + 50;
        return new Repair(id, parts);
    }

    boolean keyArriving(long now) {
        for (int i = 0; i < frames.size(); i++) {
            Assembly f = frames.get(i);
            if (f.isKey() && f.count > 0 && now - f.progress < REPAIR_MS && now - f.created < 1000) return true;
        }
        return false;
    }
    long receivedFrames() { return received; }
    long repairedFrames() { return repaired; }
    long lostFrames() { return lost; }

    private void clearWindow() {
        frames.clear();
        buffered = 0;
        lastRepair = aheadRepair = 0;
        waiting = true;
    }

    void close() {
        closed = true;
        clearWindow();
        Arrays.fill(key, (byte) 0);
    }

    private static final class Assembly {
        final long id, capture, created;
        final int flags;
        final int[] sizes;
        byte[][] parts, parity;
        byte[] plain;
        int count, bytes, repairCursor;
        long progress;
        boolean repaired, repairWindow;

        Assembly(long id, long capture, int flags, int total, long now) {
            this.id = id;
            this.capture = capture;
            this.flags = flags;
            created = now;
            parts = new byte[total][];
            parity = new byte[(total + GROUP - 1) / GROUP][];
            sizes = new int[parity.length];
        }

        boolean isKey() { return (flags & 1) != 0; }
        boolean expired(long now) {
            // A large IDR can take longer than 300 ms to traverse a mobile
            // uplink. Keep receiving while it is making bounded progress.
            if (isKey()) return now - progress >= KEY_MS || now - created >= 1000;
            return now - created >= (repairWindow ? REPAIR_MS : REORDER_MS);
        }

        void repair(int group) {
            recover(group);
            int last = parity.length - 1;
            if (last > 0 && parts.length % GROUP == 1 && group >= last - 1) {
                // Either of the two overlapping parity groups may unlock the other.
                recover(group == last ? last - 1 : last);
                recover(group);
            }
        }

        private void recover(int group) {
            byte[] block = parity[group];
            if (block == null) return;
            int end = Math.min((group + 1) * GROUP, parts.length);
            int start = Math.min(group * GROUP, end - 2);
            int missing = -1, length = sizes[group];
            for (int i = start; i < end; i++) {
                if (parts[i] == null) {
                    if (missing != -1) return;
                    missing = i;
                } else {
                    length ^= parts[i].length;
                }
            }
            if (missing == -1 || !validSize(missing, parts.length, length)) return;
            for (int i = start; i < end; i++) {
                byte[] data = parts[i];
                if (data == null) continue;
                for (int j = 0; j < data.length; j++) block[j] ^= data[j];
            }
            parts[missing] = length == CHUNK ? block : Arrays.copyOf(block, length);
            repaired = true;
            count++;
        }

        byte[] join() {
            if (parts.length == 1) return parts[0];
            int last = parts.length - 1;
            byte[] sealed = new byte[last * CHUNK + parts[last].length];
            for (int i = 0; i < parts.length; i++) {
                System.arraycopy(parts[i], 0, sealed, i * CHUNK, parts[i].length);
            }
            return sealed;
        }
    }
}
