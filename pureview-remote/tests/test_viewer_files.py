"""Exercise local SDL controls and the private file window channel offline."""
import ctypes
import json
from multiprocessing.connection import Pipe
import os
import unittest
from unittest.mock import MagicMock, Mock, call, patch

import native_viewer as viewer
from native_viewer import sdl2
import settings_bridge as bridge
from viewer_files import FileDrops, FilesButton


def drop_event(kind, data=b""):
    event = sdl2.SDL_Event()
    event.type = kind
    if data:
        buf = sdl2.SDL_malloc(len(data) + 1)
        ctypes.memmove(buf, data + b"\0", len(data) + 1)
        ctypes.c_void_p.from_address(ctypes.addressof(event.drop) + sdl2.SDL_DropEvent.file.offset).value = buf
    return event


class FileViewerTests(unittest.TestCase):
    def setUp(self):
        with (patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
              patch.object(viewer.socket, "socket")):
            self.v = viewer.NativeRemoteViewer("localhost", 0, "")

    def test_resume_scope_comes_from_signed_device_challenge(self):
        target = ("127.0.0.1", 18444)
        device = "TEST1234"
        with (patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
              patch.object(viewer.socket, "socket")):
            v = viewer.NativeRemoteViewer(*target, "123456", device_id=device,
                                          controller_key=viewer.access_keys.Ed25519PrivateKey.generate())
        v._files_port = 18443

        def packet(kind, **body):
            return viewer.MAGIC + bytes([kind]) + json.dumps(body).encode(), target

        v.sock.recvfrom.side_effect = [
            packet(viewer.S_AUTH_PENDING, type="auth_challenge", proof_mode="device",
                   device_id=device, nonce="e" * 64, files_pin="a" * 43 + "="),
            packet(viewer.S_AUTH_OK, files_v=2, device_id="OTHER123"),
            OSError(),
        ]
        v._receive_packets()
        self.assertTrue(v.authenticated)
        self.assertEqual(v._files_options["device"], device)
        self.assertEqual(v._files_options["v"], 2)
        self.assertEqual(json.loads(v.sock.sendto.call_args_list[0].args[0][3:])["files_v"], 1)

    def test_button_is_local_and_explorer_selection_reuses_one_panel(self):
        v = self.v
        v.authenticated = True
        v._files_options = {"v": 2}
        v._init_audio = v._rx_loop = lambda: None
        v._send_mouse_btn = Mock()
        v._send_mouse_abs = Mock()
        v._latest_frame = viewer.DecodedFrameSlot(64, 48, "bgra", viewer.av.VideoFrame(64, 48, "bgra"))
        v._frame_dirty = True
        down, up = sdl2.SDL_MOUSEBUTTONDOWN, sdl2.SDL_MOUSEBUTTONUP
        name = r"C:\工作\文档 1.txt"
        other = r"C:\工作\report.pdf"
        events = iter([
            None, (down, 720), (up, 720),  # visible button
            (down, 45), (up, 720),         # remote drag ending over the button
            (down, 720), (up, 45),         # release off the button cancels local click
            drop_event(sdl2.SDL_DROPBEGIN),
            drop_event(sdl2.SDL_DROPFILE, name.encode()),
            drop_event(sdl2.SDL_DROPFILE, other.encode()),
            drop_event(sdl2.SDL_DROPCOMPLETE),
            (down, 720), (up, 720),        # restore the existing file window
        ])

        def next_event(ptr, _timeout):
            value = next(events, "quit")
            if value is None:
                return 0
            ev = ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents
            if value == "quit":
                ev.type = sdl2.SDL_QUIT
            elif isinstance(value, tuple):
                ev.type, ev.button.x = value
                ev.button.y = 20
                ev.button.button = sdl2.SDL_BUTTON_LEFT
            else:
                ctypes.memmove(ptr, ctypes.byref(value), ctypes.sizeof(value))
            return 1

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "SettingsSession") as session,
            patch.object(sdl2, "SDL_WaitEventTimeout", next_event),
            patch.object(sdl2, "SDL_PollEvent", return_value=0),
        ):
            self.assertEqual(v.run(), 0)
        session.assert_called_once_with({"v": 2}, v._files_status, files=True)
        self.assertEqual(session.return_value.notify_files.call_args_list, [call([name, other]), call(())])
        self.assertEqual(v._send_mouse_btn.call_args_list, [call(0, True), call(0, False)])
        self.assertEqual(v._send_mouse_abs.call_count, 2)
        self.assertEqual(v._files_status()["frames"], 1)

    def test_hidpi_and_drag_keep_button_clickable_and_hdr_clear(self):
        button = FilesButton()
        button.scale = 1.5
        activate = Mock()
        hdr = sdl2.SDL_Rect(300, 12, 500, 64)
        draws = []

        def copy(_renderer, _texture, _src, dest):
            rect = ctypes.cast(dest, ctypes.POINTER(sdl2.SDL_Rect)).contents
            draws.append((rect.x, rect.y, rect.w, rect.h))
            return 0

        with patch("viewer_files._button_texture", return_value=True) as make, patch.object(sdl2, "SDL_RenderCopy", copy):
            button.render(None, 1200, 800, 2400, 1600, hdr)
            r = button.rect
            self.assertGreater(r.y, hdr.y + hdr.h)
            self.assertEqual(draws[-1], (2 * r.x, 2 * r.y, 348, 96))
            self.assertTrue(button.hit(600, r.y + 10))
            self.assertFalse(button.motion(600, r.y + 10, 1))
            button.left(600, r.y + 10, True, activate)
            self.assertTrue(button.motion(1600, r.y + 10, 1))
            button.render(None, 1200, 800, 2400, 1600, hdr)
            button.left(1150, r.y + 10, False, activate)
            activate.assert_not_called()
            # Fullscreen/size changes retain the chosen side; no per-frame textures.
            button.render(None, 1920, 1080, 1920, 1080, None)
            self.assertEqual(make.call_count, 2)
            self.assertFalse(button.hit(960, 20))
            self.assertTrue(button.left(1870, 20, True, activate))
            self.assertTrue(button.left(1870, 20, False, activate))
            activate.assert_called_once()

    def test_ignored_drop_allocations_freed_once_and_batches_bounded(self):
        drops = FileDrops()
        with patch.object(sdl2, "SDL_free", wraps=sdl2.SDL_free) as free:
            drops.receive(drop_event(sdl2.SDL_DROPBEGIN), False)
            self.assertIsNone(drops.receive(drop_event(sdl2.SDL_DROPFILE, b"C:/ignored.txt"), True))
            self.assertFalse(drops.receive(drop_event(sdl2.SDL_DROPCOMPLETE), True))
            self.assertIsNone(drops.receive(drop_event(sdl2.SDL_DROPTEXT, b"text"), True))
            self.assertIsNone(drops.receive(drop_event(sdl2.SDL_DROPFILE, b"\xff"), True))
            self.assertEqual(free.call_count, 3)
            drops.receive(drop_event(sdl2.SDL_DROPBEGIN), True)
            for _ in range(bridge.MAX_DROP_FILES + 1):
                drops.receive(drop_event(sdl2.SDL_DROPFILE, b"C:/report.pdf"), True)
            with self.assertRaises(ValueError):
                drops.receive(drop_event(sdl2.SDL_DROPCOMPLETE), True)
            self.assertEqual(free.call_count, bridge.MAX_DROP_FILES + 4)

    def test_only_ordinary_absolute_windows_paths_accepted(self):
        drops = FileDrops()
        for path in (r"\\server\share\file", r"\\.\COM1", r"\\?\C:\secret",
                     r"C:\folder\CON.txt", r"C:\file:stream", r"..\file", r"C:\tmp\..\file"):
            self.assertIsNone(drops.receive(drop_event(sdl2.SDL_DROPFILE, path.encode()), True))
        path = r"F:\工作\文件.pdf"
        self.assertEqual(drops.receive(drop_event(sdl2.SDL_DROPFILE, path.encode()), True), [path])

    def test_only_authenticated_negotiated_panel_receives_paths(self):
        v = self.v
        with patch.object(viewer, "SettingsSession") as create:
            v._open_files(["sensitive"])
            create.assert_not_called()
            v.authenticated = True
            v._open_files(["sensitive"])
            create.assert_called_once_with({}, v._files_status, files=True)
            create.return_value.notify_files.assert_called_once_with(())

    def test_pacing_uses_fresh_samples_and_actual_presented_frames(self):
        v = self.v
        v._rtt_samples.append((9.9, 11.8))
        v._last_video_present = 9.72
        v._presented_frames = 79
        v._reassembler.incomplete_drops = 3
        v._decode_queue.dropped = 2
        v._rtt_baseline_ms = 7
        v.render_fps, v.server_fps, v.cur_mbps = 56.8, 59.9, 23.8
        with patch.object(viewer.time, "perf_counter", return_value=10):
            self.assertEqual(v._files_status(), dict(
                op="status", sampled_at=10, rtt_age_ms=100, rtt_ms=12, base_rtt_ms=7, stall_ms=280, visible=True,
                frames=79, fps=57, server_fps=60, drops=5, video_mbps=23.8, relay=False))
        with patch.object(viewer.time, "perf_counter", return_value=12):
            v._playback_visible = False
            sample = v._files_status()
            self.assertEqual((sample["rtt_ms"], sample["stall_ms"], sample["server_fps"]), (0, 0, 0))


