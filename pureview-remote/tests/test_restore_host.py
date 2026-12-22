"""Native startup quality is transient, generation-bound and single-viewer only."""
import asyncio
from dataclasses import replace
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import encoder
from config import AppConfig, VideoConfig
from mp4_parser import StreamInitInfo
from udp_proto import S_AUTH_OK, S_VIDEO_CONFIG
from udp_server import UdpClient
from tests import desktop_imports

with desktop_imports():
    import server


class RestoreHostTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cfg = AppConfig(video=VideoConfig(codec="h264", bitrate_mbps=15))
        with (patch.object(server, "WindowsInputController"), patch.object(server, "AudioStreamer"),
              patch.object(server, "EasyTierManager"), patch.object(encoder, "get_ffmpeg_exe", return_value="unused")):
            self.host = server.PureViewServer(cfg, config_path=None)
        self.video = self.host.video
        self.video.config.hdr_mode = "sdr"
        self.video._running = True
        self.video.init_info = StreamInitInfo("video", "avc1", "", b"", 3840, 2160, 90000, b"")
        self.udp = self.host.udp
        self.udp._stream_gen = 7
        self.client = UdpClient(("127.0.0.1", 20), "native", grant=Mock(policy="approval"))
        self.udp.clients[self.client.addr] = self.client
        with (patch.object(server, "list_monitors", return_value=[Mock(), Mock()]),
              patch.object(self.udp, "_send_json") as send):
            self.udp._send_auth_state(self.client.addr)
        self.assertEqual([call.args[1] for call in send.call_args_list], [S_AUTH_OK, S_VIDEO_CONFIG])
        self.assertEqual(set(send.call_args_list[0].args[2]), {"monitors", "video_config", "hot_bitrate"})
        self.assertIs(send.call_args_list[1].args[2]["quality_restore"], True)
        self.assertIs(send.call_args_list[1].args[2]["hdr_restore"], True)

        async def restart(vc):
            self.assertTrue(self.host._pipeline_lock.locked())
            self.video.config = vc
        self.video.restart = AsyncMock(side_effect=restart)

    async def restore(self, seq, **patch):
        request = dict(type="set_video", restore_gen=7, persist=False, bitrate_mbps=30)
        request.update(patch)
        await self.udp._handle_ctrl_json(self.client, json.dumps(request).encode(), seq)

    async def test_metadata_replay_is_current_and_does_not_restart_or_force_idr(self):
        with (patch.object(self.udp, "_broadcast_json") as broadcast,
              patch.object(self.udp, "_send_json") as reply,
              patch.object(self.video, "request_idr") as idr):
            self.udp.on_video_init(self.video.init_info, {})
            initial = broadcast.call_args.args[1]
            self.video.config.bitrate_mbps = 32
            self.udp.notify_video_settings(dict(type="config_updated", video_config=dict(bitrate_mbps=32)))
            updated = broadcast.call_args.args[1]
            await self.udp._handle_ctrl_json(self.client, b'{"type":"get_video_config"}', 4)
            addr, kind, meta = reply.call_args.args
        self.assertEqual((addr, kind), (self.client.addr, S_VIDEO_CONFIG))
        self.assertLess(initial["video_revision"], updated["video_revision"])
        self.assertEqual(updated["video_revision"], meta["video_revision"])
        self.assertEqual(updated["stream_gen"], meta["stream_gen"])
        self.assertEqual(meta["video_config"]["bitrate_mbps"], 32)
        idr.assert_not_called()
        self.video.restart.assert_not_awaited()

    async def test_office_single_restart_and_no_profile_write_or_hdr_change(self):
        saved = replace(self.host.config.video)
        profile = dict(width=0, height=0, codec="hevc", preset="hq", chroma="420",
                       fps=60, monitor_index=0, draw_mouse=False)
        with patch.object(server, "list_monitors", side_effect=AssertionError("redundant display scan")):
            await self.restore(1, **profile)
            await self.restore(1, bitrate_mbps=32)
            await self.restore(2, **profile)
        self.assertEqual(self.video.config, replace(saved, **profile, bitrate_mbps=30, hdr_mode="sdr"))
        self.video.restart.assert_awaited_once()
        self.assertEqual(self.host.config.video, saved)

    async def test_change_to_valid_output_resets_previous_displays_hdr_conversion(self):
        await self.restore(1, monitor_index=1, width=1920, height=1080)
        self.assertEqual(self.video.config.monitor_index, 1)
        self.assertEqual(self.video.config.hdr_mode, "off")
        self.assertEqual(self.host.config.video.monitor_index, 0)

    async def test_hdr_restore_requires_current_live_hdr_display_and_remains_temporary(self):
        self.video.config.hdr_mode = "off"
        runtime = dict(monitor={"index": 0}, hdr_detected=True, hdr_fallback=False)
        for seq, bad in enumerate((dict(monitor={"index": 1}), dict(hdr_fallback=True),
                                   dict(hdr_detected=False), dict(monitor={})), 1):
            self.host._last_runtime_meta = dict(runtime, **bad)
            await self.restore(seq, hdr_mode="sdr")
        self.host._last_runtime_meta = runtime
        await self.restore(5, hdr_mode="software", monitor_index=1)
        self.video.restart.assert_not_awaited()
        await self.restore(6, hdr_mode="sdr", monitor_index=0)
        self.video.restart.assert_awaited_once()
        self.assertEqual(self.video.config.hdr_mode, "sdr")
        self.assertEqual(self.host.config.video.hdr_mode, "off")

    async def test_reject_invalid_patch_as_a_unit_and_non_udp_replay(self):
        for seq, invalid in enumerate((
                dict(restore_gen=6), dict(restore_gen=7.), dict(restore_gen=True), dict(persist=True),
                dict(hdr_mode="off"), dict(capture_backend="gdigrab"), dict(gop_seconds=5),
                dict(monitor_index=2), dict(monitor_index=-1), dict(monitor_index=False),
                dict(width=1280), dict(width=1921, height=1080), dict(width=0, height=1080),
                dict(width=999999, height=1080), dict(width=2, height=2),
                dict(fps=300), dict(bitrate_mbps=True), dict(bitrate_mbps=121), dict(chroma="422"),
                dict(draw_mouse=1), dict(preset="bad"), dict(codec="av1", chroma="444"),
                dict(codec=["hevc"])), 1):
            await self.restore(seq, **invalid)
        await self.restore(None)
        await self.host.apply_video_settings({"restore_gen": 7, "bitrate_mbps": 18})
        self.video.restart.assert_not_awaited()
        self.assertEqual(self.video.config.bitrate_mbps, 15)

    async def test_queued_restore_rechecks_session_generation_and_viewer_count(self):
        for seq, change in enumerate(("udp", "web", "replace", "generation", "revoked", "no_stream"), 1):
            with (self.subTest(change=change), patch.dict(self.udp.clients), patch.dict(self.host.clients),
                  patch.object(self.host, "_account_revoked", return_value=False) as revoked):
                self.udp._stream_gen = 7
                async with self.host._pipeline_lock:
                    task = asyncio.create_task(self.restore(seq))
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    if change == "udp":
                        addr = ("127.0.0.1", 21)
                        self.udp.clients[addr] = UdpClient(addr, "another")
                    elif change == "web":
                        self.host.clients[Mock()] = Mock()
                    elif change == "replace":
                        self.udp.clients[self.client.addr] = UdpClient(self.client.addr, "replacement")
                    elif change == "generation":
                        self.udp._stream_gen = 8
                    elif change == "revoked":
                        revoked.return_value = True
                    else:
                        self.video.init_info = None
                await task
        self.video.restart.assert_not_awaited()

    async def test_delayed_profile_never_overwrites_newer_manual_fps_only_edit(self):
        async with self.host._pipeline_lock:
            first = asyncio.create_task(self.restore(1, codec="hevc", fps=60))
            await asyncio.sleep(0)
            manual = asyncio.create_task(self.udp._handle_ctrl_json(
                self.client, b'{"type":"set_video","fps":30,"persist":false}', 3))
            await asyncio.sleep(0)
        await asyncio.gather(first, manual)
        await self.restore(2, codec="hevc", fps=60)
        self.assertEqual((self.video.config.fps, self.video.config.codec), (30, "h264"))
        self.assertEqual(self.video.config.bitrate_mbps, 15)
        self.video.restart.assert_awaited_once()
