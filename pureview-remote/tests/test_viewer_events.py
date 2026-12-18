"""Exercise the real SDL event queue offline without opening a network connection."""
import ctypes
import json
import os
import unittest
from unittest.mock import Mock, patch

import native_viewer as viewer
from native_viewer import sdl2


class ViewerEventTests(unittest.TestCase):
    def test_shortcuts_progress_to_quit(self):
        def push(kind, scancode=0, modifiers=0, repeat=0):
            event = sdl2.SDL_Event()
            event.type = kind
            if kind in (sdl2.SDL_KEYDOWN, sdl2.SDL_KEYUP):
                event.key.keysym.scancode = scancode
                event.key.keysym.mod = modifiers
                event.key.repeat = repeat
            self.assertEqual(sdl2.SDL_PushEvent(ctypes.byref(event)), 1)

        def enqueue():
            push(sdl2.SDL_KEYDOWN, sdl2.SDL_SCANCODE_F8)
            push(sdl2.SDL_KEYDOWN, sdl2.SDL_SCANCODE_F8, repeat=1)
            push(sdl2.SDL_KEYUP, sdl2.SDL_SCANCODE_F8)
            push(sdl2.SDL_MOUSEMOTION)  # still waiting for authentication
            push(sdl2.SDL_MOUSEBUTTONUP)
            for key, mod in (
                (sdl2.SDL_SCANCODE_F11, 0),
                (sdl2.SDL_SCANCODE_S, sdl2.KMOD_CTRL | sdl2.KMOD_SHIFT),
                (sdl2.SDL_SCANCODE_M, sdl2.KMOD_CTRL | sdl2.KMOD_SHIFT),
                (sdl2.SDL_SCANCODE_L, sdl2.KMOD_CTRL | sdl2.KMOD_SHIFT),
            ):
                push(sdl2.SDL_KEYDOWN, key, mod)
                push(sdl2.SDL_KEYDOWN, key, mod, repeat=1)
                push(sdl2.SDL_KEYUP, key, mod)
            push(sdl2.SDL_QUIT)

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "_render_status_splash_bgra", return_value=bytes(1280*720*4)),
            patch.object(sdl2, "SDL_SetWindowFullscreen") as fullscreen,
            patch.object(sdl2, "SDL_SetRelativeMouseMode") as relative,
        ):
            v = viewer.NativeRemoteViewer("localhost", 0, "")
            v._init_audio = enqueue  # SDL is initialized, no network or audio needed
            v._rx_loop = lambda: None
            v._open_settings_popup = Mock(side_effect=[None, None, AssertionError("replayed shortcut")])
            v.send_ctrl_reliable = Mock()
            self.assertEqual(v.run(), 0)
            self.assertEqual(v._open_settings_popup.call_count, 2)
            fullscreen.assert_called_once()
            relative.assert_called_once()
            v.send_ctrl_reliable.assert_called_once_with({"type": "set_client_audio", "enabled": False})


