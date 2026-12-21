"""Direct viewer feedback through the real host path and a simulated NVENC pipe."""
import asyncio
import json
import os
import struct
import sys
import unittest
from unittest.mock import Mock, patch

import encoder
import native_encode
from config import AppConfig, VideoConfig
from mp4_parser import StreamInitInfo
from tests.test_native_encode import process
from udp_proto import C_PING, MAGIC, S_PONG
from udp_server import UdpClient

with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
    import server


class DirectHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cfg = AppConfig(video=VideoConfig(codec="hevc", bitrate_mbps=30))
        cfg.audio.enabled = False
        with (patch.object(server, "WindowsInputController"), patch.object(server, "AudioStreamer"),
              patch.object(server, "EasyTierManager"), patch.object(encoder, "get_ffmpeg_exe", return_value="unused")):
            self.host = server.PureViewServer(cfg, config_path=None)
        self.addCleanup(self.host._cancel_direct_timer)
        self.video = self.host.video
        self.video._running = True
        self.video.active_backend = "hdr_gpu"
        self.proc = process()
        self.proc.stdin.write.side_effect = self.proc.stderr.feed_data
        self.native = self.video._native = native_encode.NativeSession(self.proc)
        self.addAsyncCleanup(self.native.close)
        self.udp = self.host.udp
        self.client = UdpClient(("127.0.0.1", 1), "test")
        self.udp.clients[self.client.addr] = self.client
        self.udp._stream_gen = 8

    async def feedback(self, seq, rate, **kw):
        msg = {"type": "direct_quality", "stream_gen": 8, "base": 30, "mbps": rate, **kw}
        await self.udp._handle_ctrl_json(self.client, json.dumps(msg).encode(), seq)

    def pong(self):
        with patch.object(self.udp, "_send") as send:
            self.udp.on_datagram(MAGIC + struct.pack(">BQ", C_PING, 27), self.client.addr)
            data = send.call_args.args[1]
            self.assertEqual(data[2], S_PONG)
            return struct.unpack(">QHH", data[3:])[2]

    async def test_temporary_rate_does_not_change_profile_or_reprogram_on_heartbeat(self):
        info = StreamInitInfo("video", "hvc1", "", b"", 3840, 2160, 90000, b"")
        self.assertIs(self.udp._stream_metadata(info, {})["direct_quality"], True)
        await self.feedback(1, 46, persist=True, codec="h264")
        self.assertEqual(self.pong(), 46)
        old = self.host._direct_timer
        await self.feedback(2, 46)
        self.assertTrue(old.cancelled())
        await self.host._expire_direct_rate(old)
        self.assertEqual(self.video.config, self.host.config.video)
        self.assertEqual(self.video.config.bitrate_mbps, 30)
        self.proc.stdin.write.assert_called_once_with(b"rate 46\n")
        await self.feedback(3, 10)
        self.assertEqual(self.pong(), 10)
        await self.feedback(4, 30)
        self.assertIsNone(self.host._direct_timer)
        self.assertEqual(self.pong(), 30)
        self.assertIs(self.video._native, self.native)

    async def test_expiry_and_second_viewer_restore_base(self):
        with patch.object(server, "_DIRECT_LEASE_SECONDS", 0.02):
            await self.feedback(1, 42)
            async with asyncio.timeout(1):
                while self.pong() != 30:
                    await asyncio.sleep(.005)
        await self.feedback(2, 44)
        other = UdpClient(("127.0.0.1", 2), "second")
        self.udp.clients[other.addr] = other
        await self.host._ensure_pipelines_started()
        self.assertEqual(self.pong(), 30)
        await self.feedback(3, 44)
        self.assertEqual(self.pong(), 30)
        self.assertIsNone(self.host._direct_timer)

    async def test_stale_malformed_busy_revoked_and_non_native_are_ignored(self):
        for seq, bad in enumerate((dict(base=29), dict(stream_gen=7), dict(stream_gen=8.0), dict(base=30.0),
                                   dict(mbps=50.0), dict(mbps=9), dict(mbps=51)), 1):
            await self.feedback(seq, 40, **bad)
        await self.feedback(6, 45)
        async with self.host._pipeline_lock:
            await asyncio.wait_for(self.feedback(8, 44), .5)
        self.client.grant = Mock()
        with patch.object(self.host, "_account_revoked", return_value=True):
            await self.feedback(9, 44)
        self.client.grant = None
        self.video.active_backend = "ddagrab"
        await self.feedback(10, 45)
        self.proc.stdin.write.assert_not_called()
        self.assertIsNone(self.host._direct_timer)

    async def test_manual_edit_supersedes_delayed_feedback_even_on_same_rate(self):
        await self.feedback(1, 42)
        await self.udp._handle_ctrl_json(self.client, b'{"type":"set_video","bitrate_mbps":30}', 3)
        await self.feedback(2, 44)
        self.assertEqual(self.pong(), 30)
        self.assertIsNone(self.host._direct_timer)
        await self.feedback(4, 45)
        await self.udp._handle_ctrl_json(self.client, b'{"type":"set_video","bitrate_mbps":26}', 5)
        self.assertEqual(self.video.config.bitrate_mbps, 26)
        self.assertEqual(self.pong(), 26)
        self.assertIsNone(self.host._direct_timer)

    async def test_driver_refusal_restores_once_without_fallback_or_more_probes(self):
        await self.feedback(1, 42)
        self.proc.stdin.write.side_effect = lambda data: self.proc.stderr.feed_data(
            b"rate_failed 45\n" if data == b"rate 45\n" else data)
        await asyncio.wait_for(self.feedback(2, 45), .5)
        await self.feedback(3, 40)
        self.assertEqual(self.proc.stdin.write.call_count, 3)
        self.assertEqual(self.pong(), 30)
        self.assertIs(self.video._native, self.native)
        self.assertFalse(self.video._native_failed)
        await self.udp._handle_ctrl_json(self.client, b'{"type":"set_video","bitrate_mbps":28}', 4)
        self.assertEqual(self.pong(), 28)

    async def test_timeout_resets_driver_even_when_missing_ack_could_hide_a_change(self):
        self.proc.stdin.write.side_effect = lambda data: (
            self.proc.stderr.feed_data(data) if data == b"rate 30\n" else None)
        with patch.object(native_encode, "_RATE_TIMEOUT", .05):
            await self.feedback(1, 42)
        await self.feedback(2, 38)
        self.assertEqual([c.args[0] for c in self.proc.stdin.write.call_args_list], [b"rate 42\n", b"rate 30\n"])
        self.assertEqual(self.pong(), 30)
        self.assertFalse(self.video._native_failed)
        self.assertIsNone(self.host._direct_timer)
