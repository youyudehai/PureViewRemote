"""Exercise the actual pacer loop with a deterministic clock and no network."""

import unittest
from collections import Counter
from unittest.mock import patch

from udp_proto import CODEC_H264, S_VIDEO_FEC, pack_video_chunks
from udp_server import _UdpPacer

ADDR = ("192.0.2.1", 1)
OTHER = ("192.0.2.2", 2)


class Clock:
    def __init__(self):
        self.now = 0.0
        self.reads = 0
        self.waits = []
        self.late = 0.0
        self.on_wait = None

    def perf_counter(self):
        self.reads += 1
        if self.reads > 2000:
            raise AssertionError("busy-waiting on the clock")
        return self.now

    def sleep(self, delay):
        if not 0 < delay < 0.001:
            raise AssertionError(f"unexpected sleep duration {delay}")
        self.waits.append(delay)
        self.now += delay + self.late
        if self.on_wait:
            callback, self.on_wait = self.on_wait, None
            callback()


class PacerTests(unittest.TestCase):
    def setUp(self):
        self.pacer = _UdpPacer()
        self.clock = Clock()
        self.sent = []

    def sendto(self, pkt, addr):
        self.sent.append((self.clock.now, pkt, addr))

    def drain(self):
        # The idle wait terminates this synchronous run after all queued work.
        self.pacer._sock = self
        with patch("udp_server.time", self.clock), patch.object(self.pacer._cond, "wait") as idle:
            idle.side_effect = lambda **kw: setattr(self.pacer, "_stop", True)
            self.pacer._run()
        self.assertLessEqual(max(Counter(t for t, _, _ in self.sent).values()), 4)
        return [pkt for _, pkt, _ in self.sent]

    def test_delta_sleep_uses_absolute_deadlines(self):
        for n, fps, gap in ((21, 60, 0.00022), (45, 60, 0.45 / 60 / 45),
                            (80, 60, 0.00011), (95, 120, 0.85 / 120 / 95)):
            with self.subTest(n=n, fps=fps):
                self.setUp()
                self.clock.late = 0.00005
                chunks = [bytes([i]) for i in range(n)]
                self.pacer.enqueue([ADDR], chunks, False, fps)
                self.assertEqual(self.drain(), chunks)
                self.assertLessEqual(len(self.clock.waits), (n + 1) // 3)
                self.assertAlmostEqual(self.sent[-1][0], (n - 1) * gap + self.clock.late)
                for i, (t, _, _) in enumerate(self.sent):
                    self.assertGreaterEqual(t + 1e-12, i * gap)

    def test_keyframe_cannot_be_overwritten_and_fec_stays_interleaved(self):
        chunks = pack_video_chunks(b"k" * 50000, 10, True, CODEC_H264, 2, 1234)
        self.assertIn(S_VIDEO_FEC, [c[2] for c in chunks])
        self.pacer.enqueue([ADDR], chunks, True, 60)
        self.pacer.enqueue([ADDR], [b"delta"], False, 60)
        self.assertEqual(self.drain(), chunks + [b"delta"])
        for i, (t, _, _) in enumerate(self.sent):
            self.assertAlmostEqual(t, i * 0.00019)

    def test_selective_retransmission_keeps_priority_and_budget(self):
        self.pacer.enqueue([ADDR], [b"reference"], False, 60)
        self.pacer.enqueue([ADDR], [b"latest"], False, 60)
        chunks = [bytes([i]) for i in range(48)]
        self.pacer.enqueue_retransmit(ADDR, chunks)
        self.assertEqual(self.drain(), chunks + [b"reference", b"latest"])
        for i, (t, _, _) in enumerate(self.sent[:-1]):
            self.assertAlmostEqual(t, i * 0.00018)
        self.assertAlmostEqual(self.sent[-1][0] - self.sent[-2][0], 0.00022)

    def test_new_key_discards_retransmits_for_previous_gop(self):
        self.pacer.enqueue([ADDR], [b"old-key"], True, 60)
        for _ in range(4):
            self.pacer.enqueue_retransmit(ADDR, [b"obsolete"] * 48)
        self.pacer.enqueue([ADDR], [b"new-key"], True, 60)
        self.assertEqual(self.drain(), [b"new-key"])
        self.assertEqual(self.sent[0][0], 0)

    def test_large_idr_keeps_consecutive_deltas_arriving_during_transmission(self):
        chunks = pack_video_chunks(b"k" * 300000, 10, True, CODEC_H264, 2, 1234)
        deltas = [b"p1", b"p2", b"p3"]

        def during_key():
            for packet in deltas:
                self.pacer.enqueue([ADDR], [packet], False, 60)

        self.clock.on_wait = during_key
        self.pacer.enqueue([ADDR], chunks, True, 60)
        self.assertEqual(self.drain(), chunks + deltas)
        self.assertLessEqual(self.sent[len(chunks) - 1][0], 1.25 / 60)
        self.assertGreaterEqual(self.sent[len(chunks) - 1][0], (len(chunks) - 1) * 0.00007)

    def test_queue_limits_depth_and_age_and_prefers_new_key(self):
        with patch("udp_server.time", self.clock):
            self.pacer.enqueue([ADDR], [b"old-key"], True, 60)
            self.pacer.enqueue([ADDR], [b"old-p"], False, 60)
            self.pacer.enqueue([ADDR], [b"new-key"], True, 60)
            for i in range(8):
                self.pacer.enqueue([ADDR], [bytes([i])], False, 60)
        self.assertEqual(self.drain(), [b"new-key", b"\x00", b"\x01", b"\x07"])

        self.setUp()
        with patch("udp_server.time", self.clock):
            self.pacer.enqueue([ADDR], [b"key"], True, 60)
            self.pacer.enqueue([ADDR], [b"expired"], False, 60)
            self.clock.now += 0.060
            self.pacer.enqueue([ADDR], [b"latest"], False, 60)
        self.assertEqual(self.drain(), [b"key", b"latest"])

    def test_high_bitrate_frames_fit_period_with_parity_without_unbounded_bursts(self):
        for fps in (30, 60, 120):
            with self.subTest(fps=fps):
                self.setUp()
                chunks = pack_video_chunks(b"d" * (120_000_000 // 8 // fps), 5, False, CODEC_H264, 2, 123)
                self.pacer.enqueue([ADDR], chunks, False, fps)
                self.assertEqual(self.drain(), chunks)
                self.assertLess(self.sent[-1][0], 1 / fps)
                self.assertGreaterEqual(self.sent[-1][0], (len(chunks) - 1) * 0.000055)

    def test_scheduler_stall_does_not_flush_frame_in_one_burst(self):
        self.clock.late = 0.005
        chunks = [bytes([i]) for i in range(64)]
        self.pacer.enqueue([ADDR, OTHER], chunks, True, 60)
        self.drain()
        for addr in (ADDR, OTHER):
            self.assertEqual([p for _, p, target in self.sent if target == addr], chunks)

    def test_small_frames_also_limit_bursts_across_queue_entries(self):
        self.pacer.enqueue_retransmit(ADDR, [b"retry"] * 8)
        self.pacer.enqueue([ADDR], [b"small"] * 8, False, 60)
        self.assertEqual(self.drain(), [b"retry"] * 8 + [b"small"] * 8)

    def test_many_viewers_share_each_chunk_interval(self):
        addrs = [("192.0.2.1", port) for port in range(1000, 1016)]
        chunks = [bytes([i]) for i in range(16)]
        self.pacer.enqueue(addrs, chunks, True, 60)
        self.drain()
        for addr in addrs:
            stream = [(t, p) for t, p, target in self.sent if target == addr]
            self.assertEqual([p for _, p in stream], chunks)
            self.assertAlmostEqual(stream[-1][0] - stream[0][0], 15 * 0.00019)

    def test_reset_cancels_in_flight_and_queued_packets(self):
        def switch_stream():
            self.pacer.clear_pending()
            self.pacer.enqueue([ADDR], [b"new-key"], True, 60)

        for retry in (True, False):
            with self.subTest(retry=retry):
                self.setUp()
                self.clock.on_wait = switch_stream
                self.pacer.enqueue([ADDR], [b"old-key"] * 64, True, 60)
                if retry:
                    self.pacer.enqueue_retransmit(ADDR, [b"retry"] * 10)
                    self.pacer.enqueue_retransmit(ADDR, [b"stale"])
                self.assertEqual(self.drain(), [b"retry" if retry else b"old-key", b"new-key"])
