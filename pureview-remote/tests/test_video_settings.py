"""Offline tests for hot-switching one encoder shared by web and native clients."""

import asyncio
import json
import struct
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audio
from config import AppConfig, VideoConfig
from easytier_mgr import EasyTierStatus
from mp4_parser import MediaSample, StreamInitInfo
from network_info import NetworkInfo
from udp_proto import C_CTRL, MAGIC, S_AUTH_OK, S_CTRL_ACK, S_VIDEO_CONFIG
from udp_server import UdpClient
from tests import desktop_imports

with desktop_imports():
    import encoder
    import server


class VideoSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.json"
        self.cfg = AppConfig(video=VideoConfig(bitrate_mbps=30))
        self.cfg.audio.enabled = False
        self.cfg.ensure_secrets()
        self.cfg.save(self.path)
        with (
            patch.object(server, "get_network_info"),
            patch.object(server, "WindowsInputController"),
            patch.object(server, "AudioStreamer"),
            patch.object(server, "EasyTierManager"),
            patch.object(encoder, "get_ffmpeg_exe", return_value="unused"),
        ):
            self.host = server.PureViewServer(self.cfg, config_path=self.path)
        self.host.audio.stop = AsyncMock()
        self.video = self.host.video
        self.video._running = True
        self.client = UdpClient(("127.0.0.1", 1), "test")
        self.udp = self.host.udp
        self.udp.clients[self.client.addr] = self.client

        async def restart(config):
            self.assertTrue(self.host._pipeline_lock.locked())
            await asyncio.sleep(0)
            self.video.config = config
            self.video.init_info = None

        self.video.restart = AsyncMock(side_effect=restart)

    async def send_udp(self, **updates):
        data = json.dumps({"type": "set_video", **updates}).encode()
        await self.udp._handle_ctrl_json(self.client, data)

    async def test_rate_burst_finishes_in_flight_edit_then_applies_only_last_queued_rate(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def driver(vc):
            started.set()
            await release.wait()
            self.video.config = vc

        self.video.restart.side_effect = driver
        async with asyncio.timeout(3):
            first = asyncio.create_task(self.send_udp(bitrate_mbps=10))
            await started.wait()
            burst = [asyncio.create_task(self.send_udp(bitrate_mbps=i)) for i in range(11, 25)]
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, *burst)
        self.assertEqual([call.args[0].bitrate_mbps for call in self.video.restart.await_args_list],
                         [10, 24])
        self.assertEqual(AppConfig.load(self.path).video.bitrate_mbps, 24)

    async def test_queued_rates_do_not_cross_profiles_fields_clients_or_local_edits(self):
        other = UdpClient(("127.0.0.1", 2), "second")
        self.udp.clients[other.addr] = other
        async with self.host._pipeline_lock:
            edits = [asyncio.create_task(edit) for edit in (
                self.send_udp(bitrate_mbps=10), self.send_udp(bitrate_mbps=11),
                self.send_udp(bitrate_mbps=12, persist=False),
                self.send_udp(bitrate_mbps=13, fps=45),
                self.send_udp(bitrate_mbps=14),
                self.udp._handle_ctrl_json(other, b'{"type":"set_video","bitrate_mbps":15}'),
                self.send_udp(bitrate_mbps=16),
                self.host.apply_video_settings({"fps": 30}),
                self.send_udp(bitrate_mbps=17), self.send_udp(bitrate_mbps=18),
            )]
            await asyncio.sleep(0)
        await asyncio.gather(*edits)
        self.assertEqual([(call.args[0].bitrate_mbps, call.args[0].fps)
                          for call in self.video.restart.await_args_list],
                         [(11, 60), (12, 60), (13, 45), (14, 45), (15, 45),
                          (16, 45), (16, 30), (18, 30)])

    async def test_disconnected_client_waiting_for_lock_cannot_reconfigure_new_session(self):
        async with self.host._pipeline_lock:
            edit = asyncio.create_task(self.send_udp(bitrate_mbps=21))
            await asyncio.sleep(0)
            self.udp.clients[self.client.addr] = UdpClient(self.client.addr, "replacement")
        await edit
        self.video.restart.assert_not_awaited()
        self.assertEqual(AppConfig.load(self.path).video.bitrate_mbps, 30)

    async def test_late_udp_rate_retransmit_is_acked_but_cannot_undo_newer_rate(self):
        def deliver(seq, **patch):
            body = json.dumps({"type": "set_video", **patch}).encode()
            self.udp.on_datagram(MAGIC + struct.pack(">BI", C_CTRL, seq) + body, self.client.addr)

        with patch.object(self.udp, "_send") as send:
            deliver(3, bitrate_mbps=25)
            deliver(1, bitrate_mbps=15)
            deliver(2, bitrate_mbps=18, fps=30)
            await asyncio.sleep(0)
            async with self.host._pipeline_lock:
                pass
            self.assertEqual([call.args[1] for call in send.call_args_list
                              if call.args[1][2] == S_CTRL_ACK],
                             [MAGIC + struct.pack(">BI", S_CTRL_ACK, i) for i in (3, 1, 2)])
        self.assertEqual((self.video.config.bitrate_mbps, self.video.config.fps), (25, 30))

    def only_phone(self, mobile=None):
        self.udp.clients.clear()
        ws = AsyncMock()
        session = server.ClientSession(ws, "127.0.0.1", mobile=mobile)
        self.host.clients[ws] = session
        return session

    async def test_mobile_preset_over_wss_only_changes_temporary_quality_and_cursor(self):
        phone = self.only_phone()
        saved = replace(self.cfg.video)
        before = self.path.read_bytes()
        self.video.config = replace(saved, chroma="444", auto_bitrate=True, gop_seconds=3,
                                    hdr_mode="sdr", monitor_index=2, capture_backend="ddagrab")
        quality = dict(codec="hevc", chroma="420", width=1280, height=720, fps=30,
                       bitrate_mbps=4, draw_mouse=True, gop_seconds=1, auto_bitrate=False)
        expected = replace(self.video.config, **quality)
        request = dict(type="set_video", mobile_preset=True, persist=True, **quality,
                       hdr_mode="off", monitor_index=0, capture_backend="testsrc", preset="hq")
        self.assertFalse(self.video.hot_bitrate)
        await self.host._handle_json_message(phone, json.dumps(request), phone.ws)
        self.video.restart.assert_awaited_once_with(expected)
        self.assertEqual(self.video.config, expected)
        self.assertEqual(self.cfg.video, saved)
        self.assertEqual(self.host._base_fps, saved.fps)
        self.assertEqual(self.path.read_bytes(), before)
        self.host.clients.clear()
        await self.host._maybe_stop_pipelines_if_idle()
        self.assertEqual(self.video.config, saved)

    async def test_office_mobile_preset_restores_hq_temporarily_and_keeps_hdr(self):
        phone = self.only_phone()
        saved = replace(self.cfg.video)
        before = self.path.read_bytes()
        self.video.config = replace(saved, codec="h264", width=1920, height=1080, hdr_mode="sdr")
        quality = dict(codec="hevc", preset="hq", chroma="420", width=0, height=0, fps=60,
                       bitrate_mbps=30, gop_seconds=1, auto_bitrate=False)
        expected = replace(self.video.config, **quality)
        request = dict(type="set_video", mobile_preset=True, persist=True, **quality,
                       hdr_mode="off", monitor_index=3, capture_backend="testsrc")
        await self.host._handle_json_message(phone, json.dumps(request), phone.ws)
        self.video.restart.assert_awaited_once_with(expected)
        self.assertEqual(self.video.config, expected)
        self.assertEqual(self.cfg.video, saved)
        self.assertEqual(self.path.read_bytes(), before)

    async def test_mobile_udp_cursor_preset_does_not_relax_auto_rate_guards(self):
        phone = self.only_phone(mobile=Mock(ready=True))
        saved = replace(self.cfg.video)
        request = dict(type="set_video", mobile_preset=True, draw_mouse=True, hdr_mode="sdr")
        self.assertFalse(self.video.hot_bitrate)
        await self.host._handle_json_message(phone, json.dumps(request), phone.ws)
        self.assertEqual(self.video.config, replace(saved, draw_mouse=True))
        self.assertEqual(self.cfg.video, saved)
        for extra in (dict(mobile_auto=True, bitrate_mbps=6, draw_mouse=False),
                      dict(draw_mouse="false", monitor_index=5)):
            await self.host._handle_json_message(phone, json.dumps({**request, **extra}), phone.ws)
        self.video.restart.assert_awaited_once()
        self.assertEqual(self.video.config, replace(saved, draw_mouse=True))

    async def test_mobile_preset_rechecks_session_and_viewers_after_waiting_for_encoder(self):
        phone = self.only_phone()
        raw = '{"type":"set_video","mobile_preset":true,"fps":30,"persist":true}'
        saved = replace(self.video.config)
        for change in ("native", "web", "replaced"):
            with self.subTest(change=change):
                async with self.host._pipeline_lock:
                    pending = asyncio.create_task(self.host._handle_json_message(phone, raw, phone.ws))
                    await asyncio.sleep(0)
                    self.assertFalse(pending.done())
                    if change == "native":
                        self.udp.clients[self.client.addr] = self.client
                    else:
                        ws = phone.ws if change == "replaced" else AsyncMock()
                        self.host.clients[ws] = server.ClientSession(ws, "127.0.0.1")
                await pending
                self.video.restart.assert_not_awaited()
                self.assertEqual(self.video.config, saved)
                self.assertEqual(self.cfg.video, saved)
                self.udp.clients.clear()
                self.host.clients.clear()
                self.host.clients[phone.ws] = phone
        # An explicit manual change still follows the existing shared controls.
        self.udp.clients[self.client.addr] = self.client
        await self.host._handle_json_message(phone, '{"type":"set_video","fps":30}', phone.ws)
        self.assertEqual(self.video.config.fps, 30)
        self.assertEqual(AppConfig.load(self.path).video.fps, 30)

    async def test_only_monitor_changes_clear_the_selected_conversion(self):
        await self.host.apply_video_settings({"hdr_mode": "sdr"}, persist=False)
        await self.host.apply_video_settings({"fps": 30, "monitor_index": 0})
        self.assertEqual(self.video.config.hdr_mode, "sdr")
        await self.host.apply_video_settings({"monitor_index": 1})
        self.assertEqual(self.video.config.hdr_mode, "off")
        self.assertNotIn("hdr_mode", json.loads(self.path.read_text("utf-8"))["video"])

    async def test_duplicate_gui_web_and_udp_settings_restart_once(self):
        ws = AsyncMock()
        session = server.ClientSession(ws=ws, remote_ip="127.0.0.1")
        self.host.clients[ws] = session
        msg = json.dumps({"type": "set_video", "fps": 30})
        with patch.object(self.cfg, "save", wraps=self.cfg.save) as save:
            await asyncio.gather(
                self.host.apply_video_settings({"fps": 30}),
                self.send_udp(fps=30),
                self.host._handle_json_message(session, msg),
            )
            save.assert_called_once_with(self.path)
        self.video.restart.assert_awaited_once()
        self.assertIsNot(self.cfg.video, self.video.config)
        self.assertEqual(self.video.config.fps, 30)
        self.assertEqual(self.host._base_fps, 30)
        self.assertEqual(json.loads(ws.send.call_args.args[0])["video_config"]["fps"], 30)

    async def test_abr_flag_and_audio_only_save_do_not_restart_video(self):
        await self.host.apply_video_settings({"auto_bitrate": True})
        self.assertTrue(self.video.config.auto_bitrate)
        await self.send_udp(fps=60, bitrate_mbps=30)
        self.assertFalse(self.video.config.auto_bitrate)
        self.video.restart.assert_not_awaited()

    async def test_hdr_switch_is_session_only_without_changing_abr_or_bitrate(self):
        await self.host.apply_video_settings({"auto_bitrate": True})
        await self.host.apply_video_settings({"bitrate_mbps": 8}, persist=False)
        await self.send_udp(hdr_mode="sdr", persist=False)
        self.assertEqual(self.video.config.hdr_mode, "sdr")
        self.assertTrue(self.video.config.auto_bitrate)
        self.assertEqual(self.video.config.bitrate_mbps, 8)
        await self.host.apply_video_settings({"fps": 30})
        self.assertEqual(self.video.config.hdr_mode, "sdr")
        self.assertEqual(self.cfg.video.hdr_mode, "off")
        session = server.ClientSession(ws=AsyncMock(), remote_ip="127.0.0.1")
        await self.host._handle_json_message(
            session, json.dumps({"type": "set_video", "hdr_mode": "software", "persist": False}),
        )
        self.assertEqual(self.video.config.hdr_mode, "software")
        self.assertEqual(self.cfg.video.hdr_mode, "off")
        self.udp.clients.clear()
        await self.host._maybe_stop_pipelines_if_idle()
        self.assertEqual(self.video.config.hdr_mode, "off")
        self.assertEqual(self.video.config.bitrate_mbps, 30)

    async def test_transient_cap_cannot_leak_to_disk_or_next_session(self):
        saved = replace(self.cfg.video)
        await self.send_udp(bitrate_mbps=10, fps=30, persist=False)
        self.assertEqual(self.video.config.bitrate_mbps, 10)
        self.assertEqual(self.host._base_fps, 60)
        self.cfg.save(self.path)  # Unrelated setting saved during a relay session.
        self.assertEqual(AppConfig.load(self.path).video, saved)
        await self.host._maybe_stop_pipelines_if_idle()
        self.assertEqual(self.video.config.bitrate_mbps, 10)
        self.udp.clients.clear()
        await self.host._maybe_stop_pipelines_if_idle()
        await self.host.apply_video_settings({"bitrate_mbps": 5}, persist=False)
        self.assertEqual(self.video.config, saved)
        self.assertIsNot(self.video.config, self.cfg.video)

    async def test_partial_manual_change_does_not_persist_abr_step(self):
        await self.host.apply_video_settings({"bitrate_mbps": 5}, persist=False)
        await self.host.apply_video_settings({"width": 1281})
        self.assertEqual(self.video.config.width, 1280)
        self.assertEqual(self.video.config.bitrate_mbps, 5)
        self.assertEqual(self.cfg.video.width, 1280)
        self.assertEqual(self.cfg.video.bitrate_mbps, 30)
        self.assertEqual(AppConfig.load(self.path).video, self.cfg.video)
        self.udp.clients.clear()
        await self.host._maybe_stop_pipelines_if_idle()
        self.assertEqual(self.video.config, self.cfg.video)

    async def test_saving_current_live_settings_needs_no_second_restart(self):
        await self.send_udp(bitrate_mbps=10, persist=False)
        await self.send_udp(bitrate_mbps=10)
        self.video.restart.assert_awaited_once()
        self.assertEqual(AppConfig.load(self.path).video.bitrate_mbps, 10)

    async def test_save_failure_preserves_old_profile_and_running_stream(self):
        saved = replace(self.cfg.video)
        with patch.object(self.cfg, "save", side_effect=PermissionError), self.assertRaises(PermissionError):
            await self.host.apply_video_settings({"fps": 30})
        self.assertEqual(self.cfg.video, saved)
        self.assertEqual(self.video.config, saved)
        self.video.restart.assert_not_awaited()

    async def test_idle_and_cursor_preferences(self):
        self.video._running = False
        await self.host.apply_video_settings({"draw_mouse": True})
        self.video.restart.assert_not_awaited()
        with patch.object(self.video, "start", new_callable=AsyncMock):
            await self.host._ensure_pipelines_started(single_cursor=True)
        self.assertFalse(self.video.config.draw_mouse)
        self.assertTrue(self.cfg.video.draw_mouse)

    async def test_native_fast_path_switches_once_for_mixed_viewers(self):
        self.video._running = False
        with patch.object(self.video, "start", new_callable=AsyncMock):
            await self.host._ensure_pipelines_started()
        self.assertTrue(self.video.native_only)
        self.video._running = True
        self.video.config.hdr_mode = "sdr"
        await self.host._ensure_pipelines_started()
        self.video.restart.assert_not_awaited()
        ws = AsyncMock()
        self.host.clients[ws] = server.ClientSession(ws=ws, remote_ip="127.0.0.1", mode="mse")
        native_init = StreamInitInfo("video", "avc1.640033", "", b"", 1280, 720, 1000, b"")
        with patch.object(self.udp, "on_video_init") as udp_init:
            await self.host._on_video_init(native_init, {})
            udp_init.assert_called_once()
            ws.send.assert_not_called()
        await self.host._ensure_pipelines_started()
        self.assertFalse(self.video.native_only)
        self.assertEqual(self.video.config.hdr_mode, "sdr")
        await self.host._ensure_pipelines_started()
        self.host.clients.clear()
        await self.host._ensure_pipelines_started()
        self.video.restart.assert_awaited_once()
        self.assertFalse(self.video.native_only)
        self.udp.clients.clear()
        await self.host._maybe_stop_pipelines_if_idle()
        self.assertFalse(self.video.native_only)

    async def test_browser_can_join_existing_native_mp4_without_restart(self):
        self.video.native_only = True
        self.video.init_info = StreamInitInfo("video", "av01", "", b"", 1280, 720, 90000, b"mp4")
        ws = AsyncMock()
        self.host.clients[ws] = server.ClientSession(ws=ws, remote_ip="127.0.0.1", mode="mse")
        await self.host._ensure_pipelines_started()
        self.assertFalse(self.video.native_only)
        self.video.restart.assert_not_awaited()

    async def test_muted_phone_and_native_do_not_open_audio_until_requested(self):
        self.cfg.audio.enabled = True
        self.host.audio.is_running = False
        self.host.audio.start = AsyncMock()
        self.client.audio_enabled = False
        ws = AsyncMock()
        sess = self.host.clients[ws] = server.ClientSession(ws, "127.0.0.1", audio_enabled=False)
        await self.host._ensure_pipelines_started()
        self.assertIsNone(self.host._audio_start)
        self.host.audio.start.assert_not_awaited()
        enable = '{"type":"set_client_audio","enabled":true}'
        await self.host._handle_json_message(sess, enable)
        await self.udp._handle_ctrl_json(self.client, enable.encode())
        await self.host._audio_start
        self.host.audio.start.assert_awaited_once()
        self.video.restart.assert_not_awaited()

    async def test_audio_pending_start_cannot_outlive_last_viewer(self):
        self.cfg.audio.enabled = True
        self.host.audio.is_running = False
        self.host.audio.start = AsyncMock()
        await self.host._ensure_pipelines_started()
        work = self.host._audio_start
        self.udp.clients.clear()
        await self.host._maybe_stop_pipelines_if_idle()
        await work
        self.host.audio.start.assert_not_awaited()
        self.assertIsNone(self.host._audio_start)

    async def test_disconnect_serializes_with_inflight_audio_start(self):
        self.cfg.audio.enabled = True
        self.host.audio.is_running = False
        entered, release = asyncio.Event(), asyncio.Event()
        async def startup():
            entered.set()
            await release.wait()
        self.host.audio.start = AsyncMock(side_effect=startup)
        await self.host._ensure_pipelines_started()
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.udp.clients.clear()
            close = asyncio.create_task(self.host._maybe_stop_pipelines_if_idle())
            await asyncio.sleep(0)
            self.host.audio.stop.assert_not_awaited()
        finally:
            release.set()
        await asyncio.wait_for(close, 2)
        self.host.audio.stop.assert_awaited_once()
        self.assertIsNone(self.host._audio_start)

    async def test_reenable_audio_without_restarting_unchanged_stream(self):
        with patch.object(audio, "get_ffmpeg_exe", return_value="unused"):
            capture = audio.AudioStreamer(self.cfg.audio, AsyncMock(), AsyncMock())
        self.host.audio = capture
        capture._start_opus_encoder = AsyncMock()
        capture._probe_mix_format = Mock(return_value=None)
        capture._wasapi_loop = Mock()
        session = server.ClientSession(ws=AsyncMock(), remote_ip="127.0.0.1")
        enable = '{"type":"set_audio","enabled":true}'
        try:
            await self.host._handle_json_message(session, enable)
            self.assertTrue(capture.is_running)
            await self.udp._handle_ctrl_json(self.client, enable.encode())
            capture._start_opus_encoder.assert_awaited_once()
            await self.host.apply_audio_settings({"enabled": False})
            self.assertFalse(capture.is_running)
            await self.udp._handle_ctrl_json(self.client, enable.encode())
            self.assertTrue(capture.is_running)
            self.assertEqual(capture._start_opus_encoder.await_count, 2)
            self.video.restart.assert_not_awaited()
        finally:
            await capture.stop()

    async def test_audio_device_probe_and_thread_join_do_not_block_event_loop(self):
        loop_thread = threading.get_ident()
        workers = []
        with patch.object(audio, "get_ffmpeg_exe", return_value="unused"):
            capture = audio.AudioStreamer(audio.AudioConfig(codec="pcm"), AsyncMock(), AsyncMock())
        release = threading.Event()

        def probe():
            workers.append(threading.get_ident())
            return 48000, 2, 32, True

        def join(timeout):
            workers.append(threading.get_ident())
            release.set()
            real_join(timeout)

        capture._probe_mix_format = probe
        capture._wasapi_loop = lambda: release.wait(3)
        try:
            await capture.start()
            real_join = capture._capture_thread.join
            with patch.object(capture._capture_thread, "join", side_effect=join):
                await capture.stop()
        finally:
            release.set()
        self.assertEqual(len(workers), 2)
        self.assertNotIn(loop_thread, workers)

    async def test_refresh_keeps_cli_dns_and_gpu_probes_off_event_loop(self):
        loop_thread = threading.get_ident()
        threads = []

        def probe(value):
            def run(*args, **kwargs):
                threads.append(threading.get_ident())
                return value
            return run

        self.host.easytier.get_status.side_effect = probe(EasyTierStatus())
        ws = AsyncMock()
        session = server.ClientSession(ws=ws, remote_ip="127.0.0.1")
        with (
            patch.object(server, "list_monitors", return_value=[]),
            patch.object(server, "detect_gpu_info", side_effect=probe({})),
            patch.object(server, "get_network_info", side_effect=probe(NetworkInfo())),
        ):
            await self.host._handle_json_message(session, '{"type":"action","action":"refresh_network"}')
        self.assertEqual(len(threads), 3)
        self.assertNotIn(loop_thread, threads)
        self.assertEqual(json.loads(ws.send.call_args.args[0])["type"], "state")

    async def test_web_node_save_restarts_only_for_effective_changes(self):
        self.host.easytier.restart = AsyncMock()
        session = server.ClientSession(ws=AsyncMock(), remote_ip="127.0.0.1")
        peers = ", ".join(self.cfg.easytier.peers)
        self.cfg.easytier.dual_stack = False
        unchanged = json.dumps({"type": "set_easytier", "peers": "  " + peers, "enable_kcp": True,
                                "dual_stack": True, "local_dual_stack": True,
                                "shanghai_relay": True, "local_shanghai": True})
        with (
            patch.object(self.host, "_get_state_payload", return_value={}),
            patch.object(self.cfg, "save", wraps=self.cfg.save) as save,
        ):
            # no_tun mode sanitizes KCP back to False.
            await self.host._handle_json_message(session, unchanged)
            save.assert_not_called()
            self.host.easytier.restart.assert_not_awaited()
            changed = json.dumps({"type": "set_easytier", "peers": ["udp://example.test:11010"]})
            await asyncio.gather(*(self.host._handle_json_message(session, changed) for _ in range(2)))
            save.assert_called_once()
            self.host.easytier.restart.assert_awaited_once()
            self.assertEqual(self.cfg.easytier.peers, ["udp://example.test:11010"])
            self.assertFalse(self.cfg.easytier.dual_stack)
            self.assertFalse(self.cfg.easytier.shanghai_relay)
            self.assertTrue(await self.host._apply_easytier_settings({}, local_dual_stack=True))
            self.assertTrue(self.cfg.easytier.dual_stack)
            self.assertEqual(self.host.easytier.restart.await_count, 2)

    async def test_request_idr_is_limited_to_live_client_and_never_restarts(self):
        stale = UdpClient(self.client.addr, "replaced")
        request = b'{"type":"request_keyframe"}'
        with patch.object(self.video, "request_idr") as request_idr:
            await self.udp._handle_ctrl_json(stale, request)
            request_idr.assert_not_called()
            await self.udp._handle_ctrl_json(self.client, request)
            request_idr.assert_called_once()
        self.video.restart.assert_not_called()

    async def test_cancel_during_rate_update_keeps_runtime_in_sync(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def driver(vc):
            started.set()
            await finish.wait()
            self.assertTrue(self.host._pipeline_lock.locked())
            self.video.config = vc

        self.video.restart.side_effect = driver
        self.video.active_backend = "nvenc_d3d11"
        self.video._native = Mock(alive=True)
        task = asyncio.create_task(self.host.apply_video_settings({"bitrate_mbps": 12}, persist=False))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.host._last_runtime_meta["bitrate_mbps"], 12)
        self.host._stopping = True
        await self.host.apply_video_settings({"bitrate_mbps": 15}, persist=False)
        self.assertEqual(self.video.config.bitrate_mbps, 12)

    async def test_burst_of_ready_fragments_keeps_keyframe_chain_but_slow_socket_drops(self):
        self.udp.clients.clear()
        ws = AsyncMock(transport=None)
        session = server.ClientSession(ws=ws, remote_ip="127.0.0.1")
        self.host.clients[ws] = session
        for i in range(3):
            await self.host._on_video_frame(MediaSample(i == 0, i, b"video", b"box"), i)
        await asyncio.sleep(0)
        self.assertEqual(session.sent_frames, 3)
        self.assertFalse(session.needs_keyframe)
        session.sending_video = True
        await self.host._on_video_frame(MediaSample(False, 3, b"video", b"box"), 3)
        self.assertTrue(session.needs_keyframe)
        self.assertEqual(session.dropped_frames, 1)

    async def test_auth_uses_live_settings_and_no_stale_codec_info(self):
        await self.send_udp(bitrate_mbps=10, persist=False)
        self.video.init_info = StreamInitInfo("video", "avc1.640033", "", b"", 1280, 720, 90000, b"")
        self.udp.on_video_init(self.video.init_info, {})
        with (
            patch.object(server, "list_monitors", return_value=[]),
            patch.object(self.udp, "_send_json") as send,
        ):
            self.udp._send_auth_state(self.client.addr)
            self.assertEqual([call.args[1] for call in send.call_args_list], [S_AUTH_OK, S_VIDEO_CONFIG])
            self.assertEqual(set(send.call_args_list[0].args[2]), {"monitors", "video_config", "hot_bitrate"})
            self.assertFalse(send.call_args_list[0].args[2]["hot_bitrate"])
            self.host.easytier.get_status.assert_not_called()
            for call in send.call_args_list:
                self.assertEqual(call.args[2]["video_config"]["bitrate_mbps"], 10)
            await self.send_udp(codec="hevc")
            send.reset_mock()
            self.udp._send_auth_state(self.client.addr)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[1], S_AUTH_OK)
            self.assertEqual(send.call_args.args[2]["video_config"]["codec"], "hevc")


if __name__ == "__main__":
    unittest.main()
