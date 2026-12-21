"""Resolution selection from the first host metadata and the real F8 controls."""

import json
import os
import unittest
from unittest.mock import Mock, patch

import client_tunnel
import native_viewer as viewer
from stream_size import NATIVE, stream_size


MONITORS = [
    {"name": "主屏", "width": 3840, "height": 2160},
    {"name": "副屏", "width": 2160, "height": 3840},
]


class StreamSizeTests(unittest.TestCase):
    def test_cli_passes_controller_or_default_remote(self):
        with (patch.object(viewer.logging, "basicConfig"), patch.object(viewer.logging, "FileHandler"),
              patch.object(viewer, "NativeRemoteViewer") as make):
            for flags, expected in (([], "remote"), (["--resolution-mode", "controller"], "controller")):
                viewer.main(["--host", "localhost", "--port", "18444", "--pin", "", *flags])
                self.assertEqual(make.call_args.kwargs["resolution_mode"], expected)

    def test_tunnel_passes_size_in_frozen_and_source_launchers(self):
        with patch.object(client_tunnel, "_launch_viewer") as launch:
            for frozen, mode, expected in ((True, "controller", "controller"), (False, "invalid", "remote")):
                tunnel = client_tunnel.EasyTierClientTunnel("12345678", "fixture", resolution_mode=mode)
                tunnel.local_udp_port = 18444
                with patch.object(client_tunnel, "is_frozen", return_value=frozen):
                    self.assertTrue(tunnel.open_window())
                self.addCleanup(tunnel._session_pipe.close)
                cmd = launch.call_args.args[0]
                self.assertEqual(cmd[cmd.index("--resolution-mode") + 1], expected)
                self.assertNotIn("--resolution-override", cmd)
                self.assertEqual("--viewer" in cmd, frozen)

    def test_tunnel_distinguishes_explicit_original_size_from_implicit_default(self):
        with patch.object(client_tunnel, "_launch_viewer") as launch:
            for mode in ("controller", "remote", "invalid"):
                tunnel = client_tunnel.EasyTierClientTunnel("12345678", "fixture", resolution_mode=mode,
                                                            resolution_override=True)
                tunnel.local_udp_port = 18444
                self.assertTrue(tunnel.open_window())
                self.addCleanup(tunnel._session_pipe.close)
                args = launch.call_args.args[0]
                self.assertEqual("--resolution-override" in args, mode != "invalid")

    def test_native_for_remote_and_no_upscaling(self):
        self.assertEqual(stream_size("remote", MONITORS, 0, (1280, 720)), NATIVE)
        self.assertEqual(stream_size("controller", MONITORS, 0, (3840, 2160)), NATIVE)
        self.assertEqual(stream_size("controller", MONITORS, 0, (5120, 2880)), NATIVE)

    def test_fit_selected_source_inside_display_with_even_dimensions(self):
        for screen, controller, expected in (
            (0, (1920, 1200), (1920, 1080)),
            (0, (3440, 1440), (2560, 1440)),
            (0, (1367, 769), (1366, 768)),
            (1, (1920, 1080), (608, 1080)),
            (1, (1080, 2400), (1080, 1920)),
        ):
            with self.subTest(screen=screen, controller=controller):
                self.assertEqual(stream_size("controller", MONITORS, screen, controller), expected)
        source = [{"width": 12000, "height": 9000}]
        self.assertEqual(stream_size("controller", source, 0, (9000, 7000)), (5760, 4320))

    def test_missing_or_unusable_dimensions_fall_back_to_native(self):
        for monitors, index, size in (
            ([], 0, (1920, 1080)), (MONITORS, 2, (1920, 1080)),
            (MONITORS, -1, (1920, 1080)), (MONITORS, 1, (0, 0)),
            ([None], 0, (1280, 720)), ([{"width": "bad", "height": 1}], 0, (1280, 720)),
            (MONITORS, 1, (320, 240)),
        ):
            with self.subTest(monitors=monitors, index=index, size=size):
                self.assertEqual(stream_size("controller", monitors, index, size), NATIVE)

    def test_controller_size_uses_window_display_not_window_bounds(self):
        def current(index, ptr):
            self.assertEqual(index, 2)
            ptr._obj.w, ptr._obj.h = 3840, 2160
            return 0

        with (patch.object(viewer.sdl2, "SDL_GetWindowDisplayIndex", return_value=2) as display,
              patch.object(viewer.sdl2, "SDL_GetCurrentDisplayMode", side_effect=current) as read):
            self.assertEqual(viewer._display_size(None), (3840, 2160))
            display.return_value = -1
            self.assertEqual(viewer._display_size(None), (0, 0))
            read.assert_called_once()


