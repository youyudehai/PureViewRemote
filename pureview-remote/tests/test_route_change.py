"""Offline native viewer route transitions. All UDP traffic is simulated."""
import itertools
import json
import unittest
from unittest.mock import Mock, patch

import native_viewer as viewer


class RouteChangeTests(unittest.TestCase):
    def setUp(self):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            self.v = viewer.NativeRemoteViewer(
                "localhost", 0, "", client_name="test", link_label="1234 5678·路径待确认",
            )
        self.v.authenticated = True
        self.v.video_config.update(bitrate_mbps=40, fps=120, hdr_mode="off", gop_seconds=2)

    def route(self, mode, now):
        self.v._read_route = lambda: mode
        self.v._poll_route(now)

    def controls(self):
        return [json.loads(packet[7:]) for (packet, _addr), _ in self.v.sock.sendto.call_args_list
                if packet[2] == viewer.C_CTRL]

    def confirm(self):
        command = self.controls()[-1]
        self.assertEqual(command.pop("type"), "set_video")
        self.assertIs(command.pop("persist"), False)
        self.v.video_config.update(command)

    def test_same_socket_and_auth_if_direct_before_cap_confirmed(self):
        v = self.v
        v.authenticated = False
        v._read_route = Mock(side_effect=["relay", "direct", "direct"])
        target = ("127.0.0.1", v.udp_port)
        reply = dict(type="config_updated", video_config=dict(
            bitrate_mbps=10, fps=60, codec="hevc", gop_seconds=1,
        ))
        v.sock.recvfrom.side_effect = [
            (viewer.MAGIC + bytes([viewer.S_AUTH_OK]) + b"{}", target),
            (viewer.MAGIC + bytes([viewer.S_CTRL_JSON]) + json.dumps(reply).encode(), target),
            OSError(),
        ]
        with (
            patch.object(viewer.socket, "gethostbyname", return_value=target[0]),
            patch.object(viewer, "time") as clock,
        ):
            clock.monotonic.side_effect = itertools.count(10, 0.3).__next__
            clock.perf_counter.return_value = 10
            v._rx_loop()
        self.assertTrue(v.authenticated)
        self.assertFalse(v.auth_error)
        self.assertFalse(v.is_relay)
        self.assertEqual(v.link_label, "1234 5678·P2P直连")
        self.assertEqual([c["bitrate_mbps"] for c in self.controls()], [10, 40])
        packets = [c.args[0][2] for c in v.sock.sendto.call_args_list]
        self.assertEqual(packets.count(viewer.C_AUTH), 1)
        self.assertEqual({c.args[1] for c in v.sock.sendto.call_args_list}, {target})
        self.assertEqual(list(v._pending_ctrl), [2])

    def test_multiple_downshifts_restore_once_and_preserve_other_changes(self):
        v = self.v
        self.route("direct", 1)
        self.route("relay", 3)
        self.assertTrue(v.is_relay)
        self.assertEqual(v.link_label, "1234 5678·中继")
        self.confirm()
        self.route("", 5)
        self.route("relay", 6)
        self.assertEqual(len(self.controls()), 1)
        v._check_relay_quality(7.3)
        self.confirm()
        self.assertEqual(v.video_config["fps"], 30)
        v._ever_decoded = True
        v._high_rtt_streak = 3
        v._check_relay_quality(13)
        self.confirm()
        self.assertEqual(v.video_config["bitrate_mbps"], 2)
        v._toggle_hdr()
        self.confirm()
        # Another client also changed the codec. Neither edit belongs to the cap.
        v.video_config.update(codec="av1")
        self.route("direct", 14)
        self.assertEqual(self.controls()[-1], dict(
            type="set_video", persist=False, bitrate_mbps=40, fps=120, gop_seconds=2,
        ))
        self.assertEqual(list(v._pending_ctrl), [4, 5])  # Keep HDR + restore, drop old caps.
        self.assertFalse(v._congestion_notice)
        self.confirm()
        self.route("direct", 15)
        self.route("", 16)
        self.assertEqual(len(self.controls()), 5)
        self.assertEqual(v.video_config["hdr_mode"], "sdr")
        self.route("relay", 18)
        self.assertEqual(self.controls()[-1]["bitrate_mbps"], 10)
        self.assertEqual(list(v._pending_ctrl), [4, 6])

    def test_manual_settings_supersede_auto_retries_and_future_route_changes(self):
        v = self.v
        self.route("relay", 1)
        self.confirm()
        manual = {"type": "set_video", "bitrate_mbps": 9, "fps": 45}
        v._apply_video_choice(manual, v.video_config)
        self.route("direct", 3)
        self.route("relay", 6)
        v._ever_decoded = True
        v._high_rtt_streak = 4
        v._check_relay_quality(14)
        self.route("direct", 16)
        self.assertEqual(len(self.controls()), 2)
        self.assertEqual(self.controls()[-1], manual)
        self.assertEqual(list(v._pending_ctrl), [2])

    def test_direct_during_second_downshift_waits_for_one_complete_restore(self):
        self.route("relay", 1)
        self.confirm()
        self.v._check_relay_quality(5.3)
        self.route("direct", 6)
        self.assertEqual(len(self.controls()), 2)
        self.assertEqual(self.v._pending_ctrl, {})
        self.confirm()
        self.route("direct", 6.5)
        self.assertEqual(self.controls()[-1], dict(
            type="set_video", persist=False, bitrate_mbps=40, fps=120, gop_seconds=2,
        ))
        self.assertTrue(all("codec" not in command for command in self.controls()))
        self.assertEqual(self.v.video_config["codec"], "h264")
        self.assertEqual(len(self.controls()), 3)

    def test_lost_second_downshift_still_restores_first_cap(self):
        self.route("relay", 1)
        self.confirm()
        self.v._check_relay_quality(5.3)
        self.route("direct", 6)
        self.route("direct", 11)
        self.confirm()
        self.assertEqual(self.v.video_config["bitrate_mbps"], 40)
        self.assertEqual(self.v.video_config["fps"], 120)

    def test_never_restore_unconfirmed_cap_or_change_later_remote_edit(self):
        self.route("relay", 1)
        self.route("direct", 2)
        self.route("direct", 7)
        self.v.video_config.update(bitrate_mbps=10)
        self.route("direct", 9)
        self.assertEqual(len(self.controls()), 1)

    def test_no_restore_for_uncapped_settings_or_unknown_route(self):
        self.v.video_config.update(bitrate_mbps=4, fps=24)
        self.route("relay", 1)
        self.route("", 3)
        self.assertTrue(self.v.is_relay)
        self.route("direct", 5)
        self.assertEqual(self.controls(), [])

    def test_lan_does_not_open_route_channel(self):
        args = ["--host", "localhost", "--port", "1", "--pin", ""]
        with (
            patch.object(viewer.logging, "FileHandler"),
            patch.object(viewer.logging, "basicConfig"),
            patch.object(viewer, "NativeRemoteViewer") as new_viewer,
            patch("route_channel.open_reader") as open_reader,
        ):
            new_viewer.return_value.run.return_value = 0
            self.assertEqual(viewer.main(args), 0)
            open_reader.assert_not_called()
            self.assertEqual(viewer.main([*args, "--route-channel", "test-channel"]), 0)
            open_reader.assert_called_once_with("test-channel")
            self.assertIs(new_viewer.return_value._read_route, open_reader.return_value)
