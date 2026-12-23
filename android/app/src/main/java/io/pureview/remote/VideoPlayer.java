package io.pureview.remote;

import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.util.Base64;
import android.view.Surface;

import org.json.JSONObject;

import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.ArrayDeque;
import java.util.function.Consumer;

/** A single surface-bound decoder. Codec lifecycle and input/output events run only on the worker. */
public final class VideoPlayer implements AutoCloseable {
    public interface Listener {
        void onVideoSize(int width, int height);
        void onVideoError(String safeMessage);
        void onFirstFrame();
        /** Runs on the decoder worker, never on the WebSocket reader. */
        void onMissingKeyFrame();
    }

    private static final String DECODE_ERROR = "手机解码器未能恢复当前视频。";
    private final Surface surface;
    private final Listener listener;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final HandlerThread thread = new HandlerThread("PureView-Video");
    private final Handler worker;
    private final DecoderSupport capabilities = new DecoderSupport();
    private final Object gate = new Object();
    private volatile Stream current;
    private boolean closed, pumpPosted;

    // Accessed only on the video thread.
    private Stream active;
    private VideoFormat format;
    private MediaCodec decoder;
    private final ArrayDeque<Integer> inputs = new ArrayDeque<>();
    private boolean firstFrame, waitingForOutput;

    private static final class Stream {
        final int width, height;
        final int generation;
        final boolean annexB;
        final String codec, description;
        volatile String decoderLabel = "等待解码";
        final VideoFormat.Frames frames = new VideoFormat.Frames();
        final VideoTimeline timing = new VideoTimeline();
        long lastPacketMs = Long.MIN_VALUE, receivingSince;
        volatile boolean failed;
        // Decoder worker only. A transport switch cannot reset the retry budget.
        boolean compatibility;
        VideoFormat bootstrap;
        int requiredInput;

        Stream(JSONObject meta) {
            width = meta.optInt("width");
            height = meta.optInt("height");
            codec = meta.optString("codec");
            description = meta.optString("description_b64");
            generation = meta.optInt("stream_gen", -1);
            annexB = meta.optBoolean("annex_b", false);
        }

        boolean sameAs(Stream other) {
            return width == other.width && height == other.height && generation == other.generation
                    && annexB == other.annexB && codec.equals(other.codec) && description.equals(other.description);
        }
    }

    public VideoPlayer(Surface surface, Listener listener) {
        this.surface = surface;
        this.listener = listener;
        thread.start();
        worker = new Handler(thread.getLooper());
    }

    // Enumerate once on the existing decoder worker while EasyTier and
    // TLS are opening. Actual codec allocation still needs authenticated metadata.
    void prepareDecoders() { worker.post(capabilities::prepare); }

    private final Runnable restart = this::start;
    private final Runnable watchdog = this::checkPlayback;
    // Some device codecs accept a high chroma profile, then produce neither output nor an error.
    // Arm only after queueing the initial keyframe, never while waiting for the network or a GOP.
    private final Runnable firstFrameTimeout = () -> {
        if (waitingForOutput && active != null && active == current)
            decoderIssue(active, "已收到关键帧，但手机解码器未输出画面。");
    };
    private final Runnable feed = () -> {
        synchronized (gate) { pumpPosted = false; }
        pump();
    };

    void choose(MobileQuality.Mode mode, int w, int h, String codec, int rate, Consumer<MobileQuality> done) {
        worker.post(() -> {
            MobileQuality plan = MobileQuality.select(mode, w, h, codec, rate, capabilities);
            main.post(() -> done.accept(plan));
        });
    }

    String decoderLabel() {
        Stream s = current;
        return s == null ? "等待解码" : s.decoderLabel;
    }

    public void configure(JSONObject stream) { configure(stream, false); }

    void configure(JSONObject stream, boolean retry) {
        Stream next = new Stream(stream);
        synchronized (gate) {
            if (closed) return;
            if (!retry && current != null && !current.failed && current.sameAs(next)) return;
            current = next;
            worker.removeCallbacks(restart);
            worker.post(restart);
        }
    }

    /** Takes ownership of one complete binary packet. Acknowledgements stay on the network path. */
    public void sample(byte[] packet) {
        synchronized (gate) {
            Stream s = current;
            if (s == null || s.failed) return;
            long now = millis();
            if (s.lastPacketMs == Long.MIN_VALUE || now - s.lastPacketMs > 400) s.receivingSince = now;
            s.lastPacketMs = now;
            // A rejected delta may have invalidated the entire reference chain.
            // Wake the same coalesced worker even when there is nothing to decode.
            s.frames.offer(packet, now);
            if (pumpPosted) return;
            pumpPosted = true;
            worker.post(feed);
        }
    }

    private static long millis() { return System.nanoTime() / 1_000_000L; }

    int receiveToDecodeMs() {
        Stream s = current;
        return s == null ? -1 : s.timing.delayMs();
    }

