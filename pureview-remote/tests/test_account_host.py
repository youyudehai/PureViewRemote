"""Private app-folder integration without a network, real user data or persisted keys."""
import asyncio
import base64
import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import password_key, public_key_hex
import account_host
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, SyncService
from config import AppConfig
from tests import test_signed_access as transport
from udp_proto import C_MOUSE_BTN, MAGIC, S_AUTH_OK
from version_info import MICROSOFT_CLIENT_ID

HOME, WORK = "12345678", "45678912"


class Slot:
    def __init__(self):
        self.item = ("", "")
        self.file_id = "Doc!1"
        self.writes = []
        self.sent = threading.Event()

    def verify_root(self):
        pass

    def read(self, previous=""):
        return None if previous and previous == self.item[1] else self.item

    def write(self, text, tag):
        if tag != self.item[1]:
            raise UserSyncError("conflict")
        self.writes.append(text)
        self.item = (text, f'"{len(self.writes)}"')
        if text.startswith("ask|"):
            self.sent.set()
        return self.item[1]

    def delete(self, tag):
        if tag != self.item[1]:
            raise UserSyncError("conflict")
        self.item = ("", "")


class HostTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda b, protect: b[::-1]))
        self.box = Slot()
        self.mail = self.enterContext(patch("account_mailbox.Mailbox", return_value=self.box))
        self.records = {}
        self.store = Mock(_folder="App!123", read_all=self.records.copy, put=self.records.__setitem__)
        self.enterContext(patch("onedrive_graph.GraphStore", return_value=self.store))
        login = Mock(home_id="owner", username="test@example.invalid")
        login.serialize.return_value = "synthetic"
        self.enterContext(patch("onedrive_auth.MicrosoftLogin", return_value=login))
        self.a = SyncService(HOME, LocalProfile(path / "a.bin"))
        self.b = SyncService(WORK, LocalProfile(path / "b.bin"))
        for svc in (self.a, self.b):
            svc.setup_account("account_graph", MICROSOFT_CLIENT_ID, svc.did)
        self.app = SimpleNamespace(host=Mock(running=True),
                                   config=AppConfig(device_id=HOME, pin="fixture",
                                                    cert_spki_pin=base64.b64encode(b"x"*32).decode()))
        self.monitor = account_host.Monitor(self.app)
        self.addCleanup(self.monitor.update)

    def test_real_worker_to_worker_request_and_offline_revocation(self):
        self.assertIsNone(account_host.connect(self.b, HOME, threading.Event()))
        self.assertFalse(self.a.state.access_epoch)
        self.a.toggle_account_access(True, lambda: None)
        self.a.load()
        self.assertTrue(self.a.state.access_epoch)
        # Wake on the first write to avoid depending on the real poll interval.
        answers = []
        def controller():
            answers.append(account_host.connect(self.b, HOME, threading.Event()))
        worker = threading.Thread(target=controller, daemon=True)
        worker.start()
        self.assertTrue(self.box.sent.wait(3))
        self.monitor.update(self.a)
        worker.join(6)
        self.assertFalse(worker.is_alive())
        self.assertEqual(self.monitor.warning, "")
        result, = answers
        self.assertEqual(result.did, HOME)
        public = public_key_hex(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(result.seed)))
        grants = self.app.config.account_grants
        self.assertIs(copy.deepcopy(self.app.config).account_grants, grants)
        self.assertTrue(grants.consume(public))
        self.assertFalse(grants.consume(public))
        self.assertTrue(grants.active(public))
        self.monitor.update()
        self.assertFalse(grants.active(public))
        self.mail.side_effect = OSError()
        self.assertIn("已在本机关闭", self.a.toggle_account_access(False, lambda: None))
        self.a.load()
        self.assertFalse(self.a.state.access_epoch)
        for secret in (result.mesh, result.seed):
            self.assertNotIn(secret, repr(self.a.local.read()) + repr(self.b.local.read()) + repr(self.box.writes))

    def test_switching_account_or_removing_host_cannot_restore_consent(self):
        self.a.toggle_account_access(True, lambda: None)
        actor = account_host.LiveAccount(self.a, HOME, self.a.state.access_epoch)
        actor.check()
        self.b.refresh(target=HOME, label=None)
        with self.assertRaises(UserSyncError):
            actor.check()
        self.a.refresh()
        self.assertFalse(self.a.state.access_epoch)
        self.a.refresh(target=HOME, label="added again")
        self.assertFalse(self.a.state.access_epoch)
        self.a.unlink()
        with self.assertRaises(UserSyncError):
            actor.current()

    def test_neither_cached_list_nor_non_graph_login_or_invalid_file_can_enable(self):
        self.box.item = ("not-ours", '"one"')
        with self.assertRaises(UserSyncError):
            self.a.toggle_account_access(True, lambda: None)
        self.assertFalse(self.a.state.access_epoch)
        self.assertFalse(self.box.writes)
        self.b.unlink()
        with self.assertRaises(UserSyncError):
            account_host.connect(self.b, HOME, threading.Event())
        with self.assertRaises(UserSyncError):
            self.b.toggle_account_access(True, lambda: None)

    def test_grant_expires_and_revocation_race_cannot_publish(self):
        grants = self.monitor.grants
        grants.reset("opt-in")
        with patch("account_host.time.monotonic", return_value=1):
            grants.issue("opt-in", "a")
        with patch("account_host.time.monotonic", return_value=91):
            self.assertFalse(grants.valid("a"))
            self.assertFalse(grants.consume("a"))
        grants.reset()
        with self.assertRaises(UserSyncError):
            grants.issue("opt-in", "b")


