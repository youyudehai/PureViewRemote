"""Reconnect through the production F8 settings path, with temporary per-device files."""
import ctypes
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import native_viewer as viewer
import quality_preferences as quality
from udp_proto import pack_video_chunks

PRIMARY = {"width": 3840, "height": 2160}
SECONDARY = {"width": 1920, "height": 1080}
DEVICE = "12345678"


class PreferenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(viewer, "DATA_DIR", self.root))
        self.enterContext(patch.object(viewer.socket, "socket"))
        self.enterContext(patch.object(viewer, "disable_udp_connreset"))
        self.enterContext(patch.object(viewer, "_detect_preferred_hwaccel", return_value=None))

    def make(self, did=DEVICE, route="P2P直连", **kwargs):
        v = viewer.NativeRemoteViewer("127.0.0.1", 1234, "test-pin", device_id=did,
                                      link_label="demo·" + route, is_relay=route == "中继", **kwargs)
        v.send_ctrl_reliable = Mock(return_value=1)
        v._controller_size = (1920, 1080)
        return v

    def ready(self, v, *, hot=True, monitors=None, **video):
        v.video_config.update(video)
        v._authed_ts = 10
        v.authenticated = True
        v._hot_bitrate = hot
        v.monitors = [PRIMARY, SECONDARY] if monitors is None else monitors
        v._reassembler.accept_generation(1)
        v._profile_gen = v._direct_generation = 1
        v._startup_profile(10)
        if v.send_ctrl_reliable.called:
            sent = v.send_ctrl_reliable.call_args.args[0]
            self.assertIs(sent['persist'], False)
            self.assertEqual(sent.get("restore_gen"), 1)
            v.video_config.update({k: x for k, x in sent.items() if k in quality.FIELDS})
        return v

    def edit(self, v, *, mode="remote", preset=False, **changes):
        initial = v._settings_initial()["video"]
        video = changes if preset else {**initial, **changes}
        v._settings_command(dict(op="apply", mode=mode, audio=v.audio_enabled, preset=preset,
                                 video=dict(type="set_video", **video)), initial)
        if v._profile_write:
            self.assertTrue(v._profile_write.result(timeout=3))

    def test_default_office_once_even_when_metadata_and_login_reordered(self):
        for reverse in (False, True):
            v = self.make()
            def packet(kind, **data):
                return viewer.MAGIC + bytes([kind]) + json.dumps(data).encode(), v.target
            auth = packet(viewer.S_AUTH_OK, monitors=[PRIMARY], video_config=dict(codec="h264"), hot_bitrate=False)
            video = packet(viewer.S_VIDEO_CONFIG, stream_gen=7, quality_restore=True,
                           direct_quality=True, runtime=dict(hot_bitrate=True), video_config=dict(codec="h264"))
            again = packet(viewer.S_VIDEO_CONFIG, stream_gen=8, quality_restore=True, direct_quality=True,
                           runtime=dict(hot_bitrate=True), video_config=quality.OFFICE)
            v.sock.recvfrom.side_effect = [*([video, auth] if reverse else [auth, video]), video, again, auth, OSError()]
            v._rx_loop()
            v.send_ctrl_reliable.assert_called_once_with(dict(type="set_video", persist=False,
                restore_gen=7, preset="hq", codec="hevc", bitrate_mbps=30))
            self.assertEqual(v.video_config["codec"], "hevc")
            self.assertTrue(v._hot_bitrate)

    def test_unchanged_office_legacy_non_native_and_small_displays(self):
        for v in (self.ready(self.make(), **quality.OFFICE), self.ready(self.make(), hot=False),
                  self.ready(self.make(), monitors=[SECONDARY])):
            v.send_ctrl_reliable.assert_not_called()
        v = self.make()
        v.authenticated = True
        v._direct_generation = 1
        v._startup_profile(3)
        v.send_ctrl_reliable.assert_not_called()

    def test_manual_reconnect_separate_devices_and_no_host_profile_write(self):
        v = self.ready(self.make())
        self.edit(v, width=1920, height=1080, monitor_index=1, fps=30, bitrate_mbps=18,
                  codec="h264", chroma="444", draw_mouse=True)
        self.assertFalse(v.send_ctrl_reliable.call_args.args[0]["persist"])
        path = v._profile_path
        self.assertNotIn(DEVICE, path.name)
        data = path.read_text()
        for forbidden in ("test-pin", DEVICE, "audio", "hdr_mode", "127.0.0.1", "auth"):
            self.assertNotIn(forbidden, data)
        again = self.ready(self.make(route="局域网直连"))
        self.assertTrue(again._fixed_quality)
        for key, value in dict(width=1920, height=1080, fps=30, bitrate_mbps=18,
                               monitor_index=1, codec="h264", chroma="444", draw_mouse=True).items():
            self.assertEqual(again.video_config[key], value)
        other = self.ready(self.make("87654321"))
        self.assertEqual(other.video_config["bitrate_mbps"], 30)
        self.assertEqual(other.video_config["codec"], "hevc")
        self.assertEqual(other.video_config["width"], 0)

    def test_manual_rate_only_and_office_after_quick_preset(self):
        v = self.ready(self.make())
        self.edit(v, bitrate_mbps=37)
        v.send_ctrl_reliable.assert_called_with(dict(type="set_video", bitrate_mbps=37, persist=False))
        v = self.ready(self.make())
        self.assertTrue(v._fixed_quality)
        self.assertEqual(v.video_config["bitrate_mbps"], 37)
        self.edit(v, preset=True, chroma="420", width=0, height=0, bitrate_mbps=6, codec="hevc", fps=30)
        v = self.ready(self.make())
        self.assertEqual(v.video_config["bitrate_mbps"], 6)
        v._settings_command(dict(op="office"), {})
        self.assertTrue(v._profile_write.result(timeout=3))
        v = self.ready(self.make())
        self.assertFalse(v._fixed_quality)
        self.assertEqual(v.video_config["bitrate_mbps"], 30)

    def test_fit_recomputes_and_explicit_resolution_wins_without_losing_encoder_settings(self):
        v = self.ready(self.make())
        self.edit(v, width=1280, height=720, bitrate_mbps=27)
        v = self.ready(self.make(resolution_mode="controller", resolution_override=True))
        self.assertEqual(v.video_config["width"], 1920)
        self.assertTrue(v._profile_write.result(timeout=3))
        v = self.make()
        v._controller_size = (2560, 1600)
        self.ready(v)
        self.assertEqual((v.video_config["width"], v.video_config["height"]), (2560, 1440))
        self.assertEqual(v.video_config["bitrate_mbps"], 27)
        v = self.ready(self.make(resolution_mode="remote", resolution_override=True))
        self.assertEqual(v.video_config["width"], 0)
        self.assertTrue(v._profile_write.result(timeout=3))
        self.assertEqual(self.ready(self.make()).video_config["width"], 0)

    def test_relay_cap_is_not_remembered_after_unrelated_edit_or_handoff(self):
        v = self.ready(self.make())
        self.edit(v, fps=90, bitrate_mbps=36)
        v = self.ready(self.make(route="中继"))
        self.assertEqual(v.video_config["bitrate_mbps"], 10)
        self.assertEqual(v.video_config["fps"], 60)
        self.edit(v, width=1280, height=720)
        v = self.ready(self.make())
        self.assertEqual(v.video_config["bitrate_mbps"], 36)
        self.assertEqual(v.video_config["fps"], 90)
        self.assertEqual(v.video_config["width"], 1280)
        v = self.ready(self.make("87654321", route="中继"))
        v._read_route = lambda: "direct"
        v._poll_route(12)
        v._poll_route(14)
        self.assertEqual(v.send_ctrl_reliable.call_count, 2)
        self.assertEqual(v.send_ctrl_reliable.call_args.args[0]["bitrate_mbps"], 30)

    def test_custom_handoff_uses_current_generation_and_new_manual_choice_wins(self):
        self.edit(self.ready(self.make()), bitrate_mbps=36)
        v = self.ready(self.make(route="中继"))
        v._read_route = lambda: "direct"
        v._poll_route(12)
        v.send_ctrl_reliable.assert_called_with(dict(type="set_video", persist=False,
                                                   restore_gen=1, bitrate_mbps=36))
        v = self.ready(self.make(route="中继"))
        self.edit(v, bitrate_mbps=18)
        v.send_ctrl_reliable.reset_mock()
        v._read_route = lambda: "direct"
        v._poll_route(12)
        v._poll_route(18)
        v.send_ctrl_reliable.assert_not_called()
        self.assertEqual(self.ready(self.make()).video_config["bitrate_mbps"], 18)

    def test_missing_monitor_uses_primary_and_untrusted_file_is_ignored(self):
        v = self.ready(self.make())
        self.edit(v, monitor_index=1)
        again = self.ready(self.make(), monitors=[PRIMARY])
        self.assertEqual(again.video_config["monitor_index"], 0)
        for data in (b"not json", b'{"mode":"remote","values":{"hdr_mode":"sdr"}}',
                     b'{"mode":"remote","values":{"monitor_index":true}}', b'1' * 2049):
            v._profile_path.write_bytes(data)
            self.assertEqual(quality.load(v._profile_path), quality.Choice())
        self.assertIsNone(quality.for_device(self.root, "../../x"))
        self.assertIsNone(quality.for_device(self.root, ""))

    def test_audio_only_and_unknown_display_do_not_capture_adaptive_quality(self):
        v = self.ready(self.make(), hdr_mode="off")
        v._toggle_hdr()
        original = v._settings_initial()["video"]
        v._settings_command(dict(op="apply", mode="remote", audio=False, preset=False,
                                 video=dict(type="set_video", **original)), original)
        self.assertTrue(v._profile_write.result(timeout=3))
        self.assertEqual(quality.load(v._profile_path), quality.Choice(local={"audio": False}))
        self.assertFalse(self.make().audio_enabled)
        self.assertTrue(self.make("87654321").audio_enabled)
        self.edit(v, bitrate_mbps=28)
        self.assertFalse(self.make().audio_enabled)
        v._set_audio(True)
        self.assertTrue(v._profile_write.result(timeout=3))
        self.assertTrue(self.make().audio_enabled)
        self.assertEqual(self.make()._choice.values["bitrate_mbps"], 28)

    def test_local_controls_roundtrip_whitelist_and_display_bound_hdr(self):
        display = dict(PRIMARY, index=0, device="display-private-name", name="panel")
        runtime = dict(monitor=display, hdr_detected=True, backend="ddagrab")
        v = self.ready(self.make(), monitors=[display], hdr_mode="off")
        v._update_hdr_runtime(runtime)
        v._toggle_hdr()
        v._remember_local(window=[1200, 800], fullscreen=True, locked=True)
        self.assertTrue(v._profile_write.result(timeout=3))
        self.assertNotIn(display["device"], v._profile_path.read_text())
        self.assertTrue(self.make().fullscreen)
        self.assertTrue(self.make()._restore_lock)
        self.assertFalse(self.make().pointer_locked)
        self.assertEqual(self.make()._choice.local["window"], [1200, 800])
        for capable, detected, panel, expected in (
                (False, True, display, False), (True, False, display, False),
                (True, True, dict(display, device="different"), False), (True, True, display, True)):
            other = self.make()
            other.video_config["hdr_mode"] = "off"
            other._hdr_restore_supported = capable
            other._update_hdr_runtime(dict(runtime, monitor=panel, hdr_detected=detected))
            self.ready(other, monitors=[panel])
            sent = other.send_ctrl_reliable.call_args.args[0]
            self.assertEqual(sent.get("hdr_mode"), "sdr" if expected else None)
        other.video_config["hdr_mode"] = "sdr"
        other._toggle_hdr()
        self.assertTrue(other._profile_write.result(timeout=3))
        self.assertEqual(self.make()._choice.local["hdr"][quality.display_key(display)], "off")

    def test_explicit_relay_requires_success_enabled_node_and_delivered_video(self):
        options = ("one:1234", "two:1234")
        v = self.ready(self.make(route="中继"))
        v._session_pipe = Mock()
        v._relay_options = options
        v._relay_available = True
        v._choose_relay(2)
        v._path_tick(11)
        self.assertIsNone(v._profile_write)
        v._finish_path(True, 12, "OK")
        self.assertTrue(v._profile_write.result(timeout=3))
        self.assertNotIn("two:1234", v._profile_path.read_text())
        for route, enabled, expect in (("中继", 0, False), ("中继", 2, False),
                                       ("P2P直连", 3, False), ("中继", 1, True)):
            again = self.ready(self.make(route=route))
            again._session_pipe = Mock()
            again._relay_available = True
            again._relay_enabled = enabled
            again._relay_options = options[::-1]
            again._read_route = lambda: "relay" if route == "中继" else "direct"
            again._poll_route(13)
            again._path_tick(13)
            self.assertFalse(again._relay_pending)
            again._ever_decoded = True
            again._path_tick(14)
            self.assertEqual(again._relay_pending, expect)
            if expect:
                self.assertEqual(again._path_index, 1)
                again._finish_path(False, 15, "error")
                again._path_tick(16)
                self.assertFalse(again._relay_pending)
                self.assertEqual(again._relay_selected, 0)

    def test_invalid_local_fields_cannot_become_controls(self):
        for bad in (dict(audio=1), dict(locked="yes"), dict(window=[0, 800]),
                    dict(window=[1920, 1080, 0]), dict(hdr={"abc": "software"}),
                    dict(relay="http://example.test"), dict(token="unknown")):
            with self.assertRaises(ValueError):
                quality.Choice.parse(dict(mode="remote", values={}, local=bad))

    def test_authenticated_sdl_shortcuts_and_resize_survive_close_and_release_for_f8(self):
        sdl = viewer.sdl2
        v = self.ready(self.make())

        def push(event):
            self.assertEqual(sdl.SDL_PushEvent(ctypes.byref(event)), 1)

        def enqueue():
            event = sdl.SDL_Event()
            event.type = sdl.SDL_WINDOWEVENT
            event.window.event = sdl.SDL_WINDOWEVENT_RESIZED
            event.window.data1, event.window.data2 = 860, 500
            push(event)
            for key in (sdl.SDL_SCANCODE_M, sdl.SDL_SCANCODE_L, sdl.SDL_SCANCODE_F8, sdl.SDL_SCANCODE_F11):
                event = sdl.SDL_Event()
                event.type = sdl.SDL_KEYDOWN
                event.key.keysym.scancode = key
                event.key.keysym.mod = sdl.KMOD_CTRL | sdl.KMOD_SHIFT
                push(event)
                event.type = sdl.SDL_KEYUP
                push(event)
            event.type = sdl.SDL_QUIT
            push(event)

        v._rx_loop = lambda: None
        v._init_audio = enqueue
        v._open_settings_popup = Mock(side_effect=lambda: self.assertFalse(v.pointer_locked))
        with (patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
              patch.object(viewer, "enable_dpi_awareness"), patch.object(sdl, "SDL_SetWindowFullscreen", return_value=0),
              patch.object(sdl, "SDL_SetRelativeMouseMode", return_value=0)):
            self.assertEqual(v.run(), 0)
        v._open_settings_popup.assert_called_once()
        self.assertTrue(v._profile_write.result(timeout=3))
        again = self.make()
        self.assertEqual(again._choice.local["window"], [860, 500])
        self.assertFalse(again.audio_enabled)
        self.assertTrue(again.fullscreen)
        self.assertTrue(again._restore_lock)
        self.assertFalse(again.pointer_locked)

    def test_missing_metadata_is_requested_once_and_early_f8_edit_wins(self):
        v = self.make()
        v.authenticated = True
        v._reassembler.accept_generation(1)
        for t in (.5, .7, 1.2):
            v._startup_profile(t)
        v.send_ctrl_reliable.assert_called_once_with({"type": "get_video_config"})
        self.edit(v, bitrate_mbps=35)
        v._profile_gen = v._direct_generation = 1
        v._startup_profile(3)
        self.assertEqual(v.send_ctrl_reliable.call_count, 2)

    def test_missing_restart_metadata_retries_only_for_capable_peer(self):
        for supports, responds, count in ((False, False, 0), (True, False, 2), (True, True, 1)):
            with self.subTest(supports=supports, responds=responds):
                v = self.make()
                v.authenticated = True
                v._await_profile = False
                v.monitors = [PRIMARY]
                def metadata(gen):
                    data = dict(stream_gen=gen, quality_restore=supports, direct_quality=True,
                                video_config=quality.OFFICE, runtime=dict(hot_bitrate=True))
                    return viewer.MAGIC + bytes([viewer.S_VIDEO_CONFIG]) + json.dumps(data).encode(), v.target
                # Video survives a lost init packet, including 8-bit generation wrap.
                key = pack_video_chunks(b"frame", 1, True, viewer.CODEC_HEVC, 0, 0)[0]
                v.sock.recvfrom.side_effect = [metadata(255), (key, v.target), TimeoutError(),
                                              metadata(0) if responds else TimeoutError(),
                                              TimeoutError(), TimeoutError(), OSError()]
                with patch.object(viewer, "time") as clock:
                    clock.monotonic.side_effect = [0., 0., .02, .25, .35, .50, 1.20, 3.]
                    clock.perf_counter.return_value = 1.
                    v._receive_packets()
                self.assertEqual([call.args[0] for call in v.send_ctrl_reliable.call_args_list],
                                 [{"type": "get_video_config"}] * count)
                self.assertEqual(v._office_available(), responds)
                self.assertFalse(v._profile_path.exists())

    def test_late_restart_notifications_and_metadata_cannot_undo_hot_edit(self):
        def packet(kind, **data):
            return viewer.MAGIC + bytes([kind]) + json.dumps(data).encode()

        initial = packet(viewer.S_VIDEO_CONFIG, stream_gen=3, video_revision=7,
                         quality_restore=True, direct_quality=True,
                         video_config=quality.OFFICE, runtime=dict(hot_bitrate=True))
        hot = packet(viewer.S_CTRL_JSON, type="config_updated", stream_gen=3, video_revision=9,
                     video_config=dict(bitrate_mbps=37), hot_bitrate=True)
        stale = packet(viewer.S_CTRL_JSON, type="config_updated", stream_gen=3, video_revision=8,
                       video_config=dict(bitrate_mbps=24), hot_bitrate=True)
        previous = packet(viewer.S_CTRL_JSON, type="config_updated", stream_gen=2, video_revision=6,
                          video_config=dict(bitrate_mbps=10), hot_bitrate=False)
        for first in ([initial, hot], [hot, initial]):
            v = self.make()
            v.authenticated = True
            v._await_profile = False
            replies = [*first, stale, initial, previous]
            v.sock.recvfrom.side_effect = [(data, v.target) for data in replies] + [OSError()]
            v._receive_packets()
            self.assertTrue(v._hot_bitrate)
            self.assertEqual(v.video_config["bitrate_mbps"], 37)
            v.send_ctrl_reliable.assert_not_called()