    // An IDR request makes the host withhold deltas. Request only when our
    // reference chain was actually broken or the local decoder had to reset.
    private void recoverIfBroken(Stream s) {
        synchronized (gate) {
            long now = millis();
            // A decoder restart on an idle desktop may have no recent deltas.
            boolean restarting = s.compatibility && !firstFrame;
            if (s != current || (!restarting && (s.lastPacketMs == Long.MIN_VALUE
                    || now - s.lastPacketMs > 400)) || !s.frames.takeRecovery(now)) return;
        }
        // Never call the session while holding the queue lock. An arriving key
        // cancels any pending retry.
        listener.onMissingKeyFrame();
    }

    private void checkPlayback() {
        Stream s = active;
        if (s == null || s != current || decoder == null) return;
        VideoTimeline.Recovery action;
        synchronized (gate) {
            long now = millis();
            action = s.timing.check(now, s.lastPacketMs, s.receivingSince);
            if (action == VideoTimeline.Recovery.RESET) {
                s.frames.discard();
                s.timing.clear();
            }
        }
        if (action == VideoTimeline.Recovery.INCOMPATIBLE) {
            decoderIssue(s, DECODE_ERROR);
            return;
        }
        if (action == VideoTimeline.Recovery.RESET) {
            releaseDecoder();
            // Recheck the reference chain on the next tick. A fresh keyframe
            // might already arrive while the local codec is being recreated.
            start();
            return;
        }
        recoverIfBroken(s);
        if (s == current) worker.postDelayed(watchdog, 200);
    }

    private static boolean validSize(int width, int height) {
        return width > 0 && height > 0 && width <= 8192 && height <= 8192
                && (long) width * height <= 33_554_432;
    }

    private void reportSize(Stream s, int w, int h) {
        main.post(() -> {
            if (s == current && !s.failed) listener.onVideoSize(w, h);
        });
    }

