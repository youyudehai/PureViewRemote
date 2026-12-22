"""Fresh Graph exchange followed by account-bound, local challenge reconnects."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import account_host
import account_quick
from access_keys import public_key_hex
from cloud_errors import UserSyncError
from tests import test_account_host as harness
from tests import test_signed_access as transport
from udp_proto import C_DISCONNECT, C_MOUSE_BTN, MAGIC, S_AUTH_FAIL, S_AUTH_OK
from version_info import MICROSOFT_CLIENT_ID


def enrollment(issuer, public, target=harness.HOME):
    sig = issuer.sign(f"PureViewRemote/trust/v1|{target}|{public}".encode("ascii")).hex()
    return dict(trust_key=public, trust_sig=sig)


class HostTrustTests(harness.GraphFixture, unittest.IsolatedAsyncioTestCase):
    addr = ("127.0.0.1", 18222)
    other = ("127.0.0.1", 18223)
    ws_auth = transport.SignedAccessTests.ws_auth
    udp_auth = transport.SignedAccessTests.udp_auth
    challenge = transport.SignedAccessTests.challenge
    poll_once = harness.CombinedAccessTests.poll_once

    async def asyncSetUp(self):
        await harness.CombinedAccessTests.asyncSetUp(self)
        self.grants = self.monitor.grants
        self.path = self.a.local.path.with_suffix(".host-trust.bin")
        cancel = Mock(is_set=Mock(return_value=False), wait=Mock(side_effect=self.poll_once))
        result = self.result = account_host.connect(self.b, harness.HOME, cancel)
        self.key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(result.seed))
        self.trusted = Ed25519PrivateKey.generate()
        self.public = public_key_hex(self.trusted)
        self.first = dict(proof_mode="account", public_key=public_key_hex(self.key),
                          client_name="Tablet\n", **enrollment(self.key, self.public))
        self.resume = dict(proof_mode="account", public_key=self.public)
        self.addCleanup(self.host.approval_callback.assert_not_called)

    async def enroll(self):
        self.assertIn("auth_ok", await self.ws_auth(self.first, self.key))
        self.assertIs(self.messages[1]["account_trust"], True)
        self.assertTrue(self.grants.valid(self.public))
        self.assertFalse(self.grants.valid(public_key_hex(self.key)))

    async def open_phone(self, request, key):
        """A still-connected WSS viewer, including the initial enrollment path."""
        ws = MagicMock()
        ws.request.path = "/ws"
        ws.remote_address = self.addr
        messages, queue = [], asyncio.Queue()
        hello = dict(request, type="auth", mobile_video=1, mobile_annex_b=True)
        connected = asyncio.Event()

        async def receive():
            return json.dumps(hello if not messages else transport.signed(hello, messages[-1], key))

        async def stream():
            connected.set()
            while True:
                yield await queue.get()

        ws.recv = receive
        ws.send = AsyncMock(side_effect=lambda raw: messages.append(json.loads(raw)))
        ws.__aiter__.side_effect = stream
        task = asyncio.create_task(self.host._handle_ws(ws))
        self.addCleanup(task.cancel)
        await asyncio.wait_for(connected.wait(), 2)
        self.assertIn("auth_ok", [m["type"] for m in messages])
        return task, queue, self.host.clients[ws]

    async def test_immediate_phone_reconnect_while_enrollment_session_is_still_draining(self):
        old, queue, session = await self.open_phone(self.first, self.key)
        self.assertNotEqual(session.grant.public_key, self.public)
        stopping, finish = asyncio.Event(), asyncio.Event()

        async def stop():
            if not stopping.is_set():
                stopping.set()
                await finish.wait()

        self.host._maybe_stop_pipelines_if_idle.side_effect = stop
        retry = asyncio.create_task(self.open_phone(self.resume, self.trusted))
        self.addCleanup(retry.cancel)
        await asyncio.sleep(0.02)
        self.assertFalse(retry.done())
        queue.put_nowait('{"type":"release_all"}')
        await asyncio.sleep(0)
        self.assertFalse(session.detached.is_set(), "releasing pressed keys must not log out")
        queue.put_nowait('{"type":"mobile_disconnect"}')
        queue.put_nowait('{"type":"text","text":"late input"}')
        await asyncio.wait_for(stopping.wait(), 1)
        new, close, current = await retry
        self.assertTrue(session.detached.is_set())
        self.assertFalse(old.done())
        self.assertNotIn(self.addr[0], self.host._failed_auth)
        self.host.input_ctrl.type_text.assert_not_called()
        finish.set()
        await old
        self.assertTrue(self.grants.active(self.public, current.grant.response_hash))
        close.put_nowait('{"type":"mobile_disconnect"}')
        await new
        self.assertTrue(self.grants.valid(self.public))

    async def test_busy_phone_cannot_be_replaced_or_resumed_without_proof(self):
        await self.enroll()
        old, queue, session = await self.open_phone(self.resume, self.trusted)
        hello = dict(self.resume, mobile_video=1)
        with patch.object(transport.server, "_MOBILE_DRAIN_SECONDS", .01):
            self.assertEqual(await self.ws_auth(hello, self.trusted), ["auth_fail"])
            self.assertEqual(self.messages[0]["code"], "account_unavailable")
        self.assertTrue(self.grants.active(self.public, session.grant.response_hash))
        self.assertFalse(old.done())
        retry = asyncio.create_task(self.ws_auth(hello, self.key))
        await asyncio.sleep(.02)
        queue.put_nowait('{"type":"mobile_disconnect"}')
        await old
        self.assertEqual(await retry, ["auth_challenge", "auth_fail"])
        self.assertIn("auth_ok", await self.ws_auth(hello, self.trusted))

    async def test_revoke_during_mobile_wait_cannot_revive_the_lease(self):
        await self.enroll()
        old, queue, _ = await self.open_phone(self.resume, self.trusted)
        retry = asyncio.create_task(self.ws_auth(dict(self.resume, mobile_video=1), self.trusted))
        await asyncio.sleep(.02)
        self.assertTrue(self.grants.revoke_trusted(self.public))
        queue.put_nowait('{"type":"mobile_disconnect"}')
        await old
        self.assertEqual(await retry, ["auth_fail"])
        self.assertEqual(self.messages[0]["code"], "invalid_credentials")

    async def test_windows_controller_enrolls_after_udp_ack_then_reconnects_locally(self):
        login = self.b.graph_login
        attempt = account_quick.prepare(self.b, login, self.result)
        request = {**self.first, **attempt.proof()}
        answer = transport.signed(request, await self.challenge(request), self.key)
        self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
        self.assertIs(self.last_payload["account_trust"], True)
        self.assertIsNone(account_quick.resume(self.b, login, harness.HOME))
        self.assertTrue(attempt.confirm(self.b))
        self.udp.on_datagram(MAGIC + bytes([C_DISCONNECT]), self.addr)
        with (patch.object(self.store, "read_all", side_effect=AssertionError("unexpected Graph lookup")),
              patch.object(self.box, "read", side_effect=AssertionError("unexpected Graph request"))):
            quick = account_quick.resume(self.b, login, harness.HOME)
            self.assertTrue(quick.resume)
            self.assertIsNone(quick.proof())
            self.assertNotEqual(quick.connection.seed, self.result.seed)
            key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(quick.connection.seed))
            local = dict(self.resume, public_key=public_key_hex(key))
            self.assertEqual(local["public_key"], request["trust_key"])
            answer = transport.signed(local, await self.challenge(local), key)
            self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
            self.assertIs(self.last_payload["account_trust"], True)

    async def test_trusted_udp_ack_precedes_slow_audio_startup(self):
        await self.enroll()
        # Restore the actual startup path but do not open a capture device.
        del self.host._ensure_pipelines_started
        self.host.video.start = AsyncMock()
        self.host.audio.is_running = False
        self.cfg.audio.enabled = True
        release = asyncio.Event()
        self.host.audio.start = AsyncMock(side_effect=release.wait)
        response = transport.signed(self.resume, await self.challenge(self.resume), self.trusted)
        try:
            self.assertEqual(await asyncio.wait_for(self.udp_auth(response), 2), S_AUTH_OK)
            self.assertIs(self.last_payload["account_trust"], True)
            self.host.video.start.assert_awaited_once()
        finally:
            release.set()
        await self.host._audio_start
        self.host.audio.start.assert_awaited_once()

    async def test_cloud_once_then_both_transports_without_graph_or_password(self):
        await self.enroll()
        rows = self.grants.list_trusted()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["key"], rows[0]["name"]), (self.public, "Tablet"))
        self.assertGreater(rows[0]["created"], 0)
        self.assertNotIn(self.public.encode(), self.path.read_bytes())
        for key in (self.trusted, self.key):
            self.assertNotIn(key.private_bytes_raw().hex(), repr(rows) + repr(self.box.writes))
        self.assertNotIn(self.public, repr(self.box.writes) + repr(self.a.local.read()))
        with (patch.object(self.store, "read_all", side_effect=AssertionError("unexpected Graph lookup")),
              patch.object(self.box, "read", side_effect=AssertionError("unexpected Graph request"))):
            self.assertIn("auth_ok", await self.ws_auth(self.resume, self.trusted))
            self.assertIs(self.messages[1]["account_trust"], True)
            challenge = await self.challenge(self.resume)
            answer = transport.signed(self.resume, challenge, self.trusted)
            self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
            self.assertIs(self.last_payload["account_trust"], True)
            # Lost ACK retries stay on this same socket, no new enrollment.
            self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
            self.assertEqual(await self.udp_auth(self.resume, self.other), S_AUTH_FAIL)
            self.assertEqual(self.last_payload["code"], "account_unavailable")
            self.udp.on_datagram(MAGIC + bytes([C_DISCONNECT]), self.addr)
            fresh = await self.challenge(self.resume)
            self.assertNotEqual(fresh["nonce"], challenge["nonce"])
            self.assertEqual(await self.udp_auth(answer), S_AUTH_FAIL)
            self.assertEqual(await self.ws_auth(self.resume, self.key), ["auth_challenge", "auth_fail"])
            self.assertEqual(await self.udp_auth(self.resume, ("192.0.2.2", 4000)), S_AUTH_FAIL)
            self.assertIn("auth_ok", await self.ws_auth(self.resume, self.trusted))
        self.assertEqual(self.grants.list_trusted(), rows)

    async def test_udp_enrollment_retries_and_immediate_active_revocation(self):
        answer = transport.signed(self.first, await self.challenge(self.first), self.key)
        self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
        self.assertIs(self.last_payload["account_trust"], True)
        self.assertEqual(await self.udp_auth(answer), S_AUTH_OK)
        self.assertIs(self.last_payload["account_trust"], True)
        self.assertEqual(self.grants.trusted_count(), 1)
        self.assertTrue(self.grants.revoke_trusted(self.public))
        self.udp.on_datagram(MAGIC + bytes([C_MOUSE_BTN, 1, 1]), self.addr)
        self.host.input_ctrl.mouse_button.assert_not_called()
        self.assertFalse(self.udp.clients)
        self.assertEqual(self.grants.list_trusted(), [])
        self.assertEqual(await self.udp_auth(self.resume), S_AUTH_FAIL)
        self.assertEqual(self.last_payload["code"], "invalid_credentials")

    async def test_revoke_blocks_pending_resume_and_other_sessions(self):
        await self.enroll()
        first = transport.signed(self.resume, await self.challenge(self.resume), self.trusted)
        second = transport.signed(self.resume, await self.challenge(self.resume, self.other), self.trusted)
        self.assertEqual(await self.udp_auth(first), S_AUTH_OK)
        self.assertTrue(self.grants.revoke_trusted(self.public))
        self.udp.on_datagram(MAGIC + bytes([C_MOUSE_BTN, 1, 1]), self.addr)
        self.host.input_ctrl.mouse_button.assert_not_called()
        self.assertFalse(self.udp.clients)
        self.assertEqual(await self.udp_auth(second, self.other), S_AUTH_FAIL)
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])
        self.assertEqual(self.messages[0]["code"], "invalid_credentials")

    async def test_only_an_authenticated_one_time_key_may_enroll_a_distinct_key(self):
        self.assertIn("auth_fail", await self.ws_auth(self.first, self.trusted))
        self.assertFalse(self.grants.list_trusted())
        for proof in ({"trust_sig": "ab" * 64}, {"trust_key": "00" * 32},
                      enrollment(self.key, self.public, harness.WORK),
                      enrollment(self.key, public_key_hex(self.key)), {"trust_sig": 1}):
            self.grants.issue(self.monitor.epoch, public_key_hex(self.key))
            self.assertIn("auth_ok", await self.ws_auth({**self.first, **proof}, self.key))
            self.assertNotIn("account_trust", self.messages[1])
            self.assertFalse(self.grants.list_trusted())
        self.grants.issue(self.monitor.epoch, public_key_hex(self.key))
        await self.enroll()
        extra = public_key_hex(Ed25519PrivateKey.generate())
        nested = dict(self.resume, **enrollment(self.trusted, extra))
        self.assertIn("auth_ok", await self.ws_auth(nested, self.trusted))
        self.assertFalse(self.grants.valid(extra))
        self.assertEqual(self.grants.trusted_count(), 1)

    async def test_service_restart_requires_verified_scope_but_preserves_keys(self):
        await self.enroll()
        old_answer = transport.signed(self.resume, await self.challenge(self.resume), self.trusted)
        self.monitor.update()
        self.assertFalse(self.grants.valid(self.public))
        self.assertEqual(self.grants.list_trusted()[0]["key"], self.public)
        self.assertTrue(self.schedule())
        self.assertFalse(self.grants.valid(self.public))
        self.poll()
        self.assertTrue(self.grants.valid(self.public))
        self.assertEqual(await self.udp_auth(old_answer), S_AUTH_FAIL)
        self.assertIn("auth_ok", await self.ws_auth(self.resume, self.trusted))
        self.cfg.easytier.network_secret = "different"
        self.poll()
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])

    async def test_revoked_while_stopped_cannot_return_after_server_restart(self):
        await self.enroll()
        self.monitor.update()
        self.assertTrue(self.grants.revoke_trusted(self.public))
        self.assertTrue(self.schedule())
        self.poll()
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])

    async def test_new_login_even_with_same_microsoft_identity_never_inherits_trust(self):
        await self.enroll()
        self.a.unlink()
        self.assertEqual(await self.ws_auth(self.resume, self.trusted), ["auth_challenge", "auth_fail"])
        self.a.setup_account("account_graph", MICROSOFT_CLIENT_ID, harness.HOME)
        self.assertTrue(self.schedule())
        self.poll()
        self.assertFalse(self.grants.list_trusted())
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])

    async def test_logout_clears_protected_file_and_active_trust(self):
        await self.enroll()
        self.monitor.update()
        self.grants.clear_trusted(self.a)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.grants.list_trusted())
        self.assertFalse(self.grants.valid(self.public))

    async def test_corrupt_storage_fails_closed_and_cloud_credential_stays_single_use(self):
        self.path.write_bytes(b"bad-dpapi-data")
        self.assertIn("auth_ok", await self.ws_auth(self.first, self.key))
        self.assertNotIn("account_trust", self.messages[1])
        self.assertFalse(self.grants.list_trusted())
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])
        self.assertEqual(await self.ws_auth(self.first), ["auth_fail"])
        self.grants.clear_trusted(self.a)
        self.assertFalse(self.path.exists())

    async def test_host_startup_or_graph_outage_never_evicts_a_trusted_key(self):
        await self.enroll()
        self.monitor.update()
        self.assertTrue(self.schedule())
        self.assertEqual(await self.udp_auth(self.resume), S_AUTH_FAIL)
        self.assertEqual(self.last_payload["code"], "account_unavailable")
        self.poll()
        self.assertIn("auth_ok", await self.ws_auth(self.resume, self.trusted))
        with patch.object(self.box, "read", side_effect=UserSyncError("Graph failure")):
            self.poll()
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])
        self.assertEqual(self.messages[0]["code"], "account_unavailable")
        self.poll()
        self.assertIn("auth_ok", await self.ws_auth(self.resume, self.trusted))

    async def test_invalid_or_deleted_host_blocks_trusted_reconnect(self):
        await self.enroll()
        with patch.object(self.box, "read", side_effect=UserSyncError("private profile unavailable")):
            self.poll()
        self.assertFalse(self.grants.valid(self.public))
        self.poll()
        self.assertTrue(self.grants.valid(self.public))
        self.b.refresh(target=harness.HOME, label=None)
        self.poll()
        self.assertFalse(self.grants.valid(self.public))
        self.assertEqual(await self.ws_auth(self.resume), ["auth_fail"])