class RelayAndSettingsTests(unittest.TestCase):
    def setUp(self):
        with (
            patch.object(viewer.socket, "socket"),
            # Never pass a mock socket descriptor into native Winsock.
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            self.v = viewer.NativeRemoteViewer("localhost", 0, "")
        self.v.send_ctrl_reliable = Mock()

    def _run_auth(self, times, replies):
        # Simulate UDP packets / receive timeouts without sleeping or starting SDL.
        self.v.sock.recvfrom.side_effect = [
            (viewer.MAGIC + bytes([reply]) + b"{}", self.v.target)
            if isinstance(reply, int) else reply
            for reply in replies
        ]
        with patch.object(viewer, "time") as clock:
            clock.monotonic.side_effect = [0.0, *times]
            clock.perf_counter.return_value = 60.0
            self.v._rx_loop()
        return [call.args[0][2] for call in self.v.sock.sendto.call_args_list]

    def test_unreachable_host_stops_auth_after_45_seconds(self):
        sent = self._run_auth([0, 0.5, 45], [TimeoutError(), TimeoutError()])
        self.assertEqual(sent, [viewer.C_AUTH, viewer.C_AUTH])
        self.assertIn("连接超时", self.v.auth_error)

    def test_pending_slows_retries_and_duplicates_do_not_extend_deadline(self):
        sent = self._run_auth(
            [0, 0.5, 2, 39, 40],
            [viewer.S_AUTH_PENDING, TimeoutError(), TimeoutError(), viewer.S_AUTH_PENDING],
        )
        self.assertEqual(sent, [viewer.C_AUTH] * 3)
        self.assertIn("确认超时", self.v.auth_error)

    def test_late_approval_gets_full_prompt_time_and_stops_auth_retries(self):
        sent = self._run_auth(
            [0, 20, 55, 61],
            [TimeoutError(), viewer.S_AUTH_PENDING, viewer.S_AUTH_OK, OSError()],
        )
        self.assertTrue(self.v.authenticated)
        self.assertFalse(self.v.auth_error)
        self.assertEqual(sent, [viewer.C_AUTH] * 3 + [viewer.C_PING])

    def test_denial_stops_auth_immediately(self):
        sent = self._run_auth([0], [viewer.S_AUTH_FAIL])
        self.assertEqual(sent, [viewer.C_AUTH])
        self.assertTrue(self.v.auth_error)

    def test_audio_only_and_partial_changes(self):
        v = self.v
        original = dict(v.video_config, bitrate_mbps=10)
        v._apply_video_choice({"type": "set_video", **original}, original)
        v.send_ctrl_reliable.assert_not_called()
        self.assertFalse(v._user_manual_config)
        v._apply_video_choice({"type": "set_video", **original, "fps": 30}, original)
        v.send_ctrl_reliable.assert_called_once_with({"type": "set_video", "fps": 30})
        self.assertTrue(v._user_manual_config)

    def test_hdr_is_session_only_and_preserves_relay_limits_and_manual_edits(self):
        v = self.v
        v._toggle_hdr()
        v.send_ctrl_reliable.assert_not_called()  # Legacy host.
        v.is_relay = True
        v.video_config.update(hdr_mode="off", bitrate_mbps=5)
        v._high_rtt_streak = 2
        original = dict(v.video_config)
        v._toggle_hdr()
        v._toggle_hdr()  # Ignore double clicks until confirmed.
        v.send_ctrl_reliable.assert_called_once_with({"type": "set_video", "hdr_mode": "sdr", "persist": False})
        self.assertEqual(v.video_config, original)
        self.assertFalse(v._user_manual_config)
        self.assertEqual(v._high_rtt_streak, 2)
        # A failed GPU conversion reset by the host must still allow a CPU retry.
        for confirmed, cpu, expected in (
            ("off", True, "software"), ("software", True, "sdr"),
            ("sdr", False, "off"), ("software", False, "off"),
        ):
            message = json.dumps({"type": "config_updated", "video_config": {"hdr_mode": confirmed}})
            packet = viewer.MAGIC + bytes([viewer.S_CTRL_JSON]) + message.encode()
            self._run_auth([0, 1], [(packet, v.target), OSError()])
            v.send_ctrl_reliable.reset_mock()
            v._toggle_hdr(compatibility=cpu)
            v.send_ctrl_reliable.assert_called_once_with({
                "type": "set_video", "hdr_mode": expected, "persist": False,
            })
        v.send_ctrl_reliable.reset_mock()
        v._apply_video_choice({"type": "set_video", "fps": original["fps"]}, original)
        v.send_ctrl_reliable.assert_not_called()
        v._apply_video_choice({"type": "set_video", "fps": 30}, original)
        v.send_ctrl_reliable.assert_called_once_with({"type": "set_video", "fps": 30})
        preset = {"type": "set_video", "bitrate_mbps": 30}
        v._apply_video_choice(preset, original, preset=True)
        v.send_ctrl_reliable.assert_called_with(preset)

    def test_yuv_conversion_follows_frame_metadata_through_presentation(self):
        from sdl2.surface import SDL_YUV_CONVERSION_BT601 as standard, SDL_YUV_CONVERSION_BT709 as hd

        def slot(matrix, color_range=1, fmt="yuv420p"):
            frame = viewer.av.VideoFrame(64, 48, fmt)
            frame.colorspace = matrix
            frame.color_range = color_range
            kind = "nv12" if fmt == "nv12" else "iyuv"
            return viewer.DecodedFrameSlot(64, 48, kind, frame)

        self.assertEqual(slot(1, fmt="nv12").yuv_mode(standard), hd)
        self.assertEqual(slot(1, color_range=2).yuv_mode(standard), standard)
        # Untagged -> limited BT.709 -> untagged -> BT.709, all at identical size.
        source = iter([slot(2), slot(1), slot(2), slot(1)])
        presented = []
        copy = sdl2.SDL_RenderCopy

        def next_frame(event, _timeout):
            current = next(source, None)
            if current is None:
                ctypes.cast(event, ctypes.POINTER(sdl2.SDL_Event)).contents.type = sdl2.SDL_QUIT
                return 1
            self.v._latest_frame = current
            self.v._frame_dirty = True
            return 0

        def render(*args):
            presented.append(sdl2.SDL_GetYUVConversionMode())
            return copy(*args)

        self.addCleanup(sdl2.SDL_SetYUVConversionMode, sdl2.SDL_GetYUVConversionMode())
        sdl2.SDL_SetYUVConversionMode(standard)
        self.v._init_audio = self.v._rx_loop = lambda: None
        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(sdl2, "SDL_WaitEventTimeout", next_frame),
            patch.object(sdl2, "SDL_RenderCopy", render),
            patch.object(sdl2, "SDL_CreateTexture", wraps=sdl2.SDL_CreateTexture) as create,
        ):
            self.assertEqual(self.v.run(), 0)
        self.assertEqual(presented[:4], [standard, hd, standard, hd])
        self.assertEqual(create.call_count, 4)
        self.assertEqual(sdl2.SDL_GetYUVConversionMode(), standard)

    @unittest.skipUnless(os.name == "nt", "Windows Tk dialog")
    def test_apply_and_reopen_tk_dialog(self):
        tk = viewer.tk
        original_mainloop = tk.Tk.mainloop
        states = []

        def test_mainloop(win):

            def widgets(parent):
                for widget in parent.winfo_children():
                    yield widget
                    yield from widgets(widget)

            def submit():
                controls = list(widgets(win))
                hdr = next(w for w in controls if w.winfo_name() == "hdr")
                states.append(str(hdr["state"]))
                if count == 1:
                    next(w for w in controls if isinstance(w, tk.Scale)).set(12)
                else:
                    hdr.invoke()
                next(w for w in controls if isinstance(w, tk.Button) and w["text"] == "应用设置").invoke()

            win.after(100, submit)
            win.after(3000, win.destroy)
            return original_mainloop(win)

        for count in (1, 2):
            if count == 2:
                self.v.video_config.update(hdr_mode="off")
            with patch.object(tk.Tk, "mainloop", test_mainloop):
                self.v._run_settings_tk()
            self.assertFalse(self.v._settings_open)
            self.assertEqual(self.v.send_ctrl_reliable.call_count, count)
            expected = {"bitrate_mbps": 12} if count == 1 else {"hdr_mode": "sdr", "persist": False}
            self.assertEqual(self.v.send_ctrl_reliable.call_args.args[0], {"type": "set_video", **expected})
        self.assertEqual(states, ["disabled", "normal"])

    def test_direct_link_never_downshifts(self):
        v = self.v
        v._authed_ts = 1
        v._check_relay_quality(10)
        v._ever_decoded = True
        v._high_rtt_streak = 5
        v.rtt_ms = 700
        v._check_relay_quality(20)
        v.send_ctrl_reliable.assert_not_called()

    def test_congestion_step_preserves_format_and_respects_cooldown(self):
        v = self.v
        v.is_relay = True
        v._ever_decoded = True
        v.video_config.update(bitrate_mbps=10, fps=24, width=1280, height=720)
        v._high_rtt_streak = 3
        v.cur_mbps = 4
        v._check_relay_quality(20)
        v._high_rtt_streak = 3
        v._check_relay_quality(21)
        v.send_ctrl_reliable.assert_called_once_with({
            "type": "set_video", "persist": False, "bitrate_mbps": 3,
            "fps": 24, "chroma": "420",
        })

    def test_startup_cap_never_increases_rate_or_fps(self):
        v = self.v
        v.is_relay = True
        v.video_config.update(bitrate_mbps=4, fps=24, chroma="444")
        v._limit_relay_startup(10, 60)
        payload = v.send_ctrl_reliable.call_args.args[0]
        self.assertEqual((payload["bitrate_mbps"], payload["fps"]), (4, 24))
        self.assertFalse(payload["persist"])

    def test_old_packets_do_not_interrupt_new_keyframe_at_wrap(self):
        from udp_proto import CODEC_H264, FrameReassembler, pack_video_chunks

        rx = FrameReassembler()
        frames = [
            pack_video_chunks(bytes([gen]) * 3200, frame_id=fid, is_keyframe=True,
                              codec_id=CODEC_H264, stream_gen=gen, capture_ts_ms=123, enable_fec=False)
            for fid, gen in ((80, 255), (81, 0))
        ]
        old, new = frames
        self.assertIsNone(rx.feed(old[0]))
        self.assertIsNone(rx.feed(new[0]))
        self.assertFalse(rx.accept_generation(255))
        for packet in old:
            self.assertIsNone(rx.feed(packet))
        self.assertTrue(rx.accept_generation(0))
        for packet in new[1:]:
            frame = rx.feed(packet)
        self.assertEqual(frame.data, bytes(3200))
        self.assertEqual(frame.stream_gen, 0)
        self.assertEqual(rx.incomplete_drops, 0)