    private void start() {
        Stream s = current;
        if (s == null || s == active || s.failed) return;
        releaseDecoder();
        active = s;
        firstFrame = false;
        if (s.description.length() > 180_000 || !validSize(s.width, s.height) || s.codec.length() > 128) {
            fail(s, "电脑发送的视频参数超出支持范围。");
            return;
        }
        try {
            format = s.bootstrap != null ? s.bootstrap
                    : VideoFormat.parse(s.codec, Base64.decode(s.description, Base64.DEFAULT), s.annexB);
        } catch (RuntimeException malformed) {
            fail(s, "电脑发送的视频格式无法识别。");
            return;
        }
        if (current != s || !surface.isValid()) return;
        try {
            MediaFormat spec = MediaFormat.createVideoFormat(format.mime, s.width, s.height);
            if (format.csd0.length != 0) spec.setByteBuffer("csd-0", ByteBuffer.wrap(format.csd0));
            if (format.csd1 != null) spec.setByteBuffer("csd-1", ByteBuffer.wrap(format.csd1));
            int capacity = Math.max(524_288, Math.min(4_194_304, s.width * s.height / 2));
            spec.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, Math.max(s.requiredInput, capacity));
            if (!s.compatibility) {
                String preferred = capabilities.find(format.mime, s.width, s.height, 60);
                if (preferred == null) preferred = capabilities.find(format.mime, s.width, s.height, 0);
                if (preferred != null) {
                    try { decoder = MediaCodec.createByCodecName(preferred); }
                    catch (IOException | RuntimeException unavailable) { /* Fall back to system selection. */ }
                }
            }
            if (decoder == null) decoder = MediaCodec.createDecoderByType(format.mime);
            s.decoderLabel = DecoderSupport.label(decoder.getCodecInfo());
            if (s.compatibility) s.decoderLabel += " · 普通模式";
            else if (Build.VERSION.SDK_INT >= 30 && decoder.getCodecInfo().getCapabilitiesForType(format.mime)
                    .isFeatureSupported(MediaCodecInfo.CodecCapabilities.FEATURE_LowLatency)) {
                spec.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
                s.decoderLabel += " · 低延迟";
            }
            decoder.setCallback(events, worker);
            decoder.configure(spec, surface, null, 0);
            decoder.start();
            worker.postDelayed(watchdog, 200);
            reportSize(s, s.width, s.height);
            if (s.compatibility) recoverIfBroken(s);
        } catch (IOException | RuntimeException e) {
            decoderIssue(s, "手机无法启动当前格式的解码器。");
        }
    }

    private void pump() {
        Stream s = active;
        if (s == null || decoder == null) return;
        try {
            while (!inputs.isEmpty()) {
                VideoFormat.Frame frame;
                synchronized (gate) {
                    if (current != s) return;
                    frame = s.frames.poll(millis());
                }
                if (frame == null) break;
                byte[] packet = frame.packet;
                int index = inputs.removeFirst();
                ByteBuffer target = decoder.getInputBuffer(index);
                if (target == null) throw new IllegalStateException();
                target.clear();
                if (!s.compatibility && !firstFrame && s.bootstrap == null && packet[1] == 1)
                    s.bootstrap = format.withInBandConfig(packet);
                if (packet.length - VideoFormat.HEADER > target.remaining())
                    s.requiredInput = packet.length - VideoFormat.HEADER;
                long pts = format.writeSample(packet, target);
                int flags = (packet[1] & 1) == 1 ? MediaCodec.BUFFER_FLAG_KEY_FRAME : 0;
                decoder.queueInputBuffer(index, 0, target.position(), pts, flags);
                s.timing.submit(pts, frame.receivedMs, millis());
                if (!firstFrame && !waitingForOutput && flags != 0) {
                    waitingForOutput = true;
                    worker.postDelayed(firstFrameTimeout, s.compatibility ? 5_000 : 2_500);
                }
            }
        } catch (RuntimeException e) {
            decoderIssue(s, DECODE_ERROR);
            return;
        }
        // A full queue can break on offer, a stale queue on poll. Recover on
        // either event without waiting for the next 200 ms watchdog tick.
        recoverIfBroken(s);
    }

    private final MediaCodec.Callback events = new MediaCodec.Callback() {
        @Override public void onInputBufferAvailable(MediaCodec codec, int index) {
            if (codec != decoder || active != current) return;
            inputs.addLast(index);
            pump();
        }

        @Override public void onOutputBufferAvailable(MediaCodec codec, int index, MediaCodec.BufferInfo info) {
            if (codec != decoder || active != current) return;
            Stream s = active;
            boolean render = surface.isValid() && (info.flags & (MediaCodec.BUFFER_FLAG_CODEC_CONFIG
                    | MediaCodec.BUFFER_FLAG_END_OF_STREAM)) == 0;
            try {
                if (render) render = s.timing.render(info.presentationTimeUs, millis());
                codec.releaseOutputBuffer(index, render);
                if (render && !firstFrame) {
                    worker.removeCallbacks(firstFrameTimeout);
                    waitingForOutput = false;
                    firstFrame = true;
                    main.post(() -> {
                        if (s == current && !s.failed) listener.onFirstFrame();
                    });
                }
            } catch (RuntimeException e) {
                decoderIssue(s, DECODE_ERROR);
            }
        }

        @Override public void onOutputFormatChanged(MediaCodec codec, MediaFormat output) {
            if (codec != decoder || active != current) return;
            try {
                int w = output.getInteger(MediaFormat.KEY_WIDTH);
                int h = output.getInteger(MediaFormat.KEY_HEIGHT);
                if (output.containsKey("crop-right") && output.containsKey("crop-left")
                        && output.containsKey("crop-top") && output.containsKey("crop-bottom")) {
                    w = output.getInteger("crop-right") - output.getInteger("crop-left") + 1;
                    h = output.getInteger("crop-bottom") - output.getInteger("crop-top") + 1;
                }
                if (validSize(w, h)) reportSize(active, w, h);
            } catch (RuntimeException ignored) {
                // Stream initialization already supplied the visible dimensions.
            }
        }

        @Override public void onError(MediaCodec codec, MediaCodec.CodecException error) {
            if (codec == decoder) decoderIssue(active, DECODE_ERROR);
        }
    };

    // A newly started Android codec may reject low latency or still be releasing
    // the previous surface. Retry once with system defaults on the same stream.
    private void decoderIssue(Stream s, String message) {
        if (s != current || s != active) return;
        if (s.compatibility || !surface.isValid()) {
            fail(s, message);
            return;
        }
        s.compatibility = true;
        s.decoderLabel = "正在重试解码";
        synchronized (gate) {
            s.frames.forRestart(millis());
            s.timing.clear();
        }
        releaseDecoder();
        synchronized (gate) {
            if (current == s) worker.postDelayed(restart, 100);
        }
    }

    private void fail(Stream s, String message) {
        s.failed = true;
        releaseDecoder();
        main.post(() -> {
            if (s == current) listener.onVideoError(message);
        });
    }

    private void releaseDecoder() {
        worker.removeCallbacks(firstFrameTimeout);
        worker.removeCallbacks(watchdog);
        waitingForOutput = false;
        MediaCodec old = decoder;
        decoder = null;
        active = null;
        format = null;
        inputs.clear();
        if (old != null) {
            try { old.release(); } catch (RuntimeException ignored) { }
        }
    }

    /** The Activity owns the surface. Invalidate callbacks immediately and release off the UI thread. */
    @Override public void close() {
        synchronized (gate) {
            if (closed) return;
            closed = true;
            current = null;
            worker.removeCallbacksAndMessages(null);
            worker.post(() -> {
                releaseDecoder();
                thread.quitSafely();
            });
        }
    }
}