class FileBridgeTests(unittest.TestCase):
    def test_private_delivery_waits_for_ready_then_pushes_without_requests(self):
        # Keep both ends in process to exercise the same bounded binary pipe on Windows.
        parent, child = Pipe()
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.return_value = 0
        status = {"op": "status", "frames": 5}
        session = bridge.SettingsSession({"v": 2}, lambda: status, files=True)
        name = r"C:\Users\local\文件.txt"
        with (child, patch.object(bridge, "Pipe", return_value=(parent, MagicMock())),
              patch.object(bridge, "_launch", return_value=proc) as launch):
            self.assertTrue(session.notify_files([name]))
            session.start()
            try:
                self.assertTrue(child.poll(2))
                self.assertEqual(bridge.read(child), {"v": 2})
                self.assertFalse(child.poll(0.1))
                bridge.send(child, {"op": "ready"})
                for expected in ({"op": "drop", "paths": [name]}, status, status):
                    self.assertTrue(child.poll(2))
                    self.assertEqual(bridge.read(child), expected)
                self.assertTrue(session.notify_files())
                self.assertTrue(child.poll(2))
                self.assertEqual(bridge.read(child), {"op": "focus"})
            finally:
                session.close()
            self.assertFalse(session.failed)
            self.assertEqual(launch.call_args.args[1], "--viewer-files")
            self.assertNotIn(name, str(launch.call_args))

    def test_drop_channel_is_bounded_and_excluded_from_f8(self):
        self.assertFalse(bridge.SettingsSession({}, dict).notify_files(["test"]))
        session = bridge.SettingsSession({}, dict, files=True)
        self.assertFalse(session.notify_files(["x"] * 33))
        self.assertFalse(session.notify_files(["读" * 22000]))
        for _ in range(32):
            self.assertTrue(session.notify_files(["ok"]))
        self.assertFalse(session.notify_files(["full"]))
