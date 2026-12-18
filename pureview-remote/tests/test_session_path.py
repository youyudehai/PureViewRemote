"""Authenticated UDP handoff with real protocol packets and no network or desktop."""

import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import password_key, password_pin, public_key_hex
from config import AppConfig
from session_path import ACK, CHALLENGE, COMMIT, PROBE, Transfer
from tests.test_signed_access import server, signed, udp_server
from udp_proto import C_AUTH, C_CTRL, C_DISCONNECT, MAGIC, S_AUTH_FAIL, S_AUTH_OK, S_AUTH_PENDING, S_CTRL_ACK

OLD = ("127.0.0.1", 18001)
NEW = ("127.0.0.1", 18002)
OTHER = ("127.0.0.1", 18003)
REMOTE = ("192.0.2.10", 18002)
DISCONNECT = MAGIC + bytes([C_DISCONNECT])


def corrupt(packet):
    return packet[:-1] + bytes([packet[-1] ^ 1])


class SessionPathTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = password_key("test-only-password", "12345678")

    def setUp(self):
        self.cfg = AppConfig(device_id="12345678")
        self.cfg.ensure_secrets()
        self.cfg.pin = password_pin(self.password)
        self.cfg.password_public_key = public_key_hex(self.password)
        self.cfg.ensure_secrets()
        self.request = {"proof_mode": "password", "path_v": 1, "client_name": "Laptop", "audio": False}
        self.device_key = Ed25519PrivateKey.generate()
        self.public = public_key_hex(self.device_key)
        self.device = dict(self.request, proof_mode="device", pin=self.cfg.pin, public_key=self.public)
        with (
            patch.object(server, "WindowsInputController"),
            patch.object(server, "EasyTierManager"),
            patch.object(server, "VideoEncoderPipeline"),
            patch.object(server, "AudioStreamer"),
            patch.object(udp_server, "WindowsCursorTracker"),
        ):
            self.host = server.PureViewServer(self.cfg, config_path=None)
        self.host._build_viewer_state = Mock(return_value={})
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.host.approval_callback = AsyncMock(return_value=False)
        self.host.video.is_running = False
        self.udp = self.host.udp
        self.udp._send = Mock()

    async def auth(self, msg, addr, expected):
        self.udp._send.reset_mock()
        await self.udp._handle_auth(addr, json.dumps(msg).encode())
        self.udp._send.assert_called()
        for call in self.udp._send.call_args_list:
            target, packet = call.args
            self.assertEqual(target, addr)
            self.assertEqual(packet[:2], MAGIC)
            if expected != S_AUTH_OK or packet[2] != S_AUTH_OK:
                self.assertNotIn(b"path_key", packet)
        self.assertEqual(packet[2], expected)
        return json.loads(packet[3:])

    async def proof(self, addr=OLD, request=None, key=None):
        request = request or self.request
        challenge = await self.auth(request, addr, S_AUTH_PENDING)
        self.assertEqual(challenge["type"], "auth_challenge")
        return signed(request, challenge, key or self.password)

    async def login(self, addr=OLD, device=False):
        if device:
            response = await self.proof(addr, self.device, self.device_key)
        else:
            response = await self.proof(addr)
        state = await self.auth(response, addr, S_AUTH_OK)
        self.assertRegex(state["path_key"], "^[0-9a-f]{64}$")
        self.assertNotIn(state["path_key"], repr(self.udp.clients[addr]))
        self.assertNotIn("path_key", self.host._build_viewer_state.return_value)
        return bytes.fromhex(state["path_key"])

    def exchange(self, packet, addr=NEW, expected=None):
        self.assertNotEqual(packet[2], C_AUTH)
        self.udp._send.reset_mock()
        self.udp.on_datagram(packet, addr)
        if expected is None:
            self.udp._send.assert_not_called()
            return
        self.udp._send.assert_called_once()
        target, reply = self.udp._send.call_args.args
        self.assertEqual(target, addr)
        self.assertEqual(reply[:3], MAGIC + bytes([expected]))
        for client in self.udp.clients.values():
            if client.path:
                for data in (packet, reply):
                    self.assertNotIn(client.path.key, data)
                    self.assertNotIn(client.path.key.hex().encode(), data)
        return reply

    def prepare(self, key, serial=1, addr=NEW):
        transfer = Transfer(key, serial)
        self.assertEqual(transfer.packet()[2], PROBE)
        self.assertFalse(transfer.receive(self.exchange(transfer.packet(), addr, CHALLENGE)))
        self.assertEqual(transfer.packet()[2], COMMIT)
        return transfer

    def finish(self, transfer, addr=NEW):
        ack = self.exchange(transfer.packet(), addr, ACK)
        self.assertTrue(transfer.receive(ack))
        return ack

    async def test_key_requires_signed_success_loopback_and_negotiation(self):
        self.exchange(Transfer(bytes(32), 1).packet())
        await self.auth(await self.proof(key=self.device_key), OLD, S_AUTH_FAIL)
        await self.auth(await self.proof(OLD, self.device, self.device_key), OLD, S_AUTH_FAIL)
        self.assertFalse(self.udp.clients)
        self.host._ensure_pipelines_started.assert_not_awaited()
        legacy = self.request.copy()
        del legacy["path_v"]
        for addr, request in [(NEW, legacy), (REMOTE, self.request), (("127.0.0.2", 18002), self.request)]:
            state = await self.auth(await self.proof(addr, request), addr, S_AUTH_OK)
            self.assertNotIn("path_key", state)
            self.assertIsNone(self.udp.clients[addr].path)
        self.host.approval_callback.return_value = True
        state = await self.auth({"pin": self.cfg.pin, "path_v": 1}, OTHER, S_AUTH_OK)
        self.assertNotIn("path_key", state)

    async def test_signed_auth_retry_cannot_recover_key_after_switch(self):
        proof = await self.proof()
        state = await self.auth(proof, OLD, S_AUTH_OK)
        self.assertEqual(await self.auth(proof, OLD, S_AUTH_OK), state)
        await self.auth(proof, NEW, S_AUTH_FAIL)
        self.finish(self.prepare(bytes.fromhex(state["path_key"])))
        for addr in (OLD, NEW, OTHER):
            await self.auth(proof, addr, S_AUTH_FAIL)
        self.assertEqual(list(self.udp.clients), [NEW])
        self.host._ensure_pipelines_started.assert_awaited_once()

    async def test_approved_device_moves_same_client_without_new_login_or_prompt(self):
        self.host.approval_callback.return_value = True
        key = await self.login(device=True)
        client = self.udp.clients[OLD]
        grant = client.grant
        client.needs_keyframe = False
        client.seen_req_ids.add(42)
        with patch.object(self.udp, "_handle_auth") as auth:
            transfer = self.prepare(key)
            self.assertIs(self.udp.clients[OLD], client)
            self.finish(transfer)
            self.assertIs(self.udp.clients[NEW], client)
            self.assertEqual(client.addr, NEW)
            # A duplicate settings request can only be acknowledged on the new port.
            req_id = (42).to_bytes(4, "big")
            control = MAGIC + bytes([C_CTRL]) + req_id + b"{}"
            self.exchange(control, OLD)
            self.assertEqual(self.exchange(control, NEW, S_CTRL_ACK)[3:], req_id)
            self.udp.on_datagram(DISCONNECT, OLD)
            self.finish(self.prepare(key, 2, OLD), OLD)
            self.udp.on_datagram(DISCONNECT, NEW)
            auth.assert_not_called()
        self.assertEqual(list(self.udp.clients), [OLD])
        self.assertIs(self.udp.clients[OLD], client)
        self.assertEqual(client.addr, OLD)
        self.assertIs(client.grant, grant)
        self.assertFalse(client.audio_enabled)
        self.assertFalse(client.needs_keyframe)
        self.assertEqual(client.seen_req_ids, {42})
        self.host._ensure_pipelines_started.assert_awaited_once()
        self.host.input_ctrl.release_all.assert_not_called()
        self.host.approval_callback.assert_awaited_once_with("Laptop", OLD[0], self.public)
        self.assertFalse(self.cfg.is_trusted(self.public))

    async def test_forged_malformed_or_replayed_packets_cannot_move_client(self):
        key = await self.login()
        move = Transfer(key, 1)
        probe = move.packet()
        for packet in (Transfer(bytes(32), 1).packet(), corrupt(probe), probe[:-1], probe + b"x"):
            self.exchange(packet)
        self.exchange(probe, REMOTE)
        challenge = self.exchange(probe, NEW, CHALLENGE)
        self.exchange(probe, OTHER)
        self.assertFalse(move.receive(corrupt(challenge)))
        self.assertEqual(move.packet(), probe)
        self.assertFalse(move.receive(challenge))
        commit = move.packet()
        self.exchange(corrupt(commit))
        self.exchange(commit, OTHER)
        self.exchange(commit, REMOTE)
        self.assertEqual(list(self.udp.clients), [OLD])
        ack = self.exchange(commit, NEW, ACK)
        self.assertFalse(move.receive(corrupt(ack)))
        self.assertTrue(move.receive(ack))
        self.exchange(commit, OTHER)
        self.assertEqual(list(self.udp.clients), [NEW])

    async def test_retry_lost_challenge_and_ack_then_rollback_rejects_late_packets(self):
        key = await self.login()
        move = Transfer(key, 1)
        challenge = self.exchange(move.packet(), NEW, CHALLENGE)
        self.assertEqual(self.exchange(move.packet(), NEW, CHALLENGE), challenge)
        self.assertFalse(move.receive(challenge))
        ack = self.exchange(move.packet(), NEW, ACK)
        client = self.udp.clients[NEW]
        seen = client.last_seen
        self.assertEqual(self.exchange(move.packet(), NEW, ACK), ack)
        self.assertEqual(client.last_seen, seen)
        # All ACKs were lost. Recover on the original port with a higher serial.
        back = self.prepare(key, 2, OLD)
        self.assertFalse(back.receive(ack))
        self.assertFalse(back.receive(challenge))
        self.exchange(move.packet(), NEW)
        self.finish(back, OLD)
        self.exchange(move.packet(), NEW)
        self.exchange(Transfer(key, 1).packet(), NEW)
        self.assertIs(self.udp.clients[OLD], client)
        self.assertEqual(self.udp.client_count, 1)

    async def test_challenge_retries_do_not_extend_four_second_deadline(self):
        key = await self.login()
        start = self.udp.clients[OLD].last_seen
        with patch.object(udp_server, "time") as clock:
            clock.monotonic.return_value = start
            move = self.prepare(key)
            clock.monotonic.return_value = start + 3.9
            self.exchange(Transfer(key, 1).packet(), NEW, CHALLENGE)
            clock.monotonic.return_value = start + 4.1
            self.exchange(move.packet())
            self.assertEqual(list(self.udp.clients), [OLD])
            self.finish(self.prepare(key, 2))
            clock.monotonic.return_value += 13
            self.exchange(Transfer(key, 3).packet(), OLD)

    async def test_revocation_or_access_change_invalidates_in_flight_commit(self):
        self.cfg.trusted_devices.append({"name": "Laptop", "public_key": self.public})
        move = self.prepare(await self.login(device=True))
        self.cfg.trusted_devices.clear()
        self.exchange(move.packet())
        self.assertIsNone(self.udp.clients[OLD].path)
        self.host.approval_callback.assert_not_called()
        key = await self.login(OTHER)
        move = self.prepare(key)
        self.cfg.password_public_key = ""
        self.exchange(move.packet())
        self.exchange(Transfer(key, 2).packet())
        self.assertIsNone(self.udp.clients[OTHER].path)
        self.assertNotIn(NEW, self.udp.clients)

    async def test_path_never_replaces_pending_or_existing_session(self):
        key = await self.login()
        move = self.prepare(key)
        proof = await self.proof(NEW)
        self.exchange(move.packet())
        state = await self.auth(proof, NEW, S_AUTH_OK)
        self.assertNotEqual(key.hex(), state["path_key"])
        self.exchange(move.packet())
        self.exchange(Transfer(key, 2).packet())
        self.assertEqual(set(self.udp.clients), {OLD, NEW})
        self.assertEqual(self.udp.clients[NEW].path.key.hex(), state["path_key"])

    async def test_disconnect_relogin_and_stop_invalidate_prior_authority(self):
        key = await self.login()
        transfer = self.prepare(key)
        self.udp.on_datagram(DISCONNECT, OLD)
        self.exchange(transfer.packet())
        self.assertFalse(self.udp.clients)
        fresh = await self.login()
        self.assertNotEqual(key, fresh)
        self.exchange(Transfer(key, 2).packet())
        transfer = self.prepare(fresh)
        self.host._stopping = True
        self.exchange(transfer.packet())
        await self.udp.stop()
        self.host._stopping = False
        self.exchange(transfer.packet())
        self.exchange(Transfer(fresh, 2).packet())
        self.assertFalse(self.udp.clients)
