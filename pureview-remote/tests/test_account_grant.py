"""The account broker is local. Only the holder of one admitted private key may connect."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import public_key_hex
from account_host import Grants
from tests import test_signed_access as fixtures
from udp_proto import C_DISCONNECT, C_MOUSE_BTN, MAGIC, S_AUTH_FAIL, S_AUTH_OK


class AccountGrantTests(unittest.IsolatedAsyncioTestCase):
    epoch = "ab" * 16
    addr = ("127.0.0.1", 18001)
    other = ("127.0.0.1", 18002)
    ws_auth = fixtures.SignedAccessTests.ws_auth
    udp_auth = fixtures.SignedAccessTests.udp_auth
    challenge = fixtures.SignedAccessTests.challenge

    def setUp(self):
        self.password = Ed25519PrivateKey.generate()
        fixtures.SignedAccessTests.setUp(self)
        self.cfg.account_grants = self.tickets = Grants()
        self.tickets.reset(self.epoch)
        self.tickets.issue(self.epoch, self.public)
        self.request = {"proof_mode": "account", "public_key": self.public}
        self.addCleanup(self.host.approval_callback.assert_not_called)

    async def test_no_registry_or_unrecognized_key_fails_even_if_trusted(self):
        self.cfg.trusted_devices = [{"public_key": self.public, "name": "existing"}]
        del self.cfg.account_grants
        self.assertEqual(await self.ws_auth(self.request), ["auth_fail"])
        self.assertEqual(await self.udp_auth(self.request), S_AUTH_FAIL)
        self.cfg.account_grants = self.tickets
        self.tickets.reset(self.epoch)
        self.tickets.issue(self.epoch, public_key_hex(self.password))
        self.assertEqual(await self.ws_auth(self.request), ["auth_fail"])
        self.assertEqual(await self.udp_auth(self.request), S_AUTH_FAIL)
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_rejects_mixed_credentials_raw_lan_and_cleartext_ws(self):
        for extra in ({"pin": self.cfg.pin}, {"token": self.cfg.make_pair_token()}, {"password": ""},
                      {"public_key": "A" * 64}, {"public_key": "00" * 32}):
            self.assertEqual(await self.udp_auth(dict(self.request, **extra)), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth(self.request, ("192.0.2.10", 18001)), S_AUTH_FAIL)
        self.cfg.use_tls = False
        self.assertEqual(await self.ws_auth(self.request), ["auth_fail"])
        self.assertTrue(self.tickets.valid(self.public))

    async def test_only_account_signature_can_consume_grant(self):
        challenge = await self.challenge(self.request)
        response = fixtures.signed(self.request, dict(challenge, proof_mode="device"), self.key)
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.assertEqual(await self.ws_auth(self.request, self.password), ["auth_challenge", "auth_fail"])
        self.assertTrue(self.tickets.valid(self.public))
        self.assertIn("auth_ok", await self.ws_auth(self.request, self.key))
        self.host._get_state_payload.assert_not_awaited()  # No browser tokens in the mobile state.
        self.assertFalse(self.tickets.valid(self.public))
        self.assertFalse(self.tickets.active(self.public))
        self.assertEqual(await self.ws_auth(self.request), ["auth_fail"])
        self.assertEqual(await self.udp_auth(self.request), S_AUTH_FAIL)
        self.host._ensure_pipelines_started.assert_awaited_once()

    async def test_udp_race_single_use_and_lost_ack_retry(self):
        one = fixtures.signed(self.request, await self.challenge(self.request), self.key)
        two = fixtures.signed(self.request, await self.challenge(self.request, self.other), self.key)
        self.assertEqual(await self.udp_auth(one), S_AUTH_OK)
        self.assertEqual(await self.udp_auth(two, self.other), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth(one), S_AUTH_OK)
        self.assertTrue(self.tickets.active(self.public))
        self.host._ensure_pipelines_started.assert_awaited_once()
        self.udp.on_datagram(MAGIC + bytes([C_DISCONNECT]), self.addr)
        self.assertFalse(self.tickets.active(self.public))
        self.assertEqual(await self.udp_auth(one), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth(self.request), S_AUTH_FAIL)

    async def test_desktop_viewer_and_host_exchange_actual_account_packets(self):
        import native_viewer as viewer
        from tests.test_controller_auth import TARGET, response

        with (patch.object(viewer.socket, "socket"), patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            client = viewer.NativeRemoteViewer(*TARGET, "", account_key=self.key, device_id=self.cfg.device_id)
        loop = asyncio.get_running_loop()
        replies = []

        def send(packet, target):
            if packet[2] == viewer.C_AUTH:
                self.assertEqual(target, TARGET)
                asyncio.run_coroutine_threadsafe(self.udp._handle_auth(self.addr, packet[3:]), loop).result(3)

        def receive(*_):
            if not replies:
                raise OSError("end of in-memory exchange")
            return replies.pop(0)

        client.sock.sendto.side_effect = send
        client.sock.recvfrom.side_effect = receive
        self.udp._send_json.side_effect = lambda _, kind, msg: replies.append(response(kind, msg))
        await asyncio.to_thread(client._receive_packets)
        self.assertTrue(client.authenticated)
        self.assertTrue(self.tickets.active(self.public))
        await self.udp.stop()
        self.assertFalse(self.tickets.active(self.public))

    async def test_revoke_between_issuance_and_signature_or_during_probe(self):
        response = fixtures.signed(self.request, await self.challenge(self.request), self.key)
        self.tickets.reset(self.epoch)
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.tickets.issue(self.epoch, self.public)

        def revoke():
            self.tickets.reset()
            return {}

        self.host._build_viewer_state.side_effect = revoke
        self.assertEqual(await self.ws_auth(self.request, self.key), ["auth_challenge", "auth_fail"])
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_udp_revoke_immediately_blocks_input(self):
        answer = fixtures.signed(self.request, await self.challenge(self.request), self.key)
        self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
        self.tickets.reset()
        self.udp.on_datagram(MAGIC + bytes([C_MOUSE_BTN, 1, 1]), self.addr)
        self.host.input_ctrl.mouse_button.assert_not_called()
        self.assertFalse(self.udp.clients)
        self.assertEqual(await self.udp_auth(answer), S_AUTH_FAIL)

    async def test_revoke_idle_socket_leaves_other_sessions_alone(self):
        ws = MagicMock()
        ws.remote_address = self.addr
        ws.request.path = "/ws"
        request = {"type": "auth", **self.request}
        messages = []
        closed = asyncio.Event()
        ws.close = AsyncMock(side_effect=lambda *_: closed.set())
        ws.send = AsyncMock(side_effect=lambda raw: messages.append(json.loads(raw)))
        ws.recv = AsyncMock(side_effect=lambda: json.dumps(
            fixtures.signed(request, messages[-1], self.key) if messages else request))

        async def idle():
            self.tickets.reset()
            await asyncio.wait_for(closed.wait(), 2)
            yield '{"type":"key","code":"KeyA","down":true}'

        ws.__aiter__.side_effect = idle
        other = fixtures.server.ClientSession(MagicMock(), "192.0.2.5")
        self.host.clients[other.ws] = other
        await self.host._handle_ws(ws)
        self.assertEqual(messages[1]["type"], "auth_ok")
        ws.close.assert_awaited_once()
        self.host.input_ctrl.key_event.assert_not_called()
        self.assertEqual(self.host.clients, {other.ws: other})
        self.assertFalse(self.host._sessions_by_id)
