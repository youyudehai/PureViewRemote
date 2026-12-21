"""Deterministic 4K traffic, receiver integration and F8 checks, no remote host."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import native_viewer as viewer
from direct_quality import DirectQuality


class DirectQualityTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.q = DirectQuality(30, self.now, 0, 0)
        self.sent = []
        self.drops = self.fec = 0

    def step(self, *, rtt=12, load=0, wheel=False, ack=True, smooth=True, stalled=False):
        self.now += .18
        if rtt is not None:
            self.q.pong(self.now, rtt, self.q.target if ack else 30)
        for _ in range(10):
            self.q.picture(int(load * self.q.confirmed * 1e6 * .18 / 80))
        result = self.q.sample(self.now, wheel=self.now if wheel else 0, smooth=smooth, stalled=stalled,
                               drops=self.drops, repaired=self.fec)
        if result is not None:
            self.sent.append(result)
        return result

    def test_ramp_uses_frame_load_and_holds_detail_without_forcing_a_keyframe(self):
        for _ in range(15):
            self.step(load=.02)
        self.assertFalse(self.sent)
        for _ in range(24):
            self.step(load=.86)
        self.assertEqual(self.sent[:4], [36, 42, 48, 50])
        self.assertEqual(max(self.sent), 50)
        for _ in range(4):
            self.step(load=.01)
        self.assertEqual(self.q.target, 50)
        self.assertEqual(self.step(load=.01), 30)
        self.sent.clear()
        for _ in range(20):
            self.step(load=.01)
        self.assertFalse(self.sent)

    def test_wheel_anticipates_scroll_but_alone_cannot_probe_above_office_rate(self):
        self.q = DirectQuality(15, self.now, 0, 0)
        for _ in range(16):
            self.step(wheel=True)
        self.assertEqual(self.q.target, 30)
        for _ in range(6):
            self.step()
        self.assertEqual(self.q.target, 15)

    def test_loss_or_rtt_spike_brakes_and_prevents_immediate_rebound(self):
        for case in ("rtt", "loss", "nack", "fec", "stall"):
            with self.subTest(case=case):
                self.q = DirectQuality(30, self.now, self.drops, self.fec)
                for _ in range(8):
                    self.step(load=.9)
                before = self.q.target
                if case == "loss":
                    self.drops += 1
                if case == "nack":
                    self.q.repair(7)
                    self.q.repair(8)
                if case == "fec":
                    self.fec += 3
                self.step(rtt=50 if case == "rtt" else 12, stalled=case == "stall", load=.9)
                after = self.q.target
                self.assertLess(after, before)
                for _ in range(20):
                    self.step(load=.9)
                self.assertLessEqual(self.q.target, after)

    def test_no_feedback_or_slow_rendering_never_probes_and_missing_ack_stops_renewal(self):
        for _ in range(20):
            self.step(load=.95, smooth=False)
        for _ in range(10):
            self.step(load=.95, rtt=None)
        self.assertFalse(self.sent)
        for _ in range(22):
            self.step(load=.95, ack=False)
        self.assertEqual(set(self.sent), {36})
        self.assertEqual(self.q.target, 30)
        self.assertLessEqual(len(self.sent), 3)

    def test_floor_and_cautious_recovery(self):
        for _ in range(45):
            self.step(load=.9, stalled=True)
        self.assertEqual(min(self.sent), 10)
        for _ in range(35):
            self.step(load=.8)
        self.assertGreater(self.q.target, 10)
        self.assertLess(self.q.target, 30)
        for _ in range(65):
            self.step(load=.8, smooth=False)
        self.assertEqual(self.q.target, 30)

    def test_independent_delay_or_fec_bursts_keep_base_and_do_not_pump(self):
        for kind in ("delay", "fec", "nack"):
            with self.subTest(kind=kind):
                self.q = DirectQuality(30, self.now, self.drops, self.fec, office=True)
                self.sent.clear()
                for i in range(1, 45):
                    spike = i in (4, 9, 14)
                    if spike and kind == "fec":
                        self.fec += 3
                    if spike and kind == "nack":
                        self.q.repair(i * 2)
                        self.q.repair(i * 2 + 1)
                    self.step(load=.9 if i <= 16 else .01, wheel=i <= 16,
                              rtt=28 if spike and kind == "delay" else 10)
                self.assertEqual(self.sent, [36, 30])

    def test_only_distinct_pongs_confirm_persistent_queue_at_base(self):
        for _ in range(4):
            self.step()
        self.step(rtt=29, load=.9)
        self.step(rtt=None, load=.9)
        self.assertFalse(self.sent)
        self.step(rtt=32, load=.9)
        self.assertLess(self.q.target, 30)
        for _ in range(15):
            self.step(rtt=55, load=.9)
        self.assertEqual(self.q.target, 10)

    def test_office_wheel_needs_delta_traffic_and_extra_headroom(self):
        self.q = DirectQuality(30, self.now, 0, 0, office=True)
        self.assertEqual(self.q.ping_interval(self.now, 0), .35)
        for _ in range(6):
            self.step(wheel=True, load=.01)
        self.assertFalse(self.sent)
        self.assertEqual(self.q.ping_interval(self.now, self.now), .075)
        for _ in range(5):
            self.step(wheel=True, load=.28)
        self.assertEqual(self.q.target, 42)
        for _ in range(5):
            self.step(load=.01)
        self.assertEqual(self.q.target, 42)
        for _ in range(3):
            self.step(load=.01)
        self.assertEqual(self.q.target, 30)

    def test_office_probes_sustained_motion_faster_but_only_on_healthy_link(self):
        for smooth, expected in ((True, 50), (False, 30)):
            self.q = DirectQuality(30, self.now, 0, 0, office=True)
            for _ in range(6):
                self.step()
            for _ in range(7):
                self.step(load=.9, wheel=True, smooth=smooth)
            self.assertEqual(self.q.target, expected)

    def test_scheduling_pause_discards_old_feedback_until_a_new_pong(self):
        self.step(load=.9)
        self.now += 1
        self.step(load=.9)
        self.step(load=.9, rtt=None)
        self.step(load=.9, rtt=None)
        self.assertFalse(self.sent)

    def test_fast_probe_is_temporary_and_can_brake_between_load_samples(self):
        self.assertFalse(self.q.watching(self.now, 0))
        self.assertTrue(self.q.watching(self.now, self.now))
        for _ in range(5):
            self.step(load=.9)
        self.assertGreater(self.q.target, 30)
        self.assertTrue(self.q.watching(self.now, 0))
        self.now += .08
        self.q.pong(self.now, 26, self.q.target)
        self.assertEqual(self.q.sample(self.now, wheel=0, smooth=True, stalled=False, drops=0, repaired=0), 30)
        self.assertFalse(self.q.watching(self.now + 2, 0))


class DirectViewerTests(unittest.TestCase):
    def setUp(self):
        with (patch.object(viewer.socket, "socket"), patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            v = self.v = viewer.NativeRemoteViewer("127.0.0.1", 1, "", link_label="test·P2P直连")
        v._hot_bitrate = v.authenticated = v._ever_decoded = True
        v.video_config.update(bitrate_mbps=30, hdr_mode="sdr")
        v.video_w, v.video_h = 3840, 2160
        v.render_fps = v.server_fps = 60
        v._direct_generation = 4
        v._reassembler.accept_generation(4)
        v._reassembler.waiting_keyframe = False
        self.now = 100.
        self.clock = self.enterContext(patch.object(viewer.time, "perf_counter"))
        self.tick()

    def tick(self):
        self.now += .18
        self.clock.return_value = self.v._last_video_present = self.now + 500.
        self.v._check_direct_quality(self.now)

    def test_native_office_uses_text_feedback_but_manual_choices_stay_fixed(self):
        v = self.v
        self.assertFalse(v._direct.office)
        self.assertFalse(v._settings_status()["office_active"])
        v.video_config.update(viewer.quality.OFFICE)
        self.tick()
        self.assertTrue(v._direct.office)
        self.assertTrue(v._settings_status()["office_active"])
        v._fixed_quality = True
        self.tick()
        self.assertFalse(v._settings_status()["office_active"])
        self.assertIsNone(v._direct)
        v.sock.sendto.assert_not_called()

    def test_local_present_pause_with_fresh_decodes_is_not_a_network_stall(self):
        v = self.v
        for _ in range(10):
            self.now += .18
            self.clock.return_value = self.now + 500.
            v._last_decoded_ts = self.now - .025
            v._direct.pong(self.now, 10, 30)
            for _ in range(10):
                v._direct.picture(65000)
            v._check_direct_quality(self.now)
        v.sock.sendto.assert_not_called()
        self.now += .35
        self.clock.return_value = self.now + 500.
        v._direct.pong(self.now, 10, 30)
        v._check_direct_quality(self.now)
        self.assertLess(v._direct.target, 30)

    def test_temporary_feedback_never_retries_or_changes_profile(self):
        v = self.v
        for _ in range(5):
            v._direct.pong(self.now, 12, 30)
            for _ in range(10):
                v._direct.picture(58000)
            self.tick()
        v.sock.sendto.assert_called_once()
        payload = v.sock.sendto.call_args.args[0]
        self.assertEqual(payload[2], viewer.C_CTRL)
        self.assertEqual(json.loads(payload[7:]), dict(type="direct_quality", base=30, mbps=36, stream_gen=4))
        self.assertFalse(v._pending_ctrl)
        self.assertEqual(v.video_config["bitrate_mbps"], 30)
        self.assertEqual(v._settings_status()["office_rate"], 30)
        v._direct.pong(self.now, 12, 36)
        self.assertEqual(v._settings_status()["office_rate"], 36)
        v._apply_video_choice(dict(type="set_video", bitrate_mbps=20), v.video_config)
        self.tick()
        self.assertIsNone(v._direct)

    def test_requires_confirmed_new_direct_host_and_4k(self):
        v = self.v
        for key, value in [("is_relay", True), ("link_label", "待确认"), ("_direct_generation", None),
                           ("_direct_generation", 3), ("_hot_bitrate", False), ("_playback_visible", False),
                           ("_user_manual_config", True), ("video_w", 1920), ("authenticated", False)]:
            with self.subTest(key=key), patch.object(v, key, value):
                self.tick()
                self.assertIsNone(v._direct)
            self.tick()
            self.assertIsNotNone(v._direct)
        v.video_config["bitrate_mbps"] = 8
        self.tick()
        self.assertIsNone(v._direct)
        v._accept_generation(5, self.now)
        self.assertFalse(v._office_available())
        v.sock.sendto.assert_not_called()

    def test_periodic_keyframe_in_progress_does_not_trigger_a_downshift(self):
        v = self.v
        v._reassembler.waiting_keyframe = True
        with patch.object(v._reassembler, "get_keyframe_progress", return_value=(60, 11, 80)):
            for _ in range(3):
                v._direct.pong(self.now, 10, 30)
                self.tick()
        v.sock.sendto.assert_not_called()
        self.tick()
        self.assertLess(json.loads(v.sock.sendto.call_args.args[0][7:])["mbps"], 30)

    def test_office_is_session_only_and_preserves_hdr(self):
        v = self.v
        v._user_manual_config = True
        v.send_ctrl_reliable = Mock()
        v._settings_command({"op": "office"}, {})
        v.send_ctrl_reliable.assert_called_once_with(dict(type="set_video", persist=False, width=0, height=0,
            codec="hevc", preset="hq", fps=60, bitrate_mbps=30, draw_mouse=False, chroma="420"))
        self.assertFalse(v._user_manual_config)
        v.is_relay = True
        v._settings_command({"op": "office"}, {})
        self.assertEqual(v.send_ctrl_reliable.call_count, 1)

    @unittest.skipUnless(os.name == "nt" or os.getenv("DISPLAY"), "Tk display required")
    def test_office_button_sends_one_local_choice(self):
        import viewer_settings
        v = self.v
        win = viewer.tk.Tk()
        submit = Mock()
        try:
            viewer_settings.build_settings(win, v._settings_initial(), v._settings_status, submit)
            button = win.nametowidget(".!canvas.!frame.office")
            self.assertIn("启用 4K 办公高清", button.cget("text"))
            self.assertIn("基础 30 Mbps", button.cget("text"))
            submit.assert_not_called()
            button.invoke()
            submit.assert_called_once_with({"op": "office"})
        finally:
            try:
                win.destroy()
            except viewer.tk.TclError:
                pass