class ViewerSizeTests(unittest.TestCase):
    def setUp(self):
        with (patch.object(viewer.socket, "socket"), patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            self.v = viewer.NativeRemoteViewer("127.0.0.1", 18444, "", client_name="test")
        self.v._controller_size = (1920, 1080)
        self.v.send_ctrl_reliable = Mock(return_value=1)

    def authenticate(self, monitors=MONITORS, **video):
        payload = json.dumps({"monitors": monitors, "video_config": video}).encode()
        reply = viewer.MAGIC + bytes([viewer.S_AUTH_OK]) + payload, self.v.target
        self.v.sock.recvfrom.side_effect = [reply, reply, OSError()]
        self.v._rx_loop()

    def test_restore_remote_native_from_legacy_scaled_host_once(self):
        self.authenticate(width=1280, height=720)
        self.v.send_ctrl_reliable.assert_called_once_with(
            {"type": "set_video", "persist": False, "width": 0, "height": 0})

    def test_missing_monitors_and_native_config_do_not_restart(self):
        self.v.resolution_mode = "controller"
        self.authenticate(monitors=[])
        self.v.send_ctrl_reliable.assert_not_called()

    def test_low_bitrate_relay_still_applies_fit(self):
        self.v.resolution_mode = "controller"
        self.v.is_relay = True
        self.authenticate(bitrate_mbps=5, monitor_index=1)
        self.v.send_ctrl_reliable.assert_called_once_with(
            {"type": "set_video", "persist": False, "width": 608, "height": 1080})

    def test_cap_and_scale_together_without_restoring_size_on_direct(self):
        self.v.resolution_mode = "controller"
        self.v.is_relay = True
        self.authenticate(bitrate_mbps=40)
        self.v.send_ctrl_reliable.assert_called_once_with({
            "type": "set_video", "persist": False, "width": 1920, "height": 1080,
            "bitrate_mbps": 10, "fps": 60, "chroma": "420", "gop_seconds": 1,
        })
        self.assertEqual(self.v._relay_overrides, {"bitrate_mbps": (40, 10)})
        self.assertFalse(self.v._user_manual_config)

    def test_quick_preset_does_not_change_host_defaults(self):
        payload = {"type": "set_video", "width": 0, "height": 0, "fps": 30}
        self.v._apply_video_choice(dict(payload), self.v.video_config, preset=True)
        self.v.send_ctrl_reliable.assert_called_once_with(dict(payload, persist=False))

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_f8_recomputes_for_selected_monitor_and_keeps_relay_guard(self):
        self.v.monitors = MONITORS
        self.v.authenticated = True
        tk = viewer.tk

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def inspect(win):
            try:
                win.update()
                controls = list(widgets(win))
                menus = {w["text"]: w.nametowidget(w["menu"]) for w in controls if isinstance(w, tk.OptionMenu)}
                menus["主屏"].invoke(1)
                menus["被控端原始分辨率"].invoke(1)
                self.assertTrue(any(isinstance(w, tk.Label) and "608×1080" in w["text"] for w in controls))
                next(w for w in controls if isinstance(w, tk.Button) and w["text"] == "应用设置").invoke()
            finally:
                if win.tk.call("info", "commands", "."):
                    win.destroy()

        with patch.object(tk.Tk, "mainloop", inspect):
            self.v._run_settings_tk()
        self.v.send_ctrl_reliable.assert_called_once_with({
            "type": "set_video", "persist": False, "monitor_index": 1, "width": 608, "height": 1080,
        })
        self.assertFalse(self.v._user_manual_config)
        self.assertEqual(self.v.resolution_mode, "controller")
