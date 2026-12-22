"""WSS grants, media negotiation and fallback without a screen or any live peers."""
import asyncio
import hmac
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from config import AppConfig
from mobile_video import MobileVideo
from mp4_parser import StreamInitInfo, MediaSample
from tests import desktop_imports

with desktop_imports():
    import server
    import encoder


class MobileBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = AppConfig(pin="OfflineOnly012345", require_approval=False, unattended_enabled=True,
                             token_secret="a" * 64, port=8443)
        self.cfg.ensure_secrets()
        self.cfg.audio.enabled = False
        with (patch.object(server, "WindowsInputController"), patch.object(server, "EasyTierManager"),
              patch.object(server, "AudioStreamer"), patch.object(encoder, "get_ffmpeg_exe", return_value="unused")):
            self.host = server.PureViewServer(self.cfg, config_path=None)
        self.host._get_state_payload = AsyncMock(return_value={})
        self.enterContext(patch.object(server, "list_monitors", return_value=[]))
        self.host.audio.meta = {}
        self.udp = self.host.udp
        self.udp._raw_sock = Mock()
        self.udp._send = Mock()
        self.video = self.host.video
        self.video._running = True
        self.video.native_only = True
        self.video.restart = AsyncMock()
        self.video.request_idr = Mock()
        self.ws = MagicMock()
        self.addr = ("127.0.0.1", 22000)
        self.ws.remote_address = self.addr
        self.ws.request.path = "/ws"
        self.ws.recv = AsyncMock(return_value=json.dumps({"type": "auth", "pin": self.cfg.pin,
                                                         "mobile_video": 1, "audio": False}))
        self.ws.send = AsyncMock()
        self.ws.close = AsyncMock()
        self.sess = server.ClientSession(self.ws, self.addr[0])
        self.info = StreamInitInfo("video", "hvc1.1.6", "", b"", 3840, 2160, 1000, b"")
        self.mp4 = StreamInitInfo("video", "avc1.640033", "", b"", 1920, 1080, 1000, b"mp4")

    async def asyncTearDown(self):
        if self.host._abr_task is not None:
            self.host._abr_task.cancel()
            await asyncio.gather(self.host._abr_task, return_exceptions=True)

    def messages(self):
        return [json.loads(c.args[0]) for c in self.ws.send.await_args_list]

    def attach(self):
        self.host.clients[self.ws] = self.sess
        self.sess.mobile = MobileVideo(Mock())
        self.addCleanup(self.host._close_mobile, self.sess)
        return self.sess.mobile

    async def confirm(self, path):
        proof = bytes.fromhex(path.offer["proof"])
        def sign(data):
            return data + hmac.digest(proof, data, "sha256")
        hello = b"PV\x30" + path.id + bytes(16)
        self.udp.on_datagram(hello + bytes(32), self.addr)
        self.udp._send.assert_not_called()
        self.udp.on_datagram(sign(hello), self.addr)
        challenge = self.udp._send.call_args.args[1]
        confirm = sign(b"PV\x31" + challenge[3:-32])
        self.udp.on_datagram(confirm, self.addr)
        self.assertTrue(path.ready)
        self.assertEqual(self.udp.client_count, 0)
        await asyncio.sleep(0)

    async def test_offer_requires_grant_tls_and_opt_in(self):
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        await self.host._handle_ws(self.ws)
        self.assertEqual([r["type"] for r in self.messages()], ["auth_ok", "mobile_offer", "audio_meta"])
        self.assertFalse(self.host.clients)
        self.ws.send.reset_mock()
        self.ws.transport.get_extra_info.return_value = None
        await self.host._handle_ws(self.ws)
        self.assertNotIn("mobile_offer", [r["type"] for r in self.messages()])
        self.ws.send.reset_mock()
        self.ws.transport.get_extra_info.return_value = object()
        self.ws.recv.return_value = json.dumps({"type": "auth", "mobile_video": 1, "pin": "invalid"})
        await self.host._handle_ws(self.ws)
        self.assertEqual([r["type"] for r in self.messages()], ["auth_fail"])
        self.assertFalse(self.host._can_offer_mobile(self.sess, {}))
        self.udp.port += 1
        self.assertFalse(self.host._can_offer_mobile(self.sess, {"mobile_video": 1}))

    async def test_tls_mobile_avoids_browser_probes_even_on_video_fallback(self):
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.udp._raw_sock = None
        self.host._get_state_payload.return_value = {"pair_token": "browser-only"}
        for extra in ({"mobile_video": 1}, {"mobile_cursor": 1}, {}, {"mobile_video": 1, "mode": "mse"}):
            self.ws.send.reset_mock()
            self.host._get_state_payload.reset_mock()
            self.ws.recv.return_value = json.dumps({"type": "auth", "pin": self.cfg.pin, **extra})
            await self.host._handle_ws(self.ws)
            first = self.messages()[0]
            self.assertEqual(first["type"], "auth_ok")
            if extra and extra.get("mode") != "mse":
                self.host._get_state_payload.assert_not_awaited()
                self.assertEqual(set(first), {"type", "session_id", "monitors", "video_config", "hot_bitrate"})
            else:
                self.host._get_state_payload.assert_awaited_once()
                self.assertEqual(first["pair_token"], "browser-only")

    async def test_media_only_with_confirmed_address_and_stream(self):
        path = self.attach()
        self.video.init_info = self.info
        await self.host._on_video_init(self.info, {"hdr_detected": True})
        sample = MediaSample(True, 1000, b"\0\0\1\x65hello", b"", True)
        await self.host._on_video_frame(sample, 789)
        self.ws.send.assert_not_awaited()
        path._pacer.enqueue.assert_not_called()
        await self.confirm(path)
        # The session loop may also observe the same init info after startup.
        await self.host._send_stream(self.sess, self.info)
        msg, = self.messages()
        self.assertEqual((msg["type"], msg["codec_id"], msg["generation"]), ("mobile_init", 1, 1))
        self.assertTrue(msg["runtime"]["hdr_detected"])
        self.assertEqual(msg["runtime"]["viewer_count"], 1)
        self.assertTrue(msg["stream"]["annex_b"])
        await self.host._on_video_frame(sample, 789)
        path._pacer.enqueue.assert_called_once()
        self.assertNotIn(b"hello", path._pacer.enqueue.call_args.args[1][0])
        self.video.request_idr.assert_called_once()
        self.video.restart.assert_not_awaited()
        self.video.init_info = self.mp4
        await self.host._on_video_init(self.mp4, {})
        self.assertEqual(self.messages()[-1]["generation"], 2)
        await self.host._on_video_frame(MediaSample(True, 2000, b"\0\0\0\2\x65x", b"fragment"), 790)
        self.assertEqual(path._pacer.enqueue.call_count, 2)
        self.assertEqual(len(self.messages()), 2)

    async def test_repair_and_idle_counter_require_current_wss_and_current_stream(self):
        path = self.attach()
        self.video.init_info = self.info
        await self.host._on_video_init(self.info, {})
        await self.confirm(path)
        self.assertEqual(self.messages()[-1]["mobile_nack"], 1)
        sample = MediaSample(True, 1000, b"\0\0\1\x65hello", b"", True)
        await self.host._on_video_frame(sample, 10)
        ping = '{"type":"ping","t":2}'
        await self.host._handle_json_message(self.sess, ping, self.ws)
        self.assertEqual(self.messages()[-1]["mobile_last_id"], 1)
        nack = '{"type":"mobile_nack","id":1,"parts":[0]}'
        await self.host._handle_json_message(self.sess, nack, MagicMock())
        self.video.init_info = self.mp4
        await self.host._handle_json_message(self.sess, nack, self.ws)
        self.video.init_info = self.info
        with patch.object(self.host, "_account_revoked", return_value=True):
            await self.host._handle_json_message(self.sess, nack, self.ws)
        path._pacer.enqueue_retransmit.assert_not_called()
        await self.host._handle_json_message(self.sess, nack, self.ws)
        path._pacer.enqueue_retransmit.assert_called_once_with(self.addr, path._pacer.enqueue.call_args.args[1])
        self.host._close_mobile(self.sess)
        await self.host._handle_json_message(self.sess, ping, self.ws)
        self.assertNotIn("mobile_last_id", self.messages()[-1])

    async def test_desktop_and_mobile_convert_once_and_packetize_separately(self):
        path = self.attach()
        self.video.init_info = self.mp4
        await self.host._on_video_init(self.mp4, {})
        await self.confirm(path)
        await self.host._send_stream(self.sess, self.mp4)
        self.udp._transport = Mock()
        self.udp._pacer = Mock()
        addr = ("192.0.2.10", 8445)
        self.udp.clients[addr] = server.UdpClient(addr, "viewer")
        sample = MediaSample(True, 2000, b"\0\0\0\x06\x65hello", b"fragment")
        with patch.object(self.udp, "video_payload", wraps=self.udp.video_payload) as convert:
            await self.host._on_video_frame(sample, 790)
            convert.assert_called_once_with(sample)
        self.assertIn(b"hello", self.udp._pacer.enqueue.call_args.args[1][0])
        self.assertNotIn(b"hello", path._pacer.enqueue.call_args.args[1][0])

    async def test_single_mobile_keeps_native_path_and_fallback_reuses_authority(self):
        path = self.attach()
        self.video._running = False
        self.video.start = AsyncMock()
        await self.host._ensure_pipelines_started()
        self.assertTrue(self.video.native_only)
        self.video._running = True
        self.video.init_info = self.info
        raw = '{"type":"mobile_fallback"}'
        await self.host._handle_json_message(self.sess, raw, reply_ws=Mock())
        self.assertIs(self.sess.mobile, path)
        await self.host._handle_json_message(self.sess, raw, reply_ws=self.ws)
        self.video.restart.assert_awaited_once()
        self.assertFalse(self.video.native_only)
        self.assertIsNone(self.sess.mobile)
        self.video.init_info = self.mp4
        await self.host._on_video_init(self.mp4, {})
        await self.host._fallback_mobile(self.sess, path)
        self.assertEqual([r["type"] for r in self.messages()], ["mobile_wss", "video_init"])
        self.assertIs(self.host.clients[self.ws], self.sess)

    async def test_native_fallback_keeps_encoder_and_delivers_annex_b_over_wss(self):
        path = self.attach()
        self.sess.mobile_annex_b = True
        self.video.init_info = self.info
        await self.host._on_video_init(self.info, {})
        await self.confirm(path)
        self.ws.transport.get_write_buffer_size.return_value = 0
        self.video.request_idr.reset_mock()
        await self.host._fallback_mobile(self.sess, path)
        self.video.restart.assert_not_awaited()
        self.video.request_idr.assert_called_once()
        self.assertTrue(self.video.native_only)
        init, fallback, stream = self.messages()
        self.assertEqual([init["type"], fallback["type"], stream["type"]],
                         ["mobile_init", "mobile_wss", "video_init"])
        self.assertEqual(stream["stream"], init["stream"])
        self.assertNotIn("generation", stream)
        data = b"\0\0\1\x40\1sample"
        await self.host._on_video_frame(MediaSample(False, 2123, data, b"", True), 123)
        self.assertEqual(len(self.messages()), 3)
        await self.host._on_video_frame(MediaSample(True, 2124, data, b"", True), 124)
        await asyncio.sleep(0)
        packet = self.ws.send.await_args.args[0]
        self.assertEqual(packet[:2], b"\1\1")
        self.assertEqual(packet[18:], data)
        self.assertEqual(self.sess.sent_frames, 1)
        self.assertEqual(self.udp.client_count, 0)
        self.assertIsNone(self.host._abr_task)

    async def test_wss_recovers_after_pressure_without_restarting_or_sending_broken_deltas(self):
        self.host.clients[self.ws] = self.sess
        self.sess.mobile_annex_b = True
        self.video.init_info = self.info
        await self.host._on_video_init(self.info, {})
        self.ws.send.reset_mock()
        self.video.request_idr.reset_mock()
        data = b"\0\0\1\x40\1data"
        frame = MediaSample(False, 200, data, b"", True)
        self.sess.needs_keyframe = False
        self.ws.transport.get_write_buffer_size.return_value = 200000
        await self.host._on_video_frame(frame, 1)
        self.assertTrue(self.sess.needs_keyframe)
        self.video.request_idr.assert_not_called()
        self.ws.transport.get_write_buffer_size.return_value = 0
        for i in range(2, 8):
            await self.host._on_video_frame(frame, i)
        await self.host._handle_json_message(self.sess, '{"type":"request_keyframe"}', self.ws)
        self.video.request_idr.assert_called_once()
        self.ws.send.assert_not_awaited()
        await self.host._on_video_frame(MediaSample(True, 201, data, b"", True), 8)
        await self.host._on_video_frame(frame, 9)
        await asyncio.sleep(0)
        self.assertEqual(self.sess.sent_frames, 2)
        self.assertFalse(self.sess.needs_keyframe)
        self.video.restart.assert_not_awaited()

    async def test_native_wss_requires_negotiation_and_honors_viewer_count(self):
        self.host.clients[self.ws] = self.sess
        self.video.init_info = self.info
        self.video._native = Mock(alive=True)
        self.video.active_backend = "nvenc_d3d11"
        await self.host._on_video_init(self.info, {})
        self.assertIsNone(self.sess.last_init)
        raw = '{"type":"set_video","mobile_auto":true,"bitrate_mbps":9,"fps":15}'
        await self.host._handle_json_message(self.sess, raw, self.ws)
        self.sess.mobile_annex_b = True
        await self.host._send_stream(self.sess, self.info)
        peer = Mock()
        self.host.clients[peer] = server.ClientSession(peer, "127.0.0.1")
        await self.host._handle_json_message(self.sess, raw, self.ws)
        self.video.restart.assert_not_awaited()
        self.host.clients.pop(peer)
        saved = self.cfg.video.bitrate_mbps
        await self.host._handle_json_message(self.sess, raw, self.ws)
        config = self.video.restart.await_args.args[0]
        self.assertEqual(config.bitrate_mbps, 9)
        self.assertEqual(config.fps, self.cfg.video.fps)
        self.assertEqual(self.cfg.video.bitrate_mbps, saved)

    async def test_only_authenticated_mobile_wss_can_opt_into_native_frames(self):
        self.udp._raw_sock = None
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.video.init_info = self.info
        self.udp.on_video_init(self.info, {})
        for tls, flag, mode in [(True, True, "webcodecs"), (True, False, "webcodecs"),
                                (False, True, "webcodecs"), (True, True, "mse")]:
            self.video.native_only = True
            self.ws.transport.get_extra_info.return_value = object() if tls else None
            self.ws.recv.return_value = json.dumps({"type": "auth", "pin": self.cfg.pin,
                                                    "mobile_video": 1, "mobile_annex_b": flag,
                                                    "audio": False, "mode": mode})
            self.ws.send.reset_mock()
            await self.host._handle_ws(self.ws)
            native = tls and flag and mode == "webcodecs"
            self.assertEqual(self.video.native_only, native)
            self.assertEqual(any(r["type"] == "video_init" for r in self.messages()), native)

    async def test_restore_phone_hdr_only_for_current_solo_hdr_display(self):
        self.host.clients[self.ws] = self.sess
        self.sess.mobile_annex_b = True
        self.video.init_info = self.info
        self.video.config.monitor_index = 0
        meta = {"monitor": {"index": 0}, "hdr_detected": True}
        await self.host._on_video_init(self.info, meta)
        self.assertTrue(self.messages()[0]["runtime"]["mobile_hdr_restore"])
        patch = dict(type="set_video", persist=False, mobile_preset=True, restore_hdr_monitor=0)
        for candidate in (1, False, -1, "0"):
            await self.host.apply_video_settings(dict(patch, restore_hdr_monitor=candidate), mobile_preset=self.sess)
        meta["hdr_detected"] = False
        await self.host.apply_video_settings(patch, mobile_preset=self.sess)
        meta["hdr_detected"] = True
        self.host.clients["peer"] = server.ClientSession(Mock(), "127.0.0.1")
        await self.host.apply_video_settings(patch, mobile_preset=self.sess)
        self.host.clients.pop("peer")
        self.video.restart.assert_not_awaited()
        await self.host.apply_video_settings(patch, mobile_preset=self.sess)
        self.assertEqual(self.video.restart.await_args.args[0].hdr_mode, "sdr")
        self.assertEqual(self.cfg.video.hdr_mode, "off")

    async def test_existing_mp4_no_restart_on_timeout(self):
        path = self.attach()
        self.video.init_info = self.mp4
        await self.host._fallback_mobile(self.sess, path)
        self.assertEqual([r["type"] for r in self.messages()], ["mobile_wss", "video_init"])
        self.video.restart.assert_not_awaited()

    async def test_revoked_session_cannot_restart_pipeline(self):
        path = self.attach()
        self.host.clients.clear()
        await self.host._fallback_mobile(self.sess, path)
        self.ws.send.assert_not_awaited()
        self.video.restart.assert_not_awaited()

    async def test_mobile_auto_is_temporary_bitrate_only_and_rechecks_viewers(self):
        path = self.attach()
        await self.confirm(path)
        self.video._native = Mock(alive=True)
        self.video.active_backend = "hdr_gpu"
        raw = '{"type":"set_video","bitrate_mbps":17,"mobile_auto":true,"width":400,"persist":true}'
        saved = self.cfg.video.bitrate_mbps
        peer = Mock()
        self.host.clients[peer] = server.ClientSession(peer, "127.0.0.1")
        await self.host._handle_json_message(self.sess, raw, self.ws)
        self.video.restart.assert_not_awaited()
        self.host.clients.pop(peer)
        await self.host._handle_json_message(self.sess, raw, self.ws)
        vc = self.video.restart.await_args.args[0]
        self.assertEqual(vc.bitrate_mbps, 17)
        self.assertEqual(vc.width, self.cfg.video.width)
        self.assertEqual(self.cfg.video.bitrate_mbps, saved)

    def test_pointer_normalizes_active_monitor_not_primary_or_stream_size(self):
        from cursor_win import _monitor_cursor
        mon = Mock(x=-1920, y=540, width=1920, height=1080)
        self.assertEqual(_monitor_cursor(mon, -1920, 540, True, False), (0., 0., False))
        self.assertEqual(_monitor_cursor(mon, -1, 1619, True, True), (1., 1., True))
        self.assertEqual(_monitor_cursor(mon, -1, 1619, False, True), (1., 1., False))
        self.assertEqual(_monitor_cursor(mon, 1230, 100, True, True), (1., 0., False))
        self.assertIsNone(_monitor_cursor(None, 1, 2, True, True))

    async def test_pointer_changes_only_with_backpressure_and_revocation(self):
        self.host.clients[self.ws] = self.sess
        self.ws.transport.get_write_buffer_size.side_effect = [0, 0, 80000, 0, 0]
        first, second = (0.1, 1., False), (0.6, 0.2, True)
        with (patch.object(server, "mobile_cursor", side_effect=[first, first, second, None]),
              patch.object(self.host, "_account_revoked", side_effect=[False]*5+[True]),
              patch.object(server.asyncio, "sleep", new=AsyncMock())):
            await self.host._phone_pointer(self.sess)
        self.assertEqual(self.messages(), [
            {"type": "mobile_cursor", "x": .1, "y": 1., "embedded": False},
            {"type": "mobile_cursor", "x": .6, "y": .2, "embedded": True}])

    async def test_pointer_subscription_requires_auth_tls_and_survives_wss_video(self):
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.udp._raw_sock = None
        self.ws.transport.get_write_buffer_size.return_value = 0
        async def frames():
            await asyncio.sleep(0)
            if False:
                yield b""
        self.ws.__aiter__.side_effect = frames
        for tls, pin, requested, allowed in [(True, "bad", 1, False), (False, self.cfg.pin, 1, False),
                                             (True, self.cfg.pin, 0, False), (True, self.cfg.pin, 1, True)]:
            self.ws.send.reset_mock()
            self.ws.transport.get_extra_info.return_value = object() if tls else None
            self.ws.recv.return_value = json.dumps({"type": "auth", "pin": pin, "mobile_video": 1,
                                                    "mobile_cursor": requested, "audio": False})
            with patch.object(server, "mobile_cursor", return_value=(0.2, 0.5, False)) as sample:
                await self.host._handle_ws(self.ws)
                self.assertEqual(sample.called, allowed)
                types = [m["type"] for m in self.messages()]
                self.assertEqual("mobile_cursor" in types, allowed)
                if allowed:
                    self.assertLess(types.index("auth_ok"), types.index("mobile_cursor"))
                    self.host._ensure_pipelines_started.assert_awaited_with(single_cursor=True)
                self.assertFalse(any(t.get_name() == "mobile-pointer" for t in asyncio.all_tasks()))
