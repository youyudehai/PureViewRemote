"""Exercise the native viewer's local playback reports without a network."""
import ctypes
import os
import unittest
from unittest.mock import Mock, call, patch

import native_viewer as viewer
from native_viewer import sdl2
from playback_health import LOCAL, LOSS, POOR, REPORT, STALL, UNKNOWN_RTT


class PlaybackIntegrationTests(unittest.TestCase):
    def setUp(self):
        with (patch.object(viewer.socket, "socket"), patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            self.v = viewer.NativeRemoteViewer("127.0.0.1", 18444, "", client_name="test", is_relay=True)
        self.v.authenticated = self.v._relay_available = True
        self.v._session_pipe = Mock()
        self.v._session_pipe.poll.return_value = False
        self.v.server_fps = 60
        self.v._rtt_samples.extend([(1099.3, 6), (1099.8, 8)])
        self.v._decode_samples.extend([(1099.1, 1.5), (1099.2, 2.5)])
        self.v._playback.presented(1099.0)
        self.v._playback.presented(1099.2)

    def test_rx_reports_real_freeze_even_with_manual_picture_and_low_rtt(self):
        v = self.v
        profile = v.video_config.copy()
        v._user_manual_config = True
        v._relay_clean_since = 1080
        v._record_repair(6, 99.1)
        v._record_repair(6, 99.2)
        v._record_repair(7, 99.3)
        v.sock.recvfrom.side_effect = [TimeoutError(), TimeoutError(), OSError()]
        with patch.object(viewer, "time") as clock:
            clock.monotonic.side_effect = [100, 100, 100.1, 100.9]
            clock.perf_counter.return_value = 1100
            v._rx_loop()
        v._session_pipe.send_bytes.assert_called_once()
        report = v._session_pipe.send_bytes.call_args.args[0]
        kind, flags, rtt, stall_ms, smooth, repairs = REPORT.unpack(report)
        self.assertEqual((kind, flags, rtt, stall_ms, repairs), (b"Q", LOSS | STALL | POOR, 7, 800, 2))
        self.assertLess(smooth, 65)
        self.assertEqual(v._relay_clean_since, 0)
        self.assertEqual(v.video_config, profile)
        self.assertEqual({c.args[0][2] for c in v.sock.sendto.call_args_list}, {viewer.C_PING})

    def test_disallowed_modes_never_emit_even_when_display_stalls(self):
        v = self.v
        for i, (field, value) in enumerate((
            ("authenticated", False), ("is_relay", False), ("_relay_available", False),
            ("_relay_selected", 1), ("_relay_pending", True), ("_playback_visible", False),
            ("_hdr_pending_until", 200.0),
        )):
            with self.subTest(field=field), patch.object(v, field, value), patch.object(v._playback, "sample") as sample:
                v._report_playback(100 + i)
                sample.assert_not_called()
        v._session_pipe.send_bytes.assert_not_called()

    def test_local_render_stall_is_distinguished_from_network_loss(self):
        v = self.v
        v._decode_samples.append((1099.99, 1.0))
        with patch.object(viewer.time, "perf_counter", return_value=1100):
            v._report_playback(100)
        flags = REPORT.unpack(v._session_pipe.send_bytes.call_args.args[0])[1]
        self.assertEqual(flags & (LOCAL | STALL | LOSS), LOCAL | STALL)

    def test_transitions_exclude_previous_samples_and_wait_for_new_frame(self):
        v = self.v
        v._read_route = lambda: "relay"
        with patch.object(viewer.time, "perf_counter", return_value=1100):
            v._poll_route(100)
            v._report_playback(100)
            v._playback.presented(1100)
            v._record_repair(2, 100.3)
        with patch.object(viewer.time, "perf_counter", return_value=1101):
            v._report_playback(101)
            v._playback.presented(1101)
            v.send_ctrl_reliable({"type": "set_video", "hdr_mode": "sdr", "persist": False})
        with patch.object(viewer.time, "perf_counter", return_value=1102):
            v._record_repair(3, 102)
            v._report_playback(102)
        v._session_pipe.send_bytes.assert_called_once()
        flags, rtt = REPORT.unpack(v._session_pipe.send_bytes.call_args.args[0])[1:3]
        self.assertEqual(rtt, UNKNOWN_RTT)
        self.assertTrue(flags & LOSS)

    def test_closed_pipe_cannot_interrupt_video_or_retry_reports(self):
        v = self.v
        v._session_pipe.send_bytes.side_effect = BrokenPipeError
        with patch.object(viewer.time, "perf_counter", side_effect=[1100, 1101]):
            v._report_playback(100)
            v._report_playback(101)
        self.assertTrue(v.authenticated)
        self.assertFalse(v._relay_available)
        v._session_pipe.send_bytes.assert_called_once()

    def test_pending_switch_defers_raises_but_emergency_guard_remains(self):
        v = self.v
        v._relay_pending = True
        v._ever_decoded = True
        v._relay_clean_since = 99
        v._relay_overrides = {"bitrate_mbps": (40, 15)}
        v.send_ctrl_reliable = Mock(return_value=1)
        v._check_relay_quality(110)
        self.assertEqual(v._relay_clean_since, 0)
        v.send_ctrl_reliable.assert_not_called()
        v._high_rtt_streak = 3
        v._check_relay_quality(111)
        self.assertLess(v.send_ctrl_reliable.call_args.args[0]["bitrate_mbps"], 15)

    def test_sdl_counts_new_visible_frames_only_and_resets_on_restore(self):
        v = self.v
        v._init_audio = v._rx_loop = lambda: None
        v._playback = Mock()
        events = iter([(10, None), (11, sdl2.SDL_WINDOWEVENT_MINIMIZED),
                       (12, sdl2.SDL_WINDOWEVENT_RESTORED), (13, None)])

        def event(ptr, _timeout):
            data = ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents
            item = next(events, None)
            if item is None:
                data.type = sdl2.SDL_QUIT
                return 1
            stamp, window_event = item
            clock.perf_counter.return_value = stamp
            if stamp != 13:  # Last tick redraws the same texture.
                v._latest_frame = viewer.DecodedFrameSlot(64, 48, "bgra", viewer.av.VideoFrame(64, 48, "bgra"))
                v._frame_dirty = True
            if window_event:
                data.type = sdl2.SDL_WINDOWEVENT
                data.window.event = window_event
                return 1
            return 0

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "time") as clock,
            patch.object(sdl2, "SDL_WaitEventTimeout", event),
            patch.object(sdl2, "SDL_PollEvent", return_value=0),
        ):
            self.assertEqual(v.run(), 0)
        self.assertEqual(v._playback.presented.call_args_list, [call(10), call(12)])
        self.assertEqual(v._playback.reset.call_count, 2)
        v._session_pipe.send_bytes.assert_not_called()
