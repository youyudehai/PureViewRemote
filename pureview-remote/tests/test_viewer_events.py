"""Exercise the real SDL event queue offline without opening a network connection."""
import ctypes
import json
import os
import time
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

    def test_hdr_prompt_is_opt_in_once_per_monitor_and_reports_actual_path(self):
        v = self.v
        runtime = dict(backend="ddagrab", hdr_detected=True, hdr_white_nits=203.0, monitor={"index": 0})
        v._update_hdr_runtime(runtime)
        self.assertIsNone(v._hdr_prompt)  # Legacy host without a mode selector.
        v.video_config["hdr_mode"] = "off"
        v._update_hdr_runtime(dict(runtime, hdr_detected=False))
        self.assertIsNone(v._hdr_prompt)
        v._update_hdr_runtime(runtime)
        v._update_hdr_runtime(runtime)  # Same display, e.g. a relay bitrate update.
        self.assertEqual(v._hdr_prompt, 0)
        self.assertIn("203", v._hdr_detail)
        self.assertIn("未转换", v._hdr_detail)
        v._hdr_prompt = None  # Dismiss.
        v._update_hdr_runtime(dict(runtime, monitor={"index": 1}))
        self.assertEqual(v._hdr_prompt, 1)
        v._update_hdr_runtime(runtime)
        self.assertIsNone(v._hdr_prompt)
        v.send_ctrl_reliable.assert_not_called()
        for backend, label in (("hdr_gpu", "GPU"), ("hdr_software", "CPU")):
            v._update_hdr_runtime(dict(runtime, backend=backend))
            self.assertIn(label, v._hdr_detail)
            self.assertIsNone(v._hdr_prompt)
        v._update_hdr_runtime(dict(runtime, hdr_fallback=True))
        self.assertIn("转换失败", v._hdr_detail)
        self.assertIsNone(v._hdr_prompt)
        v.video_config.update(monitor_index=2, hdr_mode="sdr")
        v._toggle_hdr()  # Manually stop even before receiving this display's first init.
        v.video_config["hdr_mode"] = "off"
        v._update_hdr_runtime(dict(runtime, monitor={"index": 2}))
        self.assertIsNone(v._hdr_prompt)
        v.send_ctrl_reliable.assert_called_once_with({"type": "set_video", "hdr_mode": "off", "persist": False})

    def test_hdr_encoding_path_follows_confirmed_stream_and_rejects_stale_config(self):
        v = self.v

        def packet(generation, native):
            runtime = dict(backend="hdr_gpu", hdr_detected=True, hdr_white_nits=203,
                           native_nvenc=native, hot_bitrate=native)
            msg = dict(stream_gen=generation, video_config={"hdr_mode": "sdr"}, runtime=runtime)
            return viewer.MAGIC + bytes([viewer.S_VIDEO_CONFIG]) + json.dumps(msg).encode(), v.target

        with patch.object(viewer.socket, "gethostbyname", return_value="127.0.0.1"):
            self._run_auth([0, 1], [packet(3, True), OSError()])
            self.assertTrue(v._hot_bitrate)
            self.assertIn("HDR→SDR GPU · 原生 NVENC 动态调码率", v._hdr_status)
            for text in ("203", "GPU 正在将 HDR 转为 SDR", "原生 NVENC 编码", "支持动态调码率"):
                self.assertIn(text, v._hdr_detail)
            self.assertIsNone(v._hdr_prompt)
            self._run_auth([0, 1, 2], [packet(4, False), packet(3, True), OSError()])
        self.assertFalse(v._hot_bitrate)
        self.assertIn("HDR→SDR GPU · FFmpeg", v._hdr_status)
        self.assertIn("FFmpeg 编码", v._hdr_detail)
        self.assertNotIn("NVENC", v._hdr_detail)
        self.assertIsNone(v._hdr_prompt)
        v.send_ctrl_reliable.assert_not_called()

    def test_hdr_legacy_and_unconfirmed_paths_do_not_claim_native_rate_control(self):
        v = self.v
        v._hot_bitrate = True  # An earlier stream's capability must not leak.
        v.video_config["hdr_mode"] = "sdr"
        for flags in ({}, {"hot_bitrate": True}, {"native_nvenc": True},
                      {"native_nvenc": "true", "hot_bitrate": True},
                      {"native_nvenc": True, "hot_bitrate": 1}):
            with self.subTest(flags=flags):
                v._update_hdr_runtime(dict(backend="hdr_gpu", **flags))
                self.assertEqual(v._hdr_status, " [HDR→SDR GPU]")
                self.assertNotIn("NVENC", v._hdr_detail)
        flags = dict(native_nvenc=True, hot_bitrate=True, hdr_detected=True)
        for backend, fallback, expected in (
            ("hdr_software", False, "HDR→SDR CPU"),
            ("ddagrab", True, "转换失败"),
            ("nvenc_d3d11", False, "未转换"),
        ):
            v._update_hdr_runtime(dict(backend=backend, hdr_fallback=fallback, **flags))
            self.assertIn(expected, v._hdr_status)
            self.assertNotIn("NVENC", v._hdr_status + v._hdr_detail)
        v.send_ctrl_reliable.assert_not_called()

    def test_hdr_title_refreshes_immediately_when_gpu_pipeline_changes(self):
        v = self.v
        v.authenticated = True
        v._init_audio = v._rx_loop = lambda: None
        v.video_config["hdr_mode"] = "sdr"
        states = iter([True, False])

        def tick(ptr, _timeout):
            native = next(states, None)
            if native is None:
                ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents.type = sdl2.SDL_QUIT
                return 1
            v._update_hdr_runtime(dict(backend="hdr_gpu", native_nvenc=native, hot_bitrate=native))
            return 0

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "time") as clock,
            patch.object(sdl2, "SDL_WaitEventTimeout", tick),
            patch.object(sdl2, "SDL_SetWindowTitle") as rename,
        ):
            clock.perf_counter.return_value = 10  # No periodic title refresh.
            self.assertEqual(v.run(), 0)
        titles = [call.args[1].decode() for call in rename.call_args_list]
        self.assertIn("HDR→SDR GPU · 原生 NVENC 动态调码率", titles[-2])
        self.assertIn("HDR→SDR GPU · FFmpeg", titles[-1])
        self.assertNotIn("NVENC", titles[-1])

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_open_f8_updates_hdr_path_without_another_click(self):
        v, tk = self.v, viewer.tk
        v.video_config["hdr_mode"] = "sdr"
        v._hot_bitrate = True
        v._update_hdr_runtime(dict(backend="hdr_gpu", native_nvenc=True, hot_bitrate=True))
        mainloop = tk.Tk.mainloop

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def inspect(win):
            try:
                win.update()
                hint = next(w for w in widgets(win) if w.winfo_name() == "hdr_status")
                self.assertIn("原生 NVENC 编码", hint["text"])
                v._hot_bitrate = False
                v._update_hdr_runtime(dict(backend="hdr_gpu", native_nvenc=False, hot_bitrate=False))
                win.after(350, win.quit)
                mainloop(win)
                self.assertIn("FFmpeg 编码", hint["text"])
                self.assertNotIn("NVENC", hint["text"])
            finally:
                win.destroy()

        with patch("appearance.read_theme", return_value="dark"), patch.object(tk.Tk, "mainloop", inspect):
            v._run_settings_tk()
        v.send_ctrl_reliable.assert_not_called()

    def test_hdr_overlay_clicks_are_local_and_never_block_the_next_event(self):
        v = self.v
        v.authenticated = True
        v.video_config["hdr_mode"] = "off"
        v._init_audio = v._rx_loop = lambda: None
        v._send_mouse_btn = Mock()
        v._send_mouse_abs = Mock()
        frame = viewer.av.VideoFrame(64, 48, "bgra")
        v._latest_frame = viewer.DecodedFrameSlot(64, 48, "bgra", frame)
        # First present the video, then exercise separate local and remote clicks.
        for monitor, action in enumerate(("dismiss", "enable")):
            v._frame_dirty = True
            v._update_hdr_runtime({"hdr_detected": True, "monitor": {"index": monitor}})
            box = viewer._hdr_rect(1440, 860)
            left, _, right, _ = viewer._HDR_ACTIONS[action]
            x = box.x + (left + right) // 2
            clicks = iter([None, (True, x), (False, x), (True, 12), (False, 12)])

            def next_event(ptr, _timeout):
                ev = ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents
                item = next(clicks, "quit")
                if item is None:
                    return 0
                if item == "quit":
                    ev.type = sdl2.SDL_QUIT
                else:
                    down, pos = item
                    ev.type = sdl2.SDL_MOUSEBUTTONDOWN if down else sdl2.SDL_MOUSEBUTTONUP
                    ev.button.button = sdl2.SDL_BUTTON_LEFT
                    ev.button.x, ev.button.y = pos, box.y + 32
                return 1

            with (
                patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
                patch.object(viewer, "enable_dpi_awareness"),
                patch.object(sdl2, "SDL_WaitEventTimeout", next_event),
                patch.object(sdl2, "SDL_PollEvent", return_value=0),
            ):
                self.assertEqual(v.run(), 0)
            self.assertIsNone(v._hdr_prompt)
            self.assertEqual(v._send_mouse_btn.call_count, 2)
            v._send_mouse_btn.reset_mock()
            if action == "dismiss":
                v.send_ctrl_reliable.assert_not_called()
            else:
                v.send_ctrl_reliable.assert_called_once_with({"type": "set_video", "hdr_mode": "sdr", "persist": False})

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

    def test_new_manual_rate_replaces_only_the_pending_rate_retry(self):
        v = self.v
        del v.send_ctrl_reliable  # use the production retry queue with a mocked socket
        hdr = v.send_ctrl_reliable({"type": "set_video", "hdr_mode": "sdr", "persist": False})
        v._apply_video_choice({"type": "set_video", "bitrate_mbps": 25, "fps": 60},
                              v.video_config, preset=True)
        preset = v._req_seq
        for rate in (13, 8, 14, 6, 18):
            v._apply_video_choice({"type": "set_video", "bitrate_mbps": rate}, {"bitrate_mbps": 25})
            self.assertEqual(set(v._pending_ctrl), {hdr, preset, v._req_seq})
            self.assertEqual(v._requested_rate, rate)

    @unittest.skipUnless(os.name == "nt" or os.getenv("DISPLAY"), "Tk display required")
    def test_isolated_f8_crash_does_not_end_session_and_can_reopen(self):
        v = self.v
        self.addCleanup(v._close_settings)
        v.authenticated = True
        v._relay_options = ("A", "B")
        v._relay_available = True
        with patch.object(viewer.tk, "Tk", side_effect=AssertionError("Tk in the SDL process")):
            v._open_settings_popup()
            session = v._settings
            v._open_settings_popup()
            self.assertIs(v._settings, session)
            self.assertTrue(session.ready.wait(12))
            self.assertNotEqual(session.proc.pid, os.getpid())
            # Exercise multiple Tk timer updates and diagnostics while idle.
            time.sleep(1.05)
            v._pump_settings()
            self.assertTrue(v._settings_open)
            self.assertIsNone(session.proc.poll())
            session.proc.terminate()
            session.worker.join(timeout=5)
            v._pump_settings()
            self.assertFalse(v._settings_open)
            self.assertIn("F8", v._settings_notice)
            self.assertTrue(v.authenticated)
            self.assertFalse(v._stop_evt.is_set())
            v._open_settings_popup()
            second = v._settings
            self.assertIsNot(second, session)
            self.assertTrue(second.ready.wait(12))
            v._close_settings()
            second.worker.join(timeout=3)
            self.assertFalse(second.worker.is_alive())
            self.assertIsNotNone(second.proc.poll())
            v.send_ctrl_reliable.assert_not_called()
            v.sock.sendto.assert_not_called()

    def test_panel_messages_are_limited_to_display_state_and_known_actions(self):
        import settings_bridge
        v = self.v
        v.pin = "private test data"
        v.monitors = [{"name": "screen", "width": 3840, "height": 2160, "other": v.pin}]
        v.video_config.update(private=v.pin, hdr_mode="sdr")
        initial = v._settings_initial()
        self.assertNotIn(v.pin, json.dumps([initial, v._settings_status()]))
        session = settings_bridge.SettingsSession(initial, v._settings_status)
        session._commands.put_nowait({"op": "apply", "video": {"type": "set_video", "bitrate_mbps": 18},
                                       "mode": "remote", "audio": False, "preset": False})
        session._commands.put_nowait({"op": "relay", "options": ["expired"], "index": 1})
        session._commands.put_nowait({"op": "other", "type": "set_video"})
        v._choose_relay = Mock()
        session.pump(v._settings_command)
        v._choose_relay.assert_not_called()
        self.assertEqual([c.args[0] for c in v.send_ctrl_reliable.call_args_list],
                         [{"type": "set_video", "bitrate_mbps": 18}, {"type": "set_client_audio", "enabled": False}])
        bad = {"type": "set_video", "persist": True}
        with self.assertRaises(ValueError):
            v._settings_command(dict(op="apply", video=bad, mode="remote", audio=False, preset=False),
                                initial["video"])
        self.assertEqual(v.send_ctrl_reliable.call_count, 2)

    @unittest.skipUnless(os.name == "nt" or os.getenv("DISPLAY"), "Tk display required")
    def test_f8_form_reopens_with_pending_rate_and_cleans_timers(self):
        v, tk = self.v, viewer.tk
        v.video_config.update(bitrate_mbps=10)
        expected = 10

        def inspect(win):
            nonlocal expected
            controls = [win]
            for w in controls:
                controls.extend(w.winfo_children())
            slider = next(w for w in controls if isinstance(w, tk.Scale))
            self.assertEqual(slider.get(), expected)
            before = v.send_ctrl_reliable.call_count
            for value in range(5, 25):
                slider.set(value)
            win.update()
            self.assertEqual(v.send_ctrl_reliable.call_count, before)
            if i % 3 == 2:
                win.destroy()
            else:
                expected = 12 if expected == 10 else 10
                slider.set(expected)
                button = next(w for w in controls if isinstance(w, tk.Button) and w["text"] == "应用设置")
                button.invoke()
                self.assertEqual(v.send_ctrl_reliable.call_args.args[0],
                                 {"type": "set_video", "bitrate_mbps": expected})
            self.assertFalse(win.tk.call("after", "info"))

        with patch("appearance.read_theme", return_value="dark"), patch.object(tk.Tk, "mainloop", inspect):
            for i in range(12):
                with self.subTest(reopen=i):
                    v._run_settings_tk()
                    self.assertFalse(v._settings_open)

    @unittest.skipUnless(os.name == "nt" or os.getenv("DISPLAY"), "Tk display required")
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

            # Tk's global mainloop can outlive this panel if an earlier GUI
            # test failed during setup and left another root on this thread.
            win.bind("<Destroy>", lambda e: win.quit() if e.widget is win else None, add="+")
            win.after(100, submit)
            watchdog = win.after(3000, win.destroy)
            result = original_mainloop(win)
            win.after_cancel(watchdog)
            self.assertFalse(win.tk.call("after", "info"))
            return result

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
