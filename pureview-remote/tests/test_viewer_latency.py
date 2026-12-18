"""Offline timing, packet processing and input regression tests for the native viewer."""
import ctypes
import itertools
import os
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import native_viewer as viewer
from native_viewer import sdl2


class ViewerLatencyTests(unittest.TestCase):
    def setUp(self):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            self.v = viewer.NativeRemoteViewer("localhost", 0, "", client_name="test", is_relay=True)
        self.v.authenticated = True

    def receive(self, packets):
        v = self.v
        v.sock.recvfrom.side_effect = [(pkt, v.target) for pkt in packets] + [OSError()]
        with patch.object(viewer.socket, "gethostbyname", return_value="127.0.0.1"), patch.object(viewer, "time") as clock:
            clock.monotonic.side_effect = itertools.count(100, 0.0001).__next__
            clock.perf_counter.return_value = 100
            v._rx_loop()

    def test_latest_rtt_remains_visible_during_spike(self):
        self.receive([
            viewer.MAGIC + bytes([viewer.S_PONG]) + struct.pack(">QHH", 100_000_000 - ms * 1000, 600, 10)
            for ms in (75, 75, 75, 75, 186)
        ])
        self.assertEqual(self.v.rtt_ms, 186)
        self.assertEqual(self.v._rtt_baseline_ms, 75)
        text = self.v._latency_text(100)
        self.assertIn("当前 RTT 186.0 ms", text)
        self.assertIn("中位 75.0 ms", text)
        self.assertNotIn("可信中继", text)

    def test_window_expires_and_route_change_drops_old_rtt(self):
        v = self.v
        v._rtt_samples.extend([(90, 900)] * 10)
        v._rtt_samples.extend((100 + i / 2, 70 + i / 2) for i in range(21))
        v._decode_samples.extend([(95, 800), (104, 3), (108, 2), (109, 4)])
        text = v._latency_text(110)
        for item in ("中位 75.0 ms", "基础 P10 71.0 ms", "P90−P10 8.0 ms", "本机解码中位 3.0 ms", "可信中继"):
            self.assertIn(item, text)
        self.assertNotIn("可信中继", v._latency_text(113))
        self.assertIn("等待回复", v._latency_text(121))
        self.assertIn("本机解码中位 —", v._latency_text(121))
        v._read_route = lambda: "direct"
        v._poll_route(110)
        self.assertIn("等待回复", v._latency_text(110))
        v._rtt_samples.extend((100 + i / 2, 75) for i in range(21))
        self.assertNotIn("可信中继", v._latency_text(110))

    def test_burst_keeps_every_video_packet_without_repeating_timer_work(self):
        v = self.v
        v._reassembler.feed = Mock(return_value=None)
        v._reassembler.get_missing_keyframe_chunks = Mock(return_value=None)
        packets = [viewer.MAGIC + bytes([kind]) + b"x" * 1180
                   for kind in (viewer.S_VIDEO_CHUNK, viewer.S_VIDEO_FEC)] * 40
        self.receive(packets)
        self.assertEqual([c.args[0] for c in v._reassembler.feed.call_args_list], packets)
        v._reassembler.get_missing_keyframe_chunks.assert_called_once()

    def test_decoder_preserves_pixels_reuses_conversion_and_coalesces_wakes(self):
        v = self.v
        v._push_wake_event = Mock()
        v._vdec_codec_id, v._vdec_gen = viewer.CODEC_H264, 1
        v._vdec = Mock()
        packet = SimpleNamespace(codec_id=viewer.CODEC_H264, stream_gen=1, is_keyframe=True, data=b"frame")
        with patch.object(viewer, "time") as clock:
            clock.perf_counter.side_effect = [10, 10.002, 11, 11.004]
            for n in (1, 2):
                frame = viewer.av.VideoFrame(128, 72, "yuv444p")
                for i, plane in enumerate(frame.planes):
                    plane.update(bytes([n * 80 + i]) * plane.buffer_size)
                v._vdec.decode.return_value = [frame]
                v._decode_assembled_frame(packet)
                if n == 1:
                    converter = v._bgra_converter
                self.assertIs(v._bgra_converter, converter)
                expected = frame.reformat(format="bgra")
                self.assertEqual(bytes(v._latest_frame.frame.planes[0]), bytes(expected.planes[0]))
        self.assertEqual(v._vdec.decode.call_count, 2)
        v._push_wake_event.assert_called_once()
        self.assertIn("本机解码中位 3.0 ms", v._latency_text(12))

    def test_final_motion_flushes_and_never_replays_after_click_or_focus_loss(self):
        v = self.v
        v._init_audio = v._rx_loop = lambda: None
        v._last_move_ts = 10
        v._frame_dirty = True
        v._latest_frame = viewer.DecodedFrameSlot(64, 48, "bgra", viewer.av.VideoFrame(64, 48, "bgra"))
        sent = []
        v._send_mouse_abs = lambda x, y: sent.append(round(x * 1440))
        v._send_mouse_btn = lambda *args: sent.append("click")
        v._send_mouse_wheel = lambda *args: sent.append("wheel")
        events = iter([
            (1, 40), (2, 80), (6, None),  # stop moving before 5 ms, still send 80
            (7, 90), (8, "click"), (14, None),
            (15, 120), (16, 130), (17, "wheel"),
            (18, 140), (19, "blur"), (25, None),
        ])

        def event(ptr, _timeout):
            ev = ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents
            ms, action = next(events, (30, "quit"))
            clock.perf_counter.return_value = 10 + ms / 1000
            if action is None:
                return 0
            if action == "quit":
                ev.type = sdl2.SDL_QUIT
            elif action == "blur":
                ev.type = sdl2.SDL_WINDOWEVENT
                ev.window.event = sdl2.SDL_WINDOWEVENT_FOCUS_LOST
            elif action == "click":
                ev.type = sdl2.SDL_MOUSEBUTTONDOWN
                ev.button.button = sdl2.SDL_BUTTON_LEFT
                ev.button.x, ev.button.y = 100, 300
            elif action == "wheel":
                ev.type = sdl2.SDL_MOUSEWHEEL
            else:
                ev.type = sdl2.SDL_MOUSEMOTION
                ev.motion.x, ev.motion.y = action, 300
            return 1

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "time") as clock,
            patch.object(sdl2, "SDL_WaitEventTimeout", event),
            patch.object(sdl2, "SDL_PollEvent", return_value=0),
        ):
            self.assertEqual(v.run(), 0)
        self.assertEqual(sent, [80, 100, "click", 120, 130, "wheel"])
