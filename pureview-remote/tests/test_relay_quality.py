"""Synthetic relay statistics only. No real media, network, or display."""
import unittest
from unittest.mock import Mock, patch

import native_viewer as viewer


class RelayQualityTests(unittest.TestCase):
    def setUp(self):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            self.v = viewer.NativeRemoteViewer("localhost", 0, "", client_name="test")
        self.v.authenticated = True
        self.v.video_config.update(bitrate_mbps=15, fps=60, codec="av1", hdr_mode="sdr", gop_seconds=2)
        self.v.send_ctrl_reliable = Mock(return_value=1)
        self.now = 100.0
        self.v._last_stat_ts = self.now + 1000

    @property
    def requests(self):
        return [call.args[0] for call in self.v.send_ctrl_reliable.call_args_list]

    def confirm(self):
        command = self.requests[-1].copy()
        self.assertEqual(command.pop("type"), "set_video")
        self.assertIs(command.pop("persist"), False)
        self.assertTrue(command.keys() <= {"bitrate_mbps", "fps", "chroma", "preset", "gop_seconds"})
        self.v.video_config.update(command)

    def route(self, route):
        self.v._read_route = lambda: route
        self.v._poll_route(self.now)

    def start(self):
        self.route("relay")
        self.confirm()
        self.v._ever_decoded = True
        self.v._waiting_key = self.v._reassembler.waiting_keyframe = False

    def run_stats(self, windows, *, mbps=None, rtts=(38, 41), fps=None, stall=False, frozen=False):
        v = self.v
        with patch.object(viewer.time, "perf_counter") as perf:
            for _ in range(windows):
                self.now += 0.8
                # perf_counter and monotonic need not share an epoch.
                stamp = self.now + 1000
                perf.return_value = stamp
                if not frozen:
                    v._last_stat_ts = stamp
                    v.cur_mbps = mbps if mbps is not None else v.video_config["bitrate_mbps"]
                    v.render_fps = fps if fps is not None else v.video_config["fps"]
                if not stall:
                    v._last_decoded_ts = self.now
                for i, ms in enumerate(rtts):
                    v._rtt_samples.append((stamp - 0.4 + i * 0.4, ms))
                    v.rtt_ms = ms
                # The receiver checks many times during one title-bar update.
                for _ in range(4):
                    v._check_relay_quality(self.now)

    def test_healthy_traffic_steps_up_after_sustained_delivery_and_stops_at_original(self):
        self.start()
        self.assertEqual(self.v.video_config["bitrate_mbps"], 10)
        self.run_stats(10)
        self.assertEqual(len(self.requests), 1)
        for _ in range(5):
            previous = self.v.video_config["bitrate_mbps"]
            if previous == 15:
                break
            count = len(self.requests)
            self.run_stats(42)
            self.assertEqual(len(self.requests), count + 1)
            self.confirm()
            current = self.v.video_config["bitrate_mbps"]
            self.assertTrue(previous < current <= min(15, previous + 3))
        self.assertEqual(self.v.video_config["bitrate_mbps"], 15)
        self.assertEqual(self.v.video_config["fps"], 60)
        self.assertEqual(self.v.video_config["codec"], "av1")
        self.assertEqual(self.v.video_config["hdr_mode"], "sdr")
        count = len(self.requests)
        self.run_stats(80)
        self.route("direct")
        self.assertEqual(len(self.requests), count)

    def test_quiet_frame_window_does_not_collapse_rate_but_persistent_delay_does(self):
        self.start()
        self.run_stats(8, mbps=2.5)
        self.v.rtt_ms = 490
        self.v._high_rtt_streak = 3
        self.v._check_relay_quality(self.now)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 8)
        self.confirm()
        self.run_stats(7, mbps=2.5)
        self.v.rtt_ms = 490
        self.v._high_rtt_streak = 3
        self.v._check_relay_quality(self.now)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 2)

    def test_severe_delay_still_triggers_full_immediate_cut(self):
        self.start()
        self.run_stats(8, mbps=2.5)
        self.v.rtt_ms = 1150
        self.v._high_rtt_streak = 3
        self.v._check_relay_quality(self.now)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 2)

    def test_recovery_uses_actual_source_fps_and_average_active_load(self):
        self.v.server_fps = 30
        self.start()
        self.run_stats(24, fps=30, mbps=6.5)
        self.assertEqual(len(self.requests), 1)
        for _ in range(5):
            self.run_stats(4, fps=30, mbps=9.4)
            self.run_stats(1, fps=30, mbps=7.2)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 12)
        self.assertNotIn("fps", self.requests[-1])

    def test_named_relay_handoff_allows_a_fresh_probe_after_a_stable_window(self):
        self.start()
        reader = self.v._read_route = Mock(spec=viewer.RouteReader)
        self.v._relay_ceiling = 10
        for label in ("A", "", "A"):
            reader.snapshot.return_value = ("relay", label)
            self.v._poll_route(self.now)
            self.run_stats(25)
            self.assertEqual(len(self.requests), 1)
        reader.snapshot.return_value = ("relay", "B")
        self.v._poll_route(self.now)
        self.run_stats(10)
        self.assertEqual(len(self.requests), 1)
        self.run_stats(10)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 12)

    def test_bad_or_stale_measurements_never_raise_even_after_single_good_burst(self):
        self.start()
        for reason, kwargs in (
            ("idle desktop", {"mbps": 1}),
            ("frozen statistics", {"frozen": True}),
            ("no frames", {"stall": True}),
            ("slow decode", {"fps": 3}),
            ("no pongs", {"rtts": ()}),
            ("few pongs", {"rtts": (38,)}),
            ("jitter", {"rtts": (25, 85)}),
            ("slow link", {"rtts": (180, 181)}),
        ):
            with self.subTest(reason=reason):
                self.run_stats(2)
                self.run_stats(40, **kwargs)
                self.assertEqual(len(self.requests), 1)
        for _ in range(5):
            self.v._reassembler.incomplete_drops += 1
            self.run_stats(10)
        self.assertEqual(len(self.requests), 1)
        self.v._reassembler.waiting_keyframe = True
        self.run_stats(35)
        self.assertEqual(len(self.requests), 1)

    def test_fast_pongs_with_frequent_video_repairs_keep_quality_steady(self):
        self.start()
        for fid in range(40):
            self.v._record_repair(fid, self.now)
            self.v._record_repair(fid, self.now + 0.02)
            self.run_stats(1, rtts=(5, 7))
        self.assertEqual(len(self.requests), 1)
        self.run_stats(20, rtts=(5, 7))
        self.assertEqual(len(self.requests), 2)

    def test_first_raise_after_clean_window_then_30s_apart_without_delaying_backoff(self):
        self.start()
        started = self.now
        for _ in range(20):
            self.run_stats(1)
            if len(self.requests) > 1:
                break
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(12 <= self.now - started <= 16)
        self.confirm()
        self.run_stats(37)  # 29.6 seconds
        self.assertEqual(len(self.requests), 2)
        self.run_stats(2)
        self.assertEqual(len(self.requests), 3)
        self.confirm()
        self.v._rtt_samples.append((self.now + 1000, 610))
        self.v.rtt_ms = 610
        self.v._high_rtt_streak = 3
        self.v._check_relay_quality(self.now)
        self.assertEqual(len(self.requests), 4)
        self.assertLess(self.requests[-1]["bitrate_mbps"], self.v.video_config["bitrate_mbps"])
        self.confirm()
        self.run_stats(50, rtts=(), stall=True)
        self.assertEqual(len(self.requests), 4)

    def test_failed_trial_limits_further_probes_but_direct_restores_full_quality(self):
        self.v.video_config.update(bitrate_mbps=40, fps=120, chroma="444", codec="h264")
        self.start()
        self.run_stats(25)
        self.assertGreater(self.requests[-1]["bitrate_mbps"], 10)
        self.confirm()
        self.now += 6
        self.v._high_rtt_streak = 3
        self.v.rtt_ms = 600
        self.v.cur_mbps = 8
        self.v._check_relay_quality(self.now)
        self.assertLess(self.requests[-1]["bitrate_mbps"], 10)
        self.confirm()
        self.run_stats(25)
        self.assertEqual(len(self.requests), 3)
        for _ in range(6):
            self.run_stats(48)
            self.confirm()
            self.assertLessEqual(self.v.video_config["bitrate_mbps"], 10)
        self.route("direct")
        self.confirm()
        self.assertEqual(self.v.video_config["bitrate_mbps"], 40)
        self.assertEqual(self.v.video_config["fps"], 120)
        self.assertEqual(self.v.video_config["chroma"], "444")
        self.assertEqual(self.v.video_config["codec"], "h264")
        count = len(self.requests)
        self.run_stats(60)
        self.assertEqual(len(self.requests), count)

    def test_no_repeat_after_lost_config_and_direct_waits_for_inflight_raise(self):
        self.start()
        self.run_stats(120)
        self.assertEqual(len(self.requests), 2)
        self.route("direct")
        self.assertEqual(len(self.requests), 2)
        self.confirm()
        self.now += 0.3
        self.route("direct")
        self.confirm()
        self.assertEqual(self.v.video_config["bitrate_mbps"], 15)
        self.assertEqual(len(self.requests), 3)

    def test_early_rollback_on_sustained_queue_growth_or_burst_loss(self):
        for failure in ("delay", "drops"):
            with self.subTest(failure=failure):
                self.start()
                self.run_stats(26)
                self.confirm()
                self.assertEqual(self.v.video_config["bitrate_mbps"], 12)
                if failure == "delay":
                    self.run_stats(2, rtts=(184, 189))
                else:
                    self.v._reassembler.incomplete_drops += 3
                    self.run_stats(1)
                self.assertEqual(self.requests[-1]["bitrate_mbps"], 10)
                self.confirm()
                count = len(self.requests)
                self.run_stats(120)
                self.assertEqual(len(self.requests), count)
                self.route("direct")
                self.confirm()

    def test_failed_joint_probe_restores_frame_budget_and_format(self):
        self.v.video_config.update(bitrate_mbps=12, fps=60, chroma="444")
        self.v._hot_bitrate = True
        self.start()
        self.v._send_relay_cap(fps=30)
        self.confirm()
        self.run_stats(18)
        self.confirm()
        self.assertEqual((self.v.video_config["bitrate_mbps"], self.v.video_config["fps"]), (12, 60))
        self.v._reassembler.incomplete_drops += 3
        self.run_stats(1)
        self.confirm()
        self.assertEqual((self.v.video_config["bitrate_mbps"], self.v.video_config["fps"]), (10, 30))
        self.assertEqual((self.v.video_config["chroma"], self.v.video_config["gop_seconds"]), ("420", 1))
        count = len(self.requests)
        self.run_stats(80)
        self.assertEqual(len(self.requests), count)
        self.route("direct")
        self.confirm()
        self.assertEqual((self.v.video_config["fps"], self.v.video_config["chroma"]), (60, "444"))

    def test_first_frame_rescue_recovers_original_fps_and_chroma(self):
        self.v.video_config.update(bitrate_mbps=9, codec="hevc", chroma="444", fps=90)
        self.route("relay")
        self.confirm()
        self.now += 4.3
        self.v._check_relay_quality(self.now)
        self.confirm()
        self.assertEqual((self.v.video_config["bitrate_mbps"], self.v.video_config["fps"]), (5, 30))
        self.v._ever_decoded = True
        self.v._waiting_key = self.v._reassembler.waiting_keyframe = False
        for expected in (6, 7, 8, 9):
            self.run_stats(42)
            self.confirm()
            self.assertEqual(self.v.video_config["bitrate_mbps"], expected)
            if expected < 9:
                self.assertEqual(self.v.video_config["fps"], 30)
        self.assertEqual(self.v.video_config["fps"], 90)
        self.assertEqual(self.v.video_config["chroma"], "444")
        self.assertEqual(self.v.video_config["codec"], "hevc")

    def test_no_override_of_manual_or_external_video_edits(self):
        self.start()
        self.v.video_config.update(bitrate_mbps=7)
        self.run_stats(55)
        self.assertEqual(len(self.requests), 1)
        manual = {"type": "set_video", "bitrate_mbps": 9}
        self.v._apply_video_choice(manual, self.v.video_config)
        self.run_stats(55)
        self.route("direct")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[-1], manual)

    def test_hot_encoder_probes_without_restarting_for_gop_and_restores_after_direct(self):
        self.v._hot_bitrate = True
        self.v.video_config.update(bitrate_mbps=36)
        self.start()
        self.assertEqual(self.requests, [{"type": "set_video", "persist": False, "bitrate_mbps": 10}])
        self.assertEqual(self.v.video_config["gop_seconds"], 2)
        self.run_stats(5)
        self.assertEqual(len(self.requests), 1)
        self.run_stats(3)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 12)
        self.confirm()
        self.run_stats(4)
        self.assertEqual(len(self.requests), 2)
        self.run_stats(4)
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 14)
        self.confirm()
        self.route("direct")
        self.assertEqual(self.requests[-1], {"type": "set_video", "persist": False, "bitrate_mbps": 36})

    def test_hot_encoder_requires_stability_and_does_not_accelerate_format_switches(self):
        self.v._hot_bitrate = True
        self.v.video_config.update(bitrate_mbps=12, chroma="444")
        self.start()
        self.run_stats(12)
        self.assertEqual(len(self.requests), 1)  # chroma + GOP change requires a long window
        self.run_stats(8)
        self.assertEqual(self.requests[-1]["chroma"], "444")
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 12)

    def test_hot_encoder_cannot_probe_from_idle_stale_or_unconfirmed_windows(self):
        self.v._hot_bitrate = True
        self.start()
        self.run_stats(20, mbps=1)
        self.run_stats(20, rtts=(8, 85))
        self.run_stats(20, rtts=())
        self.run_stats(20, frozen=True)
        self.v._hdr_pending_until = self.now + 10
        self.run_stats(12)
        for _ in range(12):
            self.v._decode_queue.dropped += 1
            self.run_stats(1)
        self.assertEqual(len(self.requests), 1)
        self.run_stats(35)
        self.assertEqual(len(self.requests), 2)

    def test_low_delay_but_persistent_video_loss_reduces_only_rate_after_two_windows(self):
        self.v._hot_bitrate = True
        self.v.server_fps = 60
        self.start()
        self.run_stats(3)
        for i in range(2):
            self.assertEqual(len(self.requests), 1)
            self.v._reassembler.incomplete_drops += 1
            self.run_stats(1, fps=15, rtts=(5, 7))
        self.assertEqual(self.requests[-1], {"type": "set_video", "persist": False, "bitrate_mbps": 8})
        self.confirm()
        self.run_stats(20)
        self.assertEqual(len(self.requests), 2)  # no immediate bounce
        self.route("direct")
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 15)

    def test_fallback_uses_longer_window_and_repair_retries_are_one_event(self):
        self.v.server_fps = 60
        self.start()
        self.run_stats(7)
        for _ in range(6):
            self.v._record_repair(1, self.now)
            self.run_stats(1, fps=18, rtts=(4, 7))
        for fid in range(2, 5):
            self.assertEqual(len(self.requests), 1)
            self.v._record_repair(fid, self.now)
            self.run_stats(1, fps=18, rtts=(4, 7))
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 8)
        for _ in range(15):  # unconfirmed request
            self.v._reassembler.incomplete_drops += 1
            self.run_stats(1, fps=0, rtts=(4, 7))
        self.assertEqual(len(self.requests), 2)

    def test_video_pressure_needs_network_evidence_without_local_bottlenecks(self):
        self.v._hot_bitrate = True
        self.v.server_fps = 60
        self.start()
        self.run_stats(10, fps=10, rtts=(5, 7))
        for field, value in (
            ("_playback_visible", False), ("_relay_pending", True), ("_hdr_pending_until", 500),
            ("server_fps", 10), ("_user_manual_config", True),
        ):
            with self.subTest(field=field), patch.object(self.v, field, value):
                for _ in range(6):
                    self.v._reassembler.incomplete_drops += 1
                    self.run_stats(1, fps=10, rtts=(5, 7))
                self.assertEqual(len(self.requests), 1)
        for reason in ("missing PONG", "local queue", "slow decode", "slow display", "one burst", "frozen"):
            with self.subTest(reason=reason):
                self.run_stats(2)
                for i in range(6):
                    if i == 0 or reason != "one burst":
                        self.v._reassembler.incomplete_drops += 1
                    if reason == "local queue":
                        self.v._decode_queue.dropped += 1
                    if reason == "slow decode":
                        self.v._decode_samples.append((self.now + 1000.2, 28))
                    if reason == "slow display":
                        for j in range(48):
                            self.v._decode_samples.append((self.now + 1000.01 + j / 60, 2))
                    self.run_stats(1, fps=10, rtts=() if reason == "missing PONG" else (5, 7),
                                   frozen=reason == "frozen")
                self.assertEqual(len(self.requests), 1)

    def test_failed_hot_trial_rolls_back_and_does_not_hunt_for_the_same_bad_rate(self):
        self.v._hot_bitrate = True
        self.v.server_fps = 60
        self.start()
        self.run_stats(7)
        self.confirm()
        self.assertEqual(self.v.video_config["bitrate_mbps"], 12)
        for _ in range(2):
            self.v._reassembler.incomplete_drops += 1
            self.run_stats(1, fps=24, rtts=(6, 8))
        self.assertEqual(self.requests[-1]["bitrate_mbps"], 10)
        self.confirm()
        self.run_stats(60)
        self.assertEqual(len(self.requests), 3)

    def test_repeated_video_loss_respects_minimum_and_external_edits(self):
        self.v._hot_bitrate = True
        self.v.server_fps = 60
        self.v.video_config.update(bitrate_mbps=3)
        self.route("relay")
        self.v._ever_decoded = True
        self.v._waiting_key = self.v._reassembler.waiting_keyframe = False
        for current in (3, 2, 7):  # initial, minimum, then the host changes it
            self.v.video_config.update(bitrate_mbps=current)
            for _ in range(8):
                self.v._reassembler.incomplete_drops += 1
                self.run_stats(1, fps=15, rtts=(4, 6))
            self.assertEqual(self.requests, [{"type": "set_video", "persist": False, "bitrate_mbps": 2}])
