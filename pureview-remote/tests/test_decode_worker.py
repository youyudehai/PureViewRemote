"""Decoder handoff, simulated UDP and real PyAV frame conversion. No network or display."""

import json
import struct
import threading
import unittest
from fractions import Fraction
from unittest.mock import Mock, patch

import native_viewer as viewer
import udp_proto as udp
from decode_worker import DecodeQueue, MAX_AGE, MAX_PENDING


def frame(fid, key=False, gen=1):
    return udp.AssembledFrame(fid, key, udp.CODEC_H264, gen, 0, bytes([fid]))


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.lock = threading.Lock()
        self.q = DecodeQueue(self.lock)
        with self.lock:
            self.q.advance_locked(1)

    def drain(self, now=1.0):
        self.q.close(drain=True)
        frames = []
        while (job := self.q.take(lambda: now)) is not None:
            frames.append(job.frame.frame_id)
        return frames

    def test_repaired_chain_fits_and_keeps_wire_order(self):
        for i in range(udp.REPAIR_WINDOW + 1):
            self.q.put(frame(i, key=i == 0), 1.0)
        self.assertEqual(self.drain(), list(range(udp.REPAIR_WINDOW + 1)))
        self.assertEqual(self.q.dropped, 0)

    def test_depth_overflow_does_not_submit_orphan_deltas(self):
        for i in range(MAX_PENDING + 2):
            self.q.put(frame(i, key=i == 0), 1.0)
        self.assertEqual(self.q.dropped, MAX_PENDING + 2)
        self.assertTrue(self.q.needs_keyframe)
        self.q.put(frame(20, key=True), 1.0)
        self.q.put(frame(21), 1.0)
        self.assertFalse(self.q.needs_keyframe)
        self.assertEqual(self.drain(), [20, 21])

    def test_age_limit_checked_even_if_the_sender_goes_quiet(self):
        self.q.put(frame(1, key=True), 1.0)
        self.q.put(frame(2), 1.01)
        self.assertEqual(self.drain(1.0 + MAX_AGE + .001), [])
        self.assertEqual(self.q.dropped, 2)
        self.assertTrue(self.q.needs_keyframe)

    def test_age_limit_on_arrival_and_independent_recovery(self):
        self.q.put(frame(1, key=True), 1.0)
        self.q.put(frame(2), 1.1)
        self.assertTrue(self.q.needs_keyframe)
        self.q.put(frame(3, key=True), 1.1)
        self.q.put(frame(4), 1.11)
        self.q.put(frame(5, key=True), 1.12)
        self.assertEqual(self.drain(1.13), [5])
        self.assertEqual(self.q.dropped, 4)

    def test_failed_inflight_frame_cannot_invalidate_newer_key(self):
        self.q.put(frame(1, key=True), 1.0)
        job = self.q.take(lambda: 1.0)
        self.q.put(frame(2), 1.0)
        self.q.put(frame(3, key=True), 1.0)
        self.q.put(frame(4), 1.0)
        self.q.failed(job)
        self.assertEqual(self.drain(), [3, 4])
        self.assertFalse(self.q.needs_keyframe)

    def test_failure_discards_dependent_frames_until_new_key(self):
        self.q.put(frame(1, key=True), 1.0)
        job = self.q.take(lambda: 1.0)
        self.q.put(frame(2), 1.0)
        self.q.failed(job)
        self.assertTrue(self.q.needs_keyframe)
        self.q.put(frame(3), 1.0)
        self.assertEqual(self.drain(), [])
        self.assertEqual(self.q.dropped, 3)

    def test_generation_wrap_and_shutdown_fence_inflight_jobs(self):
        self.q.put(frame(1, key=True), 1.0)
        old = self.q.take(lambda: 1.0)
        self.q.put(frame(2), 1.0)
        with self.lock:
            for i in range(2, 258):
                self.q.advance_locked(i % 256)
            self.assertFalse(self.q.current_locked(old))
        self.q.put(frame(3, key=True), 1.0)
        self.q.failed(old)
        current = self.q.take(lambda: 1.0)
        self.assertEqual(current.frame.frame_id, 3)
        self.q.put(frame(4), 1.0)
        self.q.close()
        self.assertIsNone(self.q.take(lambda: 1.0))
        with self.lock:
            self.assertFalse(self.q.current_locked(current))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        with (patch.object(viewer.socket, "socket"), patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            self.v = viewer.NativeRemoteViewer("127.0.0.1", 18444, "", client_name="test")
        self.v.authenticated = True
        self.v._push_wake_event = Mock()
        self.clock = self.enterContext(patch.object(viewer, "time"))
        self.clock.monotonic.return_value = 5.0
        self.clock.perf_counter.return_value = 100.0

    def video(self, fid, gen=1, size=1):
        data = udp.pack_video_chunks(bytes([fid]) * size, fid, True, udp.CODEC_H264, gen, 0)
        return data[0], self.v.target

    @unittest.skipUnless("libx264" in viewer.av.codecs_available, "PyAV without x264")
    def test_reordered_h264_keeps_latest_pixels_and_coalesces_wake(self):
        codec = viewer.av.CodecContext.create("libx264", "w")
        codec.width, codec.height, codec.pix_fmt = 128, 72, "yuv420p"
        codec.time_base = Fraction(1, 60)
        codec.options = {"preset": "ultrafast", "tune": "zerolatency", "crf": "0"}
        packets = []
        for i in range(4):
            picture = viewer.av.VideoFrame(128, 72, "yuv420p")
            picture.pts = i
            for j, plane in enumerate(picture.planes):
                plane.update(bytes([128 if j else 64 + 8 * i]) * plane.buffer_size)
            packets.extend(codec.encode(picture))
        packets.extend(codec.encode(None))
        self.assertEqual([p.is_keyframe for p in packets], [True, False, False, False])
        v = self.v
        v.sock.recvfrom.side_effect = [
            (chunk, v.target) for i in (0, 2, 1, 3)
            for chunk in udp.pack_video_chunks(bytes(packets[i]), i + 1, i == 0, udp.CODEC_H264, 1, 0)
        ] + [OSError()]
        v._rx_loop()
        self.assertEqual(len(v._decode_samples), 4)
        self.assertEqual(bytes(v._latest_frame.frame.planes[0])[0], 88)
        v._push_wake_event.assert_called_once()

    def test_slow_decode_does_not_hold_up_pong_or_cursor_and_records_timing(self):
        v = self.v
        started, resume = threading.Event(), threading.Event()
        decoder_threads = []

        def decode(packet):
            decoder_threads.append(threading.get_ident())
            started.set()
            if not resume.wait(2):
                raise RuntimeError("receiver blocked")
            return [viewer.av.VideoFrame(32, 24, "yuv444p")]

        def packets():
            yield self.video(1)
            try:
                self.assertTrue(started.wait(2))
                self.clock.perf_counter.return_value = 100.008
                yield udp.MAGIC + bytes([udp.S_PONG]) + struct.pack(">QHH", 100000000, 600, 0), v.target
                yield udp.MAGIC + bytes([udp.S_CURSOR_SHAPE]) + b"cursor", v.target
                self.assertEqual(v.server_fps, 60)
                self.assertEqual(v._pending_cursor_body, b"cursor")
                self.assertFalse(v._ever_decoded)
            finally:
                resume.set()
            yield OSError()

        v._vdec = Mock()
        v._vdec.decode.side_effect = decode
        v._vdec_codec_id, v._vdec_gen = udp.CODEC_H264, 1
        v.sock.recvfrom.side_effect = packets()
        v._rx_loop()
        self.assertNotEqual(decoder_threads, [threading.get_ident()])
        self.assertIsNone(v._vdec)
        self.assertEqual(v._latest_frame.pix_kind, "bgra")
        self.assertEqual(v._latest_frame.received_at, 100.0)
        self.assertEqual(v._latest_frame.decoded_at, 100.008)
        self.assertAlmostEqual(v._decode_samples[-1][1], 8.0)

    def test_partial_new_generation_fences_old_decode_and_late_config(self):
        v = self.v
        started, resume = threading.Event(), threading.Event()
        worker_threads = []

        def setup(codec, gen):
            worker_threads.append((gen, threading.get_ident()))
            v._vdec = Mock()
            if gen == 255:
                started.set()
                if not resume.wait(2):
                    raise RuntimeError("receiver blocked")
            v._vdec.decode.return_value = [viewer.av.VideoFrame(64 if gen else 32, 24, "yuv420p")]

        def packets():
            yield self.video(1, 255)
            try:
                self.assertTrue(started.wait(2))
                yield self.video(2, 0, size=4000)
                self.assertEqual(v._decode_queue.generation, 0)
                yield self.video(3, 0)
                for gen in (255, 0):
                    meta = json.dumps({"stream_gen": gen}).encode()
                    yield udp.MAGIC + bytes([udp.S_VIDEO_CONFIG]) + meta, v.target
            finally:
                resume.set()
            yield OSError()

        v._ensure_video_decoder = setup
        v.sock.recvfrom.side_effect = packets()
        v._rx_loop()
        self.assertEqual([gen for gen, _ in worker_threads], [255, 0])
        self.assertEqual(len({tid for _, tid in worker_threads}), 1)
        self.assertNotEqual(worker_threads[0][1], threading.get_ident())
        self.assertEqual(v._latest_frame.width, 32)
        self.assertEqual(len(v._decode_samples), 1)
        v._push_wake_event.assert_called_once()

    def test_decode_error_requests_rate_limited_idr_without_settings_change(self):
        v = self.v
        v._ensure_video_decoder = Mock(side_effect=ValueError("decoder failed"))
        v.sock.recvfrom.side_effect = [self.video(1), OSError()]
        with self.assertLogs("pureview.native_viewer", level="WARNING"):
            v._rx_loop()
        self.assertTrue(v._decode_queue.needs_keyframe)
        for now in (5.0, 5.01, 5.49, 5.5):
            v._poll_keyframe(now)
        self.assertTrue(v._reassembler.waiting_keyframe)
        self.assertEqual(v._pending_ctrl, {})
        controls = [json.loads(c.args[0][7:]) for c in v.sock.sendto.call_args_list if c.args[0][2] == udp.C_CTRL]
        self.assertEqual(controls, [{"type": "request_keyframe"}] * 2)

    def test_no_request_during_chunk_repair_or_before_auth(self):
        v = self.v
        wire = v._reassembler
        wire.feed(self.video(1, size=4000)[0])
        v._poll_keyframe(5.0)
        v._send = Mock()
        self.assertFalse(v.sock.sendto.called)
        self.assertTrue(wire.accept_generation(2))
        v.authenticated = False
        v._poll_keyframe(6.0)
        v._send.assert_not_called()
        v.authenticated = True
        v._poll_keyframe(6.01)
        v._send.assert_called_once()

    def test_close_during_decode_suppresses_late_sdl_wake(self):
        v = self.v

        def decode(packet):
            v._stop_evt.set()
            return [viewer.av.VideoFrame(32, 24, "yuv420p")]

        v._vdec = Mock()
        v._vdec.decode.side_effect = decode
        v._vdec_codec_id, v._vdec_gen = udp.CODEC_H264, 1
        v.sock.recvfrom.side_effect = [self.video(1), OSError()]
        v._rx_loop()
        self.assertTrue(v._stop_evt.is_set())
        self.assertFalse(v._ever_decoded)
        self.assertIsNone(v._latest_frame)
        v._push_wake_event.assert_not_called()
