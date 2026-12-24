"""Offline policy checks. All clients, input devices, encoders and prompts are fakes."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from config import AppConfig
from udp_proto import S_AUTH_FAIL, S_AUTH_OK, S_AUTH_PENDING
from tests import desktop_imports

with desktop_imports():
    import server
    import start


def opted_in():
    cfg = AppConfig(pin="TestOnlyCode012345", token_secret="x" * 64,
                    require_approval=False, unattended_enabled=True)
    cfg.ensure_secrets()
    return cfg


class ConfigPolicyTests(unittest.TestCase):
    def test_defaults_and_legacy_migrate_to_attended(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            self.assertTrue(AppConfig.load(path).require_approval)
            cfg = opted_in()
            cfg.save(path)
            self.assertTrue(AppConfig.load(path).unattended_active)
            raw = json.loads(path.read_text(encoding="utf-8"))
            for changes in (
                {"unattended_enabled": None}, {"unattended_enabled": 1},
                {"require_approval": 0}, {"require_approval": "false"},
                {"require_approval": True}, {"pin": "123456"}, {"pin": "ü" * 18},
                {"pin": 12345678901234567}, {"token_secret": ""},
                {"token_secret": "too-short"},
            ):
                with self.subTest(fields=list(changes)):
                    data = {**raw, **changes}
                    if data["unattended_enabled"] is None:
                        del data["unattended_enabled"]  # Original legacy format.
                    path.write_text(json.dumps(data), encoding="utf-8")
                    loaded = AppConfig.load(path)
                    self.assertFalse(loaded.unattended_active)
                    self.assertTrue(loaded.require_approval)
                    persisted = json.loads(path.read_text(encoding="utf-8"))
                    self.assertIs(persisted["unattended_enabled"], False)
                    self.assertIs(persisted["require_approval"], True)

    def test_empty_or_malformed_credentials_fail(self):
        blank = AppConfig()
        self.assertFalse(blank.verify_pin_or_token(pin=" ", token=blank.make_pair_token()))
        cfg = opted_in()
        self.assertFalse(cfg.verify_pin_or_token(pin="错误", token="非令牌"))
        self.assertFalse(cfg.verify_pin_or_token(pin=None, token=123))
        self.assertFalse(cfg.verify_pin_or_token(pin=""))


class AccessPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = opted_in()
        self.cfg.require_approval = True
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
        self.host.video.is_running = False
        self.host.video.init_info = None
        self.host.audio.meta = {}
        self.udp = self.host.udp
        self.udp._send_json = Mock()
        self.addr = ("127.0.0.1", 18001)

    async def ws_auth(self, closed=None, **credentials):
        ws = MagicMock()
        ws.request.path = "/ws"
        ws.remote_address = self.addr
        ws.recv = AsyncMock(return_value=json.dumps({"type": "auth", **credentials}))
        ws.send = AsyncMock()
        ws.close = AsyncMock()
        ws.wait_closed = (closed or asyncio.Event()).wait
        await self.host._handle_ws(ws)
        return [json.loads(call.args[0])["type"] for call in ws.send.await_args_list]

    async def udp_auth(self, **credentials):
        await self.udp._handle_auth(self.addr, json.dumps(credentials).encode())
        return self.udp._send_json.call_args.args[1]

    async def test_update_reservation_serializes_host_admissions(self):
        gate = self.host.update_gate
        self.host.approval_callback = AsyncMock(return_value=True)
        self.assertTrue(gate.reserve(0, self.host))
        self.assertNotIn("auth_ok", await self.ws_auth(pin=self.cfg.pin))
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_FAIL)
        self.host.approval_callback.assert_not_called()
        gate.release()
        self.assertIn("auth_ok", await self.ws_auth(pin=self.cfg.pin))
        self.assertFalse(gate.reserve(0, self.host))  # a session began and ended
        self.assertTrue(gate.reserve(gate.epoch, self.host))
        gate.release()
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_OK)
        self.assertFalse(gate.reserve(gate.epoch, self.host))

    async def test_no_callback_no_entry(self):
        self.assertIn("auth_fail", await self.ws_auth(pin=self.cfg.pin))
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_FAIL)
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_prompt_only_follows_correct_credentials(self):
        self.host.approval_callback = AsyncMock(return_value=True)
        self.assertNotIn("auth_ok", await self.ws_auth(pin="wrong"))
        self.assertEqual(await self.udp_auth(pin="wrong"), S_AUTH_FAIL)
        self.host.approval_callback.assert_not_called()
        types = await self.ws_auth(token=self.cfg.make_pair_token())
        self.assertEqual(types[:2], ["auth_pending", "auth_ok"])
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_OK)
        self.assertEqual(self.host.approval_callback.await_count, 2)

    async def test_unattended_still_requires_current_credentials(self):
        self.cfg.require_approval = False
        self.host.approval_callback = AsyncMock(return_value=False)
        self.assertIn("auth_fail", await self.ws_auth())
        self.assertEqual(await self.udp_auth(token="invalid"), S_AUTH_FAIL)
        self.assertEqual((await self.ws_auth(pin=self.cfg.pin))[0], "auth_ok")
        self.assertEqual(await self.udp_auth(token=self.cfg.make_pair_token()), S_AUTH_OK)
        self.assertEqual(await self.udp_auth(pin="invalid"), S_AUTH_FAIL)
        self.host.approval_callback.assert_not_called()

    async def test_rotation_while_approval_pending_rejects_both_transports(self):
        async def rotate(*_):
            self.cfg.pin += "a"
            return True
        self.host.approval_callback = rotate
        self.assertIn("auth_fail", await self.ws_auth(pin=self.cfg.pin))
        self.assertEqual(await self.udp_auth(token=self.cfg.make_pair_token()), S_AUTH_FAIL)
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_revoke_opt_in_during_network_probe(self):
        self.cfg.require_approval = False

        async def probe():
            self.cfg.unattended_enabled = False
            return {}

        self.host._get_state_payload = probe
        self.assertIn("auth_fail", await self.ws_auth(pin=self.cfg.pin))
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_udp_retries_share_prompt_and_honor_denial(self):
        prompted = asyncio.Event()
        denied = asyncio.Event()

        async def prompt(*_):
            prompted.set()
            await denied.wait()
            return False

        self.host.approval_callback = AsyncMock(side_effect=prompt)
        request = asyncio.create_task(self.udp_auth(pin=self.cfg.pin))
        await asyncio.wait_for(prompted.wait(), timeout=1)
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_PENDING)
        denied.set()
        self.assertEqual(await request, S_AUTH_FAIL)
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_FAIL)
        self.host.approval_callback.assert_awaited_once()
        self.assertFalse(self.udp.clients)

    async def test_timeout_fails_closed(self):
        self.host.approval_callback = AsyncMock(side_effect=asyncio.TimeoutError)
        self.assertIn("auth_fail", await self.ws_auth(pin=self.cfg.pin))
        self.assertEqual(await self.udp_auth(pin=self.cfg.pin), S_AUTH_FAIL)
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_closing_browser_dismisses_approval(self):
        pending = asyncio.Event()
        closed = asyncio.Event()
        dismissed = asyncio.Event()

        async def prompt(*_):
            pending.set()
            try:
                await asyncio.Event().wait()
            finally:
                dismissed.set()

        self.host.approval_callback = prompt
        request = asyncio.create_task(self.ws_auth(closed=closed, pin=self.cfg.pin))
        await asyncio.wait_for(pending.wait(), 1)
        closed.set()
        self.assertNotIn("auth_ok", await asyncio.wait_for(request, 1))
        self.assertTrue(dismissed.is_set())
        self.assertFalse(self.host._pending_approvals)

    async def test_pause_cancels_pending_prompt(self):
        pending = asyncio.Event()

        async def prompt(*_):
            pending.set()
            await asyncio.Event().wait()

        self.host.approval_callback = prompt
        self.host.video.stop = AsyncMock()
        self.host.audio.stop = AsyncMock()
        self.host.easytier.stop = AsyncMock()
        request = asyncio.create_task(self.ws_auth(pin=self.cfg.pin))
        await asyncio.wait_for(pending.wait(), 1)
        await self.host.stop()
        self.assertIn("auth_fail", await asyncio.wait_for(request, 1))
        self.assertFalse(self.host._pending_approvals)
        self.host._ensure_pipelines_started.assert_not_awaited()

    async def test_web_cannot_edit_host_credentials(self):
        before = (self.cfg.pin, self.cfg.easytier.network_name, self.cfg.easytier.network_secret)
        session = server.ClientSession(ws=AsyncMock(), remote_ip=self.addr[0])
        await self.host._handle_json_message(session, '{"type":"action","action":"pin_update","pin":"123456"}')
        await self.host._handle_json_message(session, '{"type":"set_easytier","network_name":"x","network_secret":"y"}')
        self.assertEqual((self.cfg.pin, self.cfg.easytier.network_name, self.cfg.easytier.network_secret), before)
        self.host.easytier.restart.assert_not_called()

    async def test_cli_without_interactive_terminal_denies(self):
        with patch.object(start.sys, "stdin", None):
            self.assertFalse(await start._approve_in_console("test", self.addr[0]))
