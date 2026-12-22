"""Bounded WSS comparisons inside an authenticated mobile UDP session."""
import asyncio
import json
import struct
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from mp4_parser import MediaSample
from tests.test_mobile_bridge import MobileBridgeFixture, server


class MobileCompareTests(MobileBridgeFixture):
    async def asyncSetUp(self):
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.sess.mobile_annex_b = self.sess.mobile_recovery = self.sess.mobile_compare = True
        self.ws.transport.get_write_buffer_size.return_value = 0
        self.path = self.attach()
        self.video.init_info = self.info
        await self.host._on_video_init(self.info, {})
        await self.confirm(self.path)
        await self.phone_frame(1, key=True)
        self.video.request_idr.reset_mock()

    async def command(self, action, trial=None, *, generation=1, socket=None, owner=None):
        owner = owner or self.sess
        msg = {"type": "mobile_" + action, "generation": generation}
        if trial is not None:
            msg["id"] = trial.ident
        await self.host._handle_json_message(owner, json.dumps(msg), reply_ws=socket or owner.ws)

    def signals(self):
        return [json.loads(c.args[0]) for c in self.ws.send.await_args_list if isinstance(c.args[0], str)]

    def samples(self):
        return [c.args[0] for c in self.ws.send.await_args_list if isinstance(c.args[0], bytes)]

    async def begin(self):
        await self.command("compare")
        trial = self.sess.comparison
        self.assertIsNotNone(trial)
        self.assertRegex(trial.ident, r"^[0-9a-f]{16}$")
        self.assertEqual(self.signals()[-1], {"type": "mobile_compare_begin", "id": trial.ident, "generation": 1})
        return trial

    async def test_opt_in_requires_recovery_and_native_video(self):
        self.assertEqual(self.signals()[0]["mobile_compare"], 1)
        self.host.clients.clear()
        self.video.init_info = self.mp4
        self.udp.on_video_init(self.mp4, {})
        for recovery, annex_b, compare, eligible in (
                (1, True, 1, True), (0, True, 1, False), (1, True, 0, False), (1, False, 1, False)):
            self.ws.send.reset_mock()
            auth = dict(type="auth", mobile_video=1, pin=self.cfg.pin, mobile_recovery=recovery,
                        mobile_annex_b=annex_b, mobile_compare=compare)
            self.ws.recv.return_value = json.dumps(auth)
            self.ws.__aiter__.return_value = ['{"type":"mobile_fallback"}']
            await self.host._handle_ws(self.ws)
            stream, = [msg for msg in self.signals() if msg["type"] == "video_init"]
            self.assertEqual(stream.get("mobile_compare", 0), int(eligible))

    async def test_handover_keeps_wss_frame_chain_and_single_encoder(self):
        trial = await self.begin()
        self.video.request_idr.assert_called_once()
        await self.phone_frame(2)
        self.assertEqual(self.samples(), [])
        await self.phone_frame(3, key=True)
        self.phone_ack(1)
        await self.phone_frame(4)
        self.assertEqual(self.path.last_id, 4)
        self.assertTrue(self.path.ready)
        await self.command("choose_wss", trial)
        self.assertIsNone(self.sess.comparison)
        self.assertTrue(trial.timer.cancelled())
        self.assertFalse(self.path.ready)
        self.assertIsNone(self.sess.mobile)
        self.assertEqual(self.sess.last_acked_seq, 1)
        self.assertEqual(self.signals()[-1], {"type": "mobile_chosen_wss", "id": trial.ident,
                                              "generation": 1, "codec_id": 1})
        await self.command("choose_wss", trial)
        await self.command("keep_udp", trial)
        self.host._expire_comparison(self.sess, trial)
        await self.phone_frame(5)
        self.assertEqual([m["type"] for m in self.signals()],
                         ["mobile_init", "mobile_compare_begin", "mobile_chosen_wss"])
        self.assertEqual([struct.unpack_from(">I", p, 2)[0] for p in self.samples()], [1, 2, 3])
        self.assertEqual([p[1] for p in self.samples()], [1, 0, 0])
        self.assertEqual([p[-1] for p in self.samples()], [3, 4, 5])
        self.assertEqual(self.host._viewer_status()["viewer_count"], 1)
        self.video.restart.assert_not_awaited()
        self.host._ensure_pipelines_started.assert_not_awaited()
        self.enterContext(patch.object(server, "_UdpPacer", side_effect=Mock))
        await self.command("retry")
        self.assertIsNotNone(self.sess.trial)

    async def test_choice_during_write_keeps_pending_wss_deltas(self):
        trial = await self.begin()
        await self.phone_frame(2, key=True)
        self.phone_ack(1)
        gate = asyncio.Event()

        async def wait_for_network(message):
            if isinstance(message, bytes):
                await gate.wait()

        self.ws.send.side_effect = wait_for_network
        await self.phone_frame(3)
        await self.phone_frame(4)
        self.assertEqual(len(self.sess.wss_tail), 1)
        await self.command("choose_wss", trial)
        gate.set()
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertFalse(self.sess.wss_tail)
        self.assertIsNone(self.sess.mobile)
        self.assertEqual([p[-1] for p in self.samples()], [2, 3, 4])
        self.assertEqual(self.sess.dropped_frames, 0)

    async def test_keep_udp_retires_scheduled_mirror_before_first_write(self):
        trial = await self.begin()
        sample = MediaSample(True, 1, b"\0\0\1\x40\1", b"", True)
        await self.host._on_video_frame(sample, 1)
        self.assertTrue(self.sess.sending_video)
        await self.command("keep_udp", trial)
        await asyncio.sleep(0)
        self.assertFalse(self.sess.sending_video)
        self.assertFalse(self.samples())
        self.assertTrue(self.path.ready)
        self.assertEqual(self.sess.last_acked_seq, self.sess.last_sent_seq)

    async def test_no_mirror_before_begin_and_no_commit_before_key_ack(self):
        original = self.ws.send
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked(message):
            entered.set()
            await release.wait()
            await original(message)

        self.ws.send = blocked
        start = asyncio.create_task(self.command("compare"))
        await entered.wait()
        await self.phone_frame(2, key=True)
        self.assertIsNone(self.sess.comparison)
        release.set()
        await start
        self.ws.send = original
        self.assertFalse(self.samples())
        trial = self.sess.comparison
        await self.phone_frame(3, key=True)
        self.phone_ack(2)  # a future ACK cannot prove receipt of the first reference
        await self.command("choose_wss", trial)
        self.assertIsNone(self.sess.comparison)
        self.assertEqual(self.signals()[-1], {"type": "mobile_compare_end", "id": trial.ident})
        self.assertTrue(self.path.ready)

    async def test_competing_peer_control_socket_or_invalid_generation_cannot_switch(self):
        peer = server.ClientSession(MagicMock(), "127.0.0.1", mobile_annex_b=True, mobile_recovery=True,
                                    mobile_compare=True, last_init=self.info)
        peer.ws.send = AsyncMock()
        self.host.clients[peer.ws] = peer
        self.host._sessions_by_id[self.sess.session_id] = self.sess
        peer.ws.close = AsyncMock()
        await self.host._handle_ctrl_ws(peer.ws, self.sess.session_id)
        peer.ws.close.assert_awaited_once_with(4003, "Invalid session")
        await self.command("compare", socket=peer.ws)
        for invalid in (False, True, "1", 0, 2):
            await self.command("compare", generation=invalid)
        self.assertIsNone(self.sess.comparison)
        trial = await self.begin()
        await self.phone_frame(2, key=True)
        self.phone_ack(1)
        await self.command("choose_wss", trial, socket=peer.ws)
        await self.command("keep_udp", trial, socket=peer.ws)
        await self.command("choose_wss", trial, owner=peer)
        await self.command("compare")
        self.assertIs(self.sess.comparison, trial)
        self.assertTrue(self.path.ready)
        self.assertEqual(len(self.signals()), 2)

    async def test_timeout_keep_rate_limit_and_late_choice_do_not_close_live_path(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "call_later", wraps=loop.call_later) as timer:
            trial = await self.begin()
            timer.assert_called_with(2, self.host._expire_comparison, self.sess, trial)
            first = trial.timer
            await self.phone_frame(2, key=True)
            self.assertTrue(first.cancelled())
            timer.assert_called_with(1, self.host._expire_comparison, self.sess, trial)
        self.host._expire_comparison(self.sess, trial)
        await asyncio.sleep(0)
        self.assertTrue(trial.timer.cancelled())
        self.assertEqual(self.signals()[-1]["type"], "mobile_compare_end")
        await self.command("compare")
        self.assertIsNone(self.sess.comparison)
        self.sess.compare_after = 0
        second = await self.begin()
        self.host._expire_comparison(self.sess, trial)
        await self.command("choose_wss", trial)
        self.assertEqual(self.signals()[-1], {"type": "mobile_compare_end", "id": trial.ident})
        self.assertIs(self.sess.comparison, second)
        await self.command("keep_udp", second)
        self.assertIsNone(self.sess.comparison)
        self.assertTrue(second.timer.cancelled())
        self.assertTrue(self.path.ready)

    async def test_frame_and_byte_budget_expire_only_the_mirror(self):
        trial = await self.begin()
        for i in range(1, 50):
            await self.phone_frame(i, key=i == 1)
            self.phone_ack(i)
        self.assertTrue(self.path.ready)
        self.assertEqual(self.path.last_id, 50)
        self.assertEqual(self.sess.sent_frames, 48)
        self.assertTrue(trial.timer.cancelled())
        self.assertIsNone(self.sess.comparison)
        self.sess.compare_after = 0
        trial = await self.begin()
        await self.phone_frame(50, key=True)
        trial.size = 2 * 1024 * 1024 - 1
        await self.phone_frame(51)
        self.assertIsNone(self.sess.comparison)
        self.assertEqual(self.path.last_id, 52)
        self.assertEqual(self.sess.sent_frames, 49)

    async def test_backpressure_aborts_copy_without_an_idr_storm_or_fake_drops(self):
        self.sess.rtt_ms = 1
        await self.begin()
        for i in range(1, 12):
            await self.phone_frame(i, key=i == 1)
        self.assertIsNone(self.sess.comparison)
        self.assertTrue(self.path.ready)
        self.assertFalse(self.sess.wss_tail)
        self.assertEqual(self.sess.dropped_frames, 0)
        self.assertEqual(self.signals()[-1]["type"], "mobile_compare_end")
        self.video.request_idr.assert_called_once()

    async def test_reinit_ends_trial_and_udp_interruption_still_falls_back(self):
        first = await self.begin()
        self.video.init_info = self.mp4
        await self.host._on_video_init(self.mp4, {})
        self.assertTrue(first.timer.cancelled())
        self.assertIsNone(self.sess.comparison)
        self.assertTrue(self.path.ready)
        self.sess.compare_after = 0
        await self.command("compare", generation=2)
        second = self.sess.comparison
        sample = MediaSample(True, 100, b"\0\0\0\2\x65x", b"fragment")
        await self.host._on_video_frame(sample, 1)
        await asyncio.sleep(0)
        self.assertEqual(self.samples()[-1][18:], self.udp.video_payload(sample))
        await self.command("fallback")
        self.assertFalse(self.path.ready)
        self.assertTrue(second.timer.cancelled())
        self.assertIsNone(self.sess.comparison)
        self.assertEqual([m["type"] for m in self.signals()][-2:], ["mobile_wss", "video_init"])
        self.assertEqual(self.signals()[-1]["mobile_compare"], 1)

    async def test_revocation_cancels_both_paths_before_another_video_frame(self):
        trial = await self.begin()
        await self.phone_frame(2, key=True)
        self.phone_ack(1)
        self.sess.grant = server.AuthGrant("account", self.cfg.device_id, "revoked", b"", b"")
        await self.command("choose_wss", trial)
        await self.phone_frame(3)
        self.assertTrue(trial.timer.cancelled())
        self.assertIsNone(self.sess.comparison)
        self.assertEqual(self.path.last_id, 2)
        self.assertEqual(self.sess.sent_frames, 1)
        self.assertFalse(self.path.ready)