class CombinedAccessTests(unittest.IsolatedAsyncioTestCase):
    """One real password setup, Graph enrollment and server for all three paths."""
    addr = ("127.0.0.1", 18001)
    password_request = {"proof_mode": "password"}
    ws_auth = transport.SignedAccessTests.ws_auth
    udp_auth = transport.SignedAccessTests.udp_auth
    challenge = transport.SignedAccessTests.challenge

    async def asyncSetUp(self):
        from tests.test_access_keys import gui_app

        HostTests.setUp(self)
        self.cfg = self.app.config
        self.cfg.ensure_secrets()
        engine = gui_app._HostEngine.__new__(gui_app._HostEngine)
        engine.config, engine.running, engine.server = self.cfg, False, None
        engine._settings_lock, engine.on_state_change = asyncio.Lock(), Mock()
        password = "Offline-fixture01"
        with patch.object(gui_app, "CONFIG_PATH", self.a.local.path.with_name("host.json")):
            await engine._change_access_async(True, password=password)
        self.password = await asyncio.to_thread(password_key, password, HOME)
        self.pin = {"pin": self.cfg.pin}
        self.a.toggle_account_access(True, lambda: None)
        with patch.object(threading.Thread, "start"):  # Poll deterministically at each client request.
            self.monitor.update(self.a)
        server = transport.server
        with (patch.object(server, "WindowsInputController"), patch.object(server, "EasyTierManager"),
              patch.object(server, "VideoEncoderPipeline"), patch.object(server, "AudioStreamer")):
            self.app.host.server = self.host = server.PureViewServer(self.cfg, config_path=None)
        self.host._get_state_payload = AsyncMock(return_value={})
        self.host._build_viewer_state = Mock(return_value={})
        self.host._ensure_pipelines_started = AsyncMock()
        self.host._maybe_stop_pipelines_if_idle = AsyncMock()
        self.host.approval_callback = AsyncMock(return_value=True)
        self.host.video.is_running, self.host.video.init_info, self.host.audio.meta = False, None, {}
        self.udp = self.host.udp
        self.udp._send_json = Mock()
        self.addAsyncCleanup(self.udp.stop)

    def poll_once(self, _delay):
        stop = Mock()
        stop.wait.side_effect = [False, True]
        stop.is_set.return_value = False
        self.monitor._poll(self.a, self.monitor.epoch, stop, None)
        if self.monitor.warning:
            raise UserSyncError(self.monitor.warning)
        self.assertTrue(self.box.item[0].startswith("ok|"))

    async def check_local_access(self):
        self.assertTrue(self.cfg.password_active)
        self.assertTrue(self.cfg.require_approval)
        self.assertFalse(self.cfg.unattended_active)
        self.host.approval_callback.reset_mock()
        self.assertEqual(await self.ws_auth({"pin": "invalid"}), ["auth_fail"])
        self.assertEqual(await self.ws_auth(self.password_request, Ed25519PrivateKey.generate()),
                         ["auth_challenge", "auth_fail"])
        self.assertIn("auth_ok", await self.ws_auth(self.password_request, self.password))
        self.host.approval_callback.assert_not_called()
        self.host.approval_callback.return_value = False
        self.assertEqual(await self.ws_auth(self.pin), ["auth_pending", "auth_fail"])
        self.host.approval_callback.return_value = True
        self.assertEqual((await self.ws_auth(self.pin))[:2], ["auth_pending", "auth_ok"])
        self.assertEqual(self.host.approval_callback.await_count, 2)

    async def test_parallel_logins_and_revocation_only_removes_same_account(self):
        cancel = Mock(is_set=Mock(return_value=False), wait=Mock(side_effect=self.poll_once))
        result = account_host.connect(self.b, HOME, cancel)
        self.assertEqual(result.mesh, self.cfg.easytier.network_secret)
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(result.seed))
        account = {"proof_mode": "account", "public_key": public_key_hex(key)}
        for port, request, signing in ((18001, account, key), (18002, self.password_request, self.password)):
            addr = ("127.0.0.1", port)
            response = transport.signed(request, await self.challenge(request, addr), signing)
            self.assertEqual(await self.udp_auth(response, addr), S_AUTH_OK)
        self.host.approval_callback.assert_not_called()
        self.assertEqual(await self.udp_auth(self.pin, ("127.0.0.1", 18003)), S_AUTH_OK)
        self.host.approval_callback.assert_awaited_once()
        self.assertCountEqual([c.grant.policy for c in self.udp.clients.values()],
                              ["account", "password", "approval"])
        self.a.toggle_account_access(False, lambda: None)
        self.monitor.update(self.a)
        for addr in list(self.udp.clients):
            self.udp.on_datagram(MAGIC + bytes([C_MOUSE_BTN, 1, 1]), addr)
        self.assertEqual(self.host.input_ctrl.mouse_button.call_count, 2)
        self.assertCountEqual([c.grant.policy for c in self.udp.clients.values()], ["password", "approval"])
        self.assertEqual(await self.ws_auth(account), ["auth_fail"])
        await self.check_local_access()

    async def test_failed_graph_check_neither_issues_a_key_nor_blocks_local_credentials(self):
        def fail_host_check(delay):
            with patch.object(self.store, "read_all", side_effect=UserSyncError("Graph unavailable")):
                self.poll_once(delay)

        cancel = Mock(is_set=Mock(return_value=False), wait=Mock(side_effect=fail_host_check))
        with self.assertRaisesRegex(UserSyncError, "Graph unavailable"):
            account_host.connect(self.b, HOME, cancel)
        self.assertTrue(self.a.state.access_epoch)
        self.assertTrue(self.box.item[0].startswith("ask|"))
        account = {"proof_mode": "account", "public_key": public_key_hex(self.password)}
        self.assertEqual(await self.ws_auth(account), ["auth_fail"])
        await self.check_local_access()
