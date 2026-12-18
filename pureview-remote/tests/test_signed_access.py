"""Real Ed25519 proofs against fake transports, prompts and media pipelines."""

import asyncio
import json
import os
import sys
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import password_key, password_pin, public_key_hex, sign_challenge
from config import AppConfig
from udp_proto import C_DISCONNECT, MAGIC, S_AUTH_FAIL, S_AUTH_OK, S_AUTH_PENDING

with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
    import server
    import udp_server


def signed(request, challenge, key):
    nonce = challenge["nonce"]
    signature = sign_challenge(key, challenge["proof_mode"], challenge["device_id"], nonce)
    return {**request, "nonce": nonce, "signature": signature}


class SignedAccessTests(unittest.IsolatedAsyncioTestCase):
    addr = ("192.0.2.10", 18001)
    password_request = {"proof_mode": "password", "client_name": "Laptop"}

    @classmethod
    def setUpClass(cls):
        cls.password = password_key("test-only-password", "12345678")

    def setUp(self):
        self.cfg = AppConfig(device_id="12345678")
        self.cfg.ensure_secrets()
        self.cfg.pin = password_pin(self.password)
        self.cfg.password_public_key = public_key_hex(self.password)
        self.cfg.ensure_secrets()
        self.assertTrue(self.cfg.password_active)
        self.key = Ed25519PrivateKey.generate()
        self.public = public_key_hex(self.key)
        self.device = {"proof_mode": "device", "pin": self.cfg.pin,
                       "public_key": self.public, "client_name": "Laptop"}
        with (
            patch.object(server, "WindowsInputController"),
            patch.object(server, "EasyTierManager"),
            patch.object(server, "VideoEncoderPipeline"),
            patch.object(server, "AudioStreamer"),
        ):
            self.host = server.PureViewServer(self.cfg, config_path=None)
        self.host._get_state_payload = AsyncMock(return_value={})
        self.host._build_viewer_state = Mock(return_value={})
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.host.approval_callback = AsyncMock(return_value=False)
        self.host.video.is_running = False
        self.host.video.init_info = None
        self.host.audio.meta = {}
        self.udp = self.host.udp
        self.udp._send_json = Mock()

    async def ws_auth(self, request, key=None, answer=None):
        messages = []
        initial = {"type": "auth", **request}

        async def recv():
            if not messages:
                return json.dumps(initial)
            self.assertEqual(messages[-1]["type"], "auth_challenge")
            return json.dumps(answer or signed(initial, messages[-1], key))

        ws = MagicMock()
        ws.request.path = "/ws"
        ws.remote_address = self.addr
        ws.recv = recv
        ws.send = AsyncMock(side_effect=lambda raw: messages.append(json.loads(raw)))
        ws.close = AsyncMock()
        ws.wait_closed = asyncio.Event().wait
        await self.host._handle_ws(ws)
        self.messages = messages
        return [m["type"] for m in messages]

    async def udp_auth(self, request, addr=None):
        self.udp._send_json.reset_mock()
        await self.udp._handle_auth(addr or self.addr, json.dumps(request).encode())
        if not self.udp._send_json.called:
            return None
        _, code, self.last_payload = self.udp._send_json.call_args.args
        return code

    async def challenge(self, request, addr=None):
        self.assertEqual(await self.udp_auth(request, addr), S_AUTH_PENDING)
        self.assertEqual(self.last_payload["type"], "auth_challenge")
        self.assertEqual(self.last_payload["device_id"], self.cfg.device_id)
        self.assertEqual(self.last_payload["proof_mode"], request["proof_mode"])
        self.assertRegex(self.last_payload["nonce"], "^[a-f0-9]{64}$")
        return self.last_payload

    async def test_password_proof_required_and_bound_to_one_socket(self):
        request = self.password_request
        self.assertIn("auth_ok", await self.ws_auth(request, self.password))
        previous = signed({"type": "auth", **request}, self.messages[0], self.password)
        self.assertIn("auth_fail", await self.ws_auth(request, answer=previous))
        self.assertIn("auth_fail", await self.ws_auth(request, self.key))
        self.assertIn("auth_fail", await self.ws_auth(request, answer={"type": "auth", "pin": self.cfg.pin}))
        self.host.approval_callback.assert_not_called()
        self.host._ensure_pipelines_started.assert_awaited_once()

    async def test_password_mode_cannot_be_bypassed_by_pairing_credentials(self):
        for credential in ({"pin": self.cfg.pin}, {"token": self.cfg.make_pair_token()}):
            self.assertEqual(await self.ws_auth(credential), ["auth_pending", "auth_fail"])
            self.assertEqual(await self.ws_auth({**self.password_request, **credential}), ["auth_fail"])
        self.assertEqual(await self.udp_auth({"pin": self.cfg.pin}), S_AUTH_FAIL)
        self.assertEqual(self.host.approval_callback.await_count, 3)
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_device_approval_only_receives_verified_key_and_trust_requires_both_factors(self):
        self.host.approval_callback.return_value = True
        self.assertIn("auth_fail", await self.ws_auth(self.device, self.password))
        self.host.approval_callback.assert_not_called()
        self.assertEqual((await self.ws_auth(self.device, self.key))[:3],
                         ["auth_challenge", "auth_pending", "auth_ok"])
        self.host.approval_callback.assert_awaited_once_with("Laptop", self.addr[0], self.public)
        self.assertFalse(self.cfg.is_trusted(self.public))  # No implicit trust on approval.
        self.cfg.trusted_devices.append({"public_key": self.public, "name": "Laptop"})
        self.host.approval_callback = None
        token_auth = {**self.device, "pin": "", "token": self.cfg.make_pair_token()}
        self.assertIn("auth_ok", await self.ws_auth(token_auth, self.key))
        self.assertIn("auth_fail", await self.ws_auth({**self.device, "pin": ""}))
        self.assertIn("auth_fail", await self.ws_auth(self.device, self.password))
        self.assertIn("auth_fail", await self.ws_auth({"public_key": self.public, "pin": self.cfg.pin}))

    async def test_revocation_during_web_probe_blocks_session(self):
        self.cfg.trusted_devices.append({"public_key": self.public, "name": "Laptop"})

        async def revoke():
            self.cfg.trusted_devices.clear()
            self.cfg.password_public_key = ""
            return {}

        self.host._get_state_payload = revoke
        self.assertIn("auth_fail", await self.ws_auth(self.device, self.key))
        self.cfg.password_public_key = public_key_hex(self.password)
        self.assertIn("auth_fail", await self.ws_auth(self.password_request, self.password))
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_udp_retry_recovers_lost_challenge_and_ok_without_reauthorizing(self):
        request = self.password_request
        challenge = await self.challenge(request)
        self.assertEqual(await self.challenge(request), challenge)
        response = signed(request, challenge, self.password)
        self.assertEqual(await self.udp_auth(response, (self.addr[0], 18002)), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth(response), S_AUTH_OK)
        client = self.udp.clients[self.addr]
        seen = client.last_seen
        self.assertIsNone(await self.udp_auth(request))  # delayed initial request
        self.assertEqual(await self.udp_auth(response), S_AUTH_OK)
        self.assertEqual(client.last_seen, seen)
        self.host._ensure_pipelines_started.assert_awaited_once()
        self.udp.on_datagram(MAGIC + bytes([C_DISCONNECT]), self.addr)
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.assertFalse(self.udp.clients)
        self.host.approval_callback.assert_not_called()

    async def test_udp_single_use_expiry_binding_and_key_rotation(self):
        request = self.password_request
        response = signed(request, await self.challenge(request), self.password)
        self.udp._challenges[self.addr] = replace(self.udp._challenges[self.addr], expires=0)
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        response = signed(request, await self.challenge(request), self.password)
        self.assertEqual(await self.udp_auth({**response, "signature": "00" * 64}), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        response = signed(request, await self.challenge(request), self.password)
        self.assertEqual(await self.udp_auth({**response, "client_name": "Someone else"}), S_AUTH_FAIL)
        response = signed(request, await self.challenge(request), self.password)
        self.cfg.password_public_key = self.public
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.assertFalse(self.udp.clients)
        self.host.approval_callback.assert_not_called()

    async def test_udp_signed_retries_share_approval_and_recheck_pin(self):
        prompted, resume = asyncio.Event(), asyncio.Event()

        async def prompt(*args):
            prompted.set()
            await resume.wait()
            return True

        self.host.approval_callback = AsyncMock(side_effect=prompt)
        response = signed(self.device, await self.challenge(self.device), self.key)
        task = asyncio.create_task(self.udp_auth(response))
        await asyncio.wait_for(prompted.wait(), 1)
        self.assertEqual(await self.udp_auth(response), S_AUTH_PENDING)
        self.assertNotIn("nonce", self.last_payload)
        self.cfg.pin = "a" * 16
        resume.set()
        self.assertEqual(await task, S_AUTH_FAIL)
        self.host.approval_callback.assert_awaited_once_with("Laptop", self.addr[0], self.public)
        self.assertFalse(self.udp.clients)

    async def test_udp_trust_rechecked_after_pipeline_start(self):
        self.cfg.trusted_devices.append({"public_key": self.public, "name": "Laptop"})
        response = signed(self.device, await self.challenge(self.device), self.key)
        self.host._ensure_pipelines_started.side_effect = lambda **_: self.cfg.trusted_devices.clear()
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.assertFalse(self.udp.clients)
        self.assertFalse(self.udp._pending_auth)
        self.host.approval_callback.assert_not_called()

    async def test_udp_pipeline_failure_removes_reservation_and_consumes_proof(self):
        response = signed(self.password_request, await self.challenge(self.password_request), self.password)
        self.host._ensure_pipelines_started.side_effect = OSError("simulated start failure")
        with self.assertLogs(udp_server.log, level="ERROR"):
            self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.assertFalse(self.udp.clients)
        self.assertFalse(self.udp._pending_auth)
        self.assertEqual(await self.udp_auth(response), S_AUTH_FAIL)
        self.host._maybe_stop_pipelines_if_idle.assert_awaited_once()

    async def test_legacy_unattended_does_not_accept_invalid_or_incomplete_proof(self):
        self.cfg.password_public_key = ""
        self.cfg.unattended_enabled = True
        self.cfg.require_approval = False
        self.assertTrue(self.cfg.unattended_active)
        self.assertEqual(await self.udp_auth({**self.device, "public_key": []}), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth({**self.device, "proof_mode": ""}), S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth({**self.device, "signature": "00" * 64}), S_AUTH_FAIL)
        self.assertIn("auth_fail", await self.ws_auth(self.device, self.password))
        self.assertIn("auth_ok", await self.ws_auth(self.device, self.key))
        self.host.approval_callback.assert_not_called()

    async def test_udp_bounded_challenges_and_cross_transport_failure_limit(self):
        with patch.object(udp_server, "_MAX_CHALLENGES", 2):
            for port in range(18001, 18005):
                await self.challenge(self.password_request, (self.addr[0], port))
            self.assertEqual(len(self.udp._challenges), 2)
            self.assertNotIn(self.addr, self.udp._challenges)
        for _ in range(8):
            self.assertEqual(await self.udp_auth({"proof_mode": "unknown"}), S_AUTH_FAIL)
        self.assertEqual(await self.ws_auth(self.password_request, self.password), ["auth_fail"])
        self.assertFalse(self.udp.clients)
