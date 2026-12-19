"""Deterministic windows of synthetic presentations. No sockets, timers or SDL."""
import struct
import unittest

from playback_health import LOCAL, LOSS, POOR, STALL, UNKNOWN_RTT, PlaybackHealth


class PlaybackHealthTests(unittest.TestCase):
    def setUp(self):
        self.health = PlaybackHealth()

    def present(self, start, count, fps=60):
        for i in range(count):
            self.health.presented(start + (i + 1) / fps)

    def sample(self, now, **overrides):
        args = dict(fps=60, server_fps=60, last_decoded=now, decode_ms=2.0, drops=0,
                    rtts=[(now - 0.6, 5.5), (now - 0.3, 300), (now, 7)], visible=True)
        args.update(overrides)
        packet = self.health.sample(now, **args)
        if packet is None:
            return None
        self.assertEqual(len(packet), 8)
        kind, flags, rtt, gap, smooth, repairs = struct.unpack(">cBHHBB", packet)
        self.assertEqual(kind, b"Q")
        return flags, rtt, gap, smooth, repairs

    def test_first_frame_and_real_window_required_after_reset(self):
        self.assertIsNone(self.sample(5))
        self.health.presented(10)
        self.present(10, 10)
        self.assertIsNone(self.sample(10.2))
        self.present(10 + 10/60, 50)
        self.assertEqual(self.sample(11), (0, 7, 17, 100, 0))
        self.health.repaired(8)
        self.health.reset()
        self.assertIsNone(self.sample(12))
        self.health.presented(13)
        self.present(13, 60)
        self.assertEqual(self.sample(14, drops=10), (0, 7, 17, 100, 0))

    def test_fast_pongs_do_not_hide_periods_without_any_presentation(self):
        self.health.presented(1)
        self.present(1, 30)
        self.assertEqual(self.sample(2, last_decoded=1.5), (STALL | POOR, 7, 500, 50, 0))
        self.assertEqual(self.sample(3, last_decoded=1.5), (STALL | POOR, 7, 1500, 0, 0))
        self.present(3, 60)
        self.assertEqual(self.sample(4), (0, 7, 17, 100, 0))

    def test_two_short_freezes_within_window_even_if_fps_recovers(self):
        self.health.presented(0)
        for i in range(1, 61):
            if not (5 <= i <= 10 or 32 <= i <= 37):
                self.health.presented(i / 60)
        self.assertEqual(self.sample(1), (STALL, 7, 117, 80, 0))
        self.present(1, 12)
        self.present(1.3, 42)
        self.assertEqual(self.sample(2), (0, 7, 117, 90, 0))

    def test_same_gap_between_samples_and_racing_new_presentation(self):
        self.health.presented(1)
        self.present(1, 50)
        self.health.presented(2.1)
        self.assertEqual(self.sample(2), (0, 7, 167, 83, 0))
        self.present(2.1, 54)
        self.assertEqual(self.sample(3), (STALL, 7, 267, 92, 0))

    def test_two_exact_100ms_gaps_count_even_after_long_uptime(self):
        for i in range(61):
            if not (4 <= i <= 8 or 39 <= i <= 43):
                self.health.presented(1_000_000 + i / 60)
        self.assertEqual(self.sample(1_000_001), (STALL, 7, 100, 83, 0))

    def test_local_renderer_backlog_and_slow_decode(self):
        self.health.presented(0)
        self.present(0, 30)
        self.assertEqual(self.sample(1), (LOCAL | STALL | POOR, 7, 500, 50, 0))
        self.present(1, 20, 20)
        self.assertEqual(self.sample(2, decode_ms=35), (LOCAL | POOR, 7, 50, 33, 0))
        self.present(2, 20, 20)
        self.assertEqual(self.sample(3), (POOR, 7, 50, 33, 0))

    def test_idle_source_and_unknown_rate_do_not_blame_the_route(self):
        self.health.presented(1)
        self.present(1, 8, 8)
        self.assertEqual(self.sample(2, server_fps=8), (0, 7, 125, 100, 0))
        self.assertIsNone(self.sample(3, server_fps=2, last_decoded=2))
        self.assertIsNone(self.sample(4, server_fps=0, last_decoded=2))
        self.assertEqual(self.sample(5, server_fps=0, drops=2, last_decoded=2),
                         (LOSS | STALL | POOR, 7, 3000, 0, 0))

    def test_even_cadence_on_slower_display_does_not_imply_stuttering(self):
        self.health.presented(1)
        self.present(1, 60)
        self.assertEqual(self.sample(2, fps=120, server_fps=120), (0, 7, 17, 50, 0))

    def test_known_stream_losing_both_media_and_heartbeat_is_not_idle(self):
        self.health.presented(0)
        self.present(0, 60)
        self.assertEqual(self.sample(1), (0, 7, 17, 100, 0))
        self.assertIsNone(self.sample(2, server_fps=0, last_decoded=1, rtts=[]))
        self.assertEqual(self.sample(3, server_fps=0, last_decoded=1, rtts=[]),
                         (STALL | POOR, UNKNOWN_RTT, 2000, 0, 0))
        self.assertIsNone(self.sample(4, server_fps=0, last_decoded=1))
        self.assertIsNone(self.sample(5, server_fps=0, last_decoded=1, rtts=[]))

    def test_duplicate_repair_requests_and_drop_counter_reset(self):
        self.health.presented(1)
        self.present(1, 60)
        for fid in (11, 11, 11, 12, 12):
            self.health.repaired(fid)
        self.assertEqual(self.sample(2, drops=55), (LOSS, 7, 17, 100, 2))
        self.health.repaired(12)
        self.present(2, 60)
        self.assertEqual(self.sample(3, drops=56), (LOSS, 7, 17, 100, 0))
        self.present(3, 60)
        self.assertEqual(self.sample(4, drops=0), (0, 7, 17, 100, 0))
        for fid in range(500):
            self.health.repaired(fid)
        self.present(4, 60)
        self.assertEqual(self.sample(5), (LOSS, 7, 17, 100, 255))

    def test_hidden_suspended_and_invalid_samples_clear_the_baseline(self):
        for opts in (dict(visible=False), dict(fps=0), dict(fps=None), dict(server_fps=float("nan")),
                     dict(decode_ms=-1), dict(drops=-5)):
            with self.subTest(opts=opts):
                self.health.presented(10)
                self.present(10, 60)
                self.assertIsNone(self.sample(11, **opts))
                self.assertIsNone(self.sample(12))
        self.health.presented(13)
        self.assertIsNone(self.sample(18))
        self.assertIsNone(self.sample(19))

    def test_no_fresh_heartbeat_and_long_freeze_use_bounded_fields(self):
        self.health.presented(0)
        for now in range(1, 80):
            result = self.sample(now, last_decoded=0, rtts=[(now - 3, 6), (now, -1), (now, float("nan"))])
        self.assertEqual(result, (STALL | POOR, UNKNOWN_RTT, 65535, 0, 0))
