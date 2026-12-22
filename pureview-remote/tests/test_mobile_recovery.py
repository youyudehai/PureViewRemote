"""WSS → UDP handover using a real MobileVideo, offline sockets and a fake pacer."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from mp4_parser import MediaSample
from tests.test_mobile_bridge import MobileBridgeFixture, server


class MobileRecoveryTests(MobileBridgeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(server, "_UdpPacer", side_effect=Mock))
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.addCleanup(self.host._close_mobile, self.sess)

    async def begin(self):
        self.prepare_phone_wss()
        self.sess.last_init = None
        self.sess.mobile_recovery = True
        await self.host._on_video_init(self.info, {})
        self.video.request_idr.reset_mock()

    async def command(self, kind, ident=None, *, sess=None, channel=None):
        sess = sess or self.sess
        msg = json.dumps({"type": "mobile_" + kind, "id": ident})
        await self.host._handle_json_message(sess, msg, channel or sess.ws)

    async def trial(self):
        await self.command("retry")
        trial = self.sess.trial
        self.assertIsNotNone(trial)
        self.assertIsNone(self.sess.mobile)
        self.udp._send.reset_mock()
        await self.confirm(trial)
        return trial

    def signals(self):
        return [json.loads(c.args[0]) for c in self.ws.send.await_args_list if isinstance(c.args[0], str)]

    async def test_only_negotiated_mobile_session_can_request_a_new_path(self):
        self.video.init_info = self.info
        self.udp.on_video_init(self.info, {})
        for opt_in, annex_b, expected in [(1, True, True), (0, True, False), (1, False, False)]:
            self.ws.send.reset_mock()
            self.ws.recv.return_value = json.dumps(dict(type="auth", pin=self.cfg.pin, mobile_video=1,
                                                       mobile_annex_b=annex_b, mobile_recovery=opt_in))
            self.ws.__aiter__.return_value = ['{"type":"mobile_fallback"}', '{"type":"mobile_retry"}']
            await self.host._handle_ws(self.ws)
            sent = [msg["type"] for msg in self.signals()]
            self.assertIn("mobile_offer", sent)
            self.assertIn("mobile_wss", sent)
            self.assertEqual("mobile_retry_offer" in sent, expected)
            self.assertFalse(self.host.clients)

    async def test_wss_feeds_decoder_until_confirmed_udp_key_and_promotion(self):
        await self.begin()
        path = await self.trial()
        init, offer = self.signals()
        self.assertEqual(init["mobile_recovery"], 1)
        self.assertEqual(offer["type"], "mobile_retry_offer")
        self.assertEqual(offer["generation"], init["stream"]["stream_gen"])
        self.assertEqual(offer["codec_id"], init["codec_id"])
        self.assertEqual(offer["id"], path.id.hex())
        await self.phone_frame(1)
        self.assertEqual(path.last_id, 0)
        await self.phone_frame(2, key=True)
        await self.phone_frame(3)
        self.assertEqual((path.last_id, self.sess.sent_frames), (2, 2))
        self.assertEqual(path._pacer.enqueue.call_count, 2)
        await self.command("promote", path.id.hex())
        self.assertIs(self.sess.mobile, path)
        self.assertIsNone(self.sess.trial)
        self.assertIsNone(self.sess.trial_timer)
        self.assertEqual(self.sess.last_acked_seq, 2)
        await self.phone_frame(4)
        self.assertEqual((path.last_id, self.sess.sent_frames), (3, 2))
        await self.command("promote", path.id.hex())
        await self.command("cancel", path.id.hex())
        self.assertTrue(path.ready)
        self.assertEqual(len(self.signals()), 2)
        await self.command("fallback")
        self.assertFalse(path.ready)
        self.assertIsNone(self.sess.mobile)
        await self.phone_frame(5, key=True)
        self.assertEqual(self.sess.last_sent_seq, 3)
        self.assertEqual(self.signals()[-1]["type"], "video_init")
        self.video.restart.assert_not_awaited()

    async def test_control_socket_other_session_and_unproven_path_cannot_promote(self):
        await self.begin()
        peer = server.ClientSession(MagicMock(), "127.0.0.1", mobile_annex_b=True, mobile_recovery=True,
                                    last_init=self.info)
        peer.ws.send = AsyncMock()
        self.host.clients[peer.ws] = peer
        self.addCleanup(self.host._close_mobile, peer)
        await self.command("retry", channel=peer.ws)
        self.assertIsNone(self.sess.trial)
        await self.command("retry")
        path = self.sess.trial
        await self.command("promote", path.id.hex())
        self.assertIsNone(self.sess.mobile)
        self.assertEqual(self.signals()[-1]["type"], "mobile_abort")
        await self.confirm(path)
        await self.command("promote", path.id.hex())
        self.assertIsNone(self.sess.mobile)
        await self.phone_frame(1, key=True)
        await self.command("retry", sess=peer)
        await self.command("promote", path.id.hex(), sess=peer)
        await self.command("promote", path.id.hex(), channel=peer.ws)
        await self.command("cancel", path.id.hex(), channel=peer.ws)
        self.assertIsNone(peer.mobile)
        self.assertIsNone(self.sess.mobile)
        self.assertIs(self.sess.trial, path)
        self.assertTrue(path.ready)

    async def test_cancel_rate_limit_and_stale_timeout_leave_next_trial_untouched(self):
        await self.begin()
        first = await self.trial()
        await self.command("cancel", first.id.hex())
        self.assertFalse(first.ready)
        await self.command("retry")
        self.assertIsNone(self.sess.trial)
        self.sess.retry_after = 0
        second = await self.trial()
        self.host._end_trial(self.sess, first)
        await self.command("cancel", first.id.hex())
        await self.command("promote", first.id.hex())
        self.assertEqual(self.signals()[-1], {"type": "mobile_abort", "id": first.id.hex()})
        self.assertIs(self.sess.trial, second)
        self.assertTrue(second.ready)

    async def test_handshake_and_first_video_have_separate_timeouts(self):
        await self.begin()
        loop = asyncio.get_running_loop()
        with patch.object(loop, "call_later", wraps=loop.call_later) as timer:
            path = await self.trial()
            timer.assert_called_once_with(5, self.host._end_trial, self.sess, path)
            initial = self.sess.trial_timer
            await self.phone_frame(1, key=True)
            self.assertTrue(initial.cancelled())
            timer.assert_called_with(.75, self.host._end_trial, self.sess, path)
            _, expire, *args = timer.call_args.args
        expire(*args)
        self.assertIsNone(self.sess.trial)
        self.assertFalse(path.ready)
        await self.command("promote", path.id.hex())
        self.assertEqual(self.signals()[-1]["type"], "mobile_abort")
        await self.phone_frame(2)
        self.assertEqual(self.sess.sent_frames, 2)

    async def test_duplicate_traffic_is_bounded_by_frames_and_bytes(self):
        await self.begin()
        path = await self.trial()
        for i in range(1, 34):
            await self.phone_frame(i, key=i == 1)
            self.phone_ack(i)
        self.assertEqual(path.last_id, 32)
        self.assertFalse(path.ready)
        self.assertIsNone(self.sess.trial)
        self.sess.retry_after = 0
        second = await self.trial()
        await self.phone_frame(34, key=True)
        self.sess.trial_bytes = 2 * 1024 * 1024 - 1
        await self.phone_frame(35)
        self.assertFalse(second.ready)
        self.assertEqual(second.last_id, 1)
        self.assertEqual(self.sess.sent_frames, 35)

    async def test_stream_change_cancels_trial_and_preserves_annex_b_in_mp4_pipeline(self):
        await self.begin()
        path = await self.trial()
        self.video.init_info = self.mp4
        await self.host._on_video_init(self.mp4, {})
        self.assertFalse(path.ready)
        self.assertIsNone(self.sess.trial)
        msg = self.signals()[-1]
        self.assertEqual(msg["generation"], 2)
        self.assertTrue(msg["stream"]["annex_b"])
        sample = MediaSample(True, 100, b"\0\0\0\2\x65x", b"fragment")
        await self.host._on_video_frame(sample, 1)
        await asyncio.sleep(0)
        sent = self.ws.send.await_args.args[0]
        self.assertEqual(sent[18:], self.udp.video_payload(sample))
        self.assertNotEqual(sent[18:], sample.sample_data)

    async def test_revoked_account_loses_trial_without_another_datagram(self):
        await self.begin()
        path = await self.trial()
        await self.phone_frame(1, key=True)
        self.sess.grant = server.AuthGrant("account", self.cfg.device_id, "revoked", b"", b"")
        await self.command("promote", path.id.hex())
        await self.phone_frame(2)
        self.assertIsNone(self.sess.mobile)
        self.assertFalse(path.ready)
        self.assertEqual(path.last_id, 1)
        self.assertEqual(self.sess.sent_frames, 1)
