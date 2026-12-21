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
from cloud_sync import LocalProfile, Snapshot, SyncService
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
        raise AssertionError("Service changes must not delete cloud files")


class GraphFixture:
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda b, protect: b[::-1]))
        self.box = Slot()
        self.mail = self.enterContext(patch("account_mailbox.Mailbox", return_value=self.box))
        self.records = {}
        self.store = Mock(_folder="App!123", read_all=lambda **_: self.records.copy(), put=self.records.__setitem__)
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

    def schedule(self):
        with patch.object(threading.Thread, "start") as start:
            self.monitor.update(self.a)
            return start.called

    def poll(self, iterations=1):
        run = self.monitor._run
        with patch.object(run.stop, "wait", side_effect=[False] * iterations + [True]) as wait:
            self.monitor._poll(self.a, run, None)
            return [call.args[0] for call in wait.call_args_list]


class HostTests(GraphFixture, unittest.TestCase):
    def test_host_ready_check_needs_running_process_but_no_cli_diagnostics(self):
        from easytier_mgr import EasyTierManager
        manager = EasyTierManager(self.app.config.easytier)
        self.app.host.server.easytier = manager
        manager._proc = SimpleNamespace(returncode=None)
        self.assertTrue(self.schedule())
        with patch.object(manager, "_query_cli_json") as cli, patch.object(manager, "get_status") as diagnostics:
            self.assertEqual(self.poll(iterations=2), [0, 4, 4])
            self.assertTrue(self.monitor.ready)
            manager._proc.returncode = 0
            with self.assertRaises(UserSyncError):
                self.monitor._check_host(self.monitor._run)
            manager._proc = None
            with self.assertRaises(UserSyncError):
                self.monitor._check_host(self.monitor._run)
            manager._external_running = True
            self.monitor._check_host(self.monitor._run)
            diagnostics.assert_not_called()
            cli.assert_not_called()

    def test_existing_login_starts_in_background_and_stops_offline(self):
        self.assertIsNone(account_host.connect(self.b, HOME, threading.Event()))
        self.a.load()  # Existing user, no stored epoch and no toggle.
        first_poll, original = threading.Event(), self.box.read

        def read(previous=""):
            if previous:
                first_poll.set()
                self.box.sent.wait(4)
            return original(previous)

        self.box.read = read
        self.monitor.update(self.a)
        self.assertTrue(first_poll.wait(4))
        result = account_host.connect(self.b, HOME, threading.Event())
        self.assertTrue(self.monitor.ready, self.monitor.warning)
        self.assertEqual(result.did, HOME)
        public = public_key_hex(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(result.seed)))
        grants = self.app.config.account_grants
        self.assertIs(copy.deepcopy(self.app.config).account_grants, grants)
        self.assertTrue(grants.consume(public))
        self.assertFalse(grants.consume(public))
        self.assertTrue(grants.active(public))
        self.mail.side_effect = OSError()
        self.app.host.running = False
        self.monitor.update(self.a)
        self.assertFalse(self.monitor.epoch)
        self.assertFalse(grants.active(public))
        for secret in (result.mesh, result.seed):
            self.assertNotIn(secret, repr(self.a.local.read()) + repr(self.b.local.read()) + repr(self.box.writes))

    def test_new_login_and_each_service_restart_issue_distinct_runtime_markers(self):
        self.app.host.running = False
        self.assertFalse(self.schedule())
        self.app.host.running = True
        self.assertTrue(self.schedule())
        self.assertFalse(self.monitor.ready)
        self.assertFalse(self.box.writes)
        self.poll()
        first = self.monitor.epoch
        self.assertEqual(self.box.writes, ["open|" + first])
        self.assertTrue(self.monitor.ready)
        self.assertFalse(self.schedule())  # A routine refresh does not rotate the epoch.
        self.assertNotIn(first, repr(self.a.local.read()))
        self.monitor.grants.issue(first, "pending")
        self.app.host.server = Mock()
        self.assertTrue(self.schedule())
        self.assertFalse(self.monitor.grants.valid("pending"))
        self.poll()
        self.assertNotEqual(first, self.monitor.epoch)
        self.assertEqual(self.box.writes[-1], "open|" + self.monitor.epoch)
        with self.assertRaises(UserSyncError):
            self.monitor.grants.issue(first, "stale")

    def test_retire_v1_metadata_without_reusing_epoch_or_processing_old_request(self):
        old = "ad" * 16
        self.a.local.write(dict(self.a.local.read(), access_host=HOME, access_epoch=old,
                                access_file="old", access_folder="App!123"))
        self.a.load()
        self.box.item = (f"ask|{old}|" + "ab"*32, '"old"')
        self.schedule()
        self.poll()
        self.assertNotEqual(self.monitor.epoch, old)
        self.assertEqual(self.box.writes, ["open|" + self.monitor.epoch])
        self.assertEqual(self.monitor._run.file_id, "Doc!1")
        self.a.refresh()
        self.assertFalse(any(k.startswith("access_") for k in self.a.local.read()))

    def test_removing_host_or_switching_account_revokes_local_access(self):
        self.schedule()
        self.poll()
        first = self.monitor.epoch
        actor = account_host.LiveAccount(self.a, HOME)
        actor.check()
        self.b.refresh(target=HOME, label=None)
        with self.assertRaises(UserSyncError):
            actor.check()
        self.a.refresh()
        self.assertFalse(self.schedule())
        self.assertFalse(self.monitor.epoch)
        self.a.refresh(target=HOME, label="added again")
        self.assertTrue(self.schedule())
        self.assertNotEqual(first, self.monitor.epoch)
        self.monitor.grants.issue(self.monitor.epoch, "pending")
        self.a.unlink()
        self.monitor.update(self.a)
        self.assertFalse(self.monitor.grants.valid("pending"))
        with self.assertRaises(UserSyncError):
            actor.current()

    def test_no_automatic_registration_from_directory_only_or_unlinked_profiles(self):
        for mode in ("account_folder", "shared", "graph", "folder", ""):
            self.a.state = Snapshot(mode=mode, items={HOME: "cached"})
            self.assertFalse(self.schedule())
            with self.assertRaises(UserSyncError):
                account_host.LiveAccount(self.a, HOME)
        self.a.load()
        self.a.unlink()
        self.assertFalse(self.schedule())
        self.mail.assert_not_called()
        with self.assertRaises(UserSyncError):
            account_host.connect(self.a, WORK, threading.Event())

    def test_failed_cloud_check_retries_in_background_without_trusting_cache(self):
        self.schedule()
        with patch.object(self.store, "read_all",
                          side_effect=[UserSyncError("busy", retry_after=37), self.records.copy()]):
            self.assertEqual(self.poll(iterations=2), [0, 37, 4])
        self.assertTrue(self.monitor.ready, self.monitor.warning)
        self.assertEqual(self.box.writes, ["open|" + self.monitor.epoch])

    def test_switched_account_during_registration_does_not_publish(self):
        self.schedule()
        with patch.object(self.box, "verify_root", side_effect=self.a.unlink):
            self.poll()
        self.assertFalse(self.monitor.ready)
        self.assertFalse(self.box.writes)
        with self.assertRaises(UserSyncError):
            self.monitor.grants.issue(self.monitor.epoch, "stale")

    def test_no_overwrite_on_shared_root_or_unrecognized_file(self):
        self.schedule()
        with patch.object(self.box, "verify_root", side_effect=UserSyncError("AC-SHARE")):
            self.poll()
        self.assertFalse(self.monitor.ready)
        self.assertFalse(self.box.writes)
        self.box.item = ("not-ours", '"one"')
        self.poll()
        self.assertFalse(self.monitor.ready)
        self.assertFalse(self.box.writes)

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


class CombinedAccessTests(GraphFixture, unittest.IsolatedAsyncioTestCase):
    """One real password setup, Graph enrollment and server for all three paths."""
    addr = ("127.0.0.1", 18001)
    password_request = {"proof_mode": "password"}
    ws_auth = transport.SignedAccessTests.ws_auth
    udp_auth = transport.SignedAccessTests.udp_auth
    challenge = transport.SignedAccessTests.challenge

    async def asyncSetUp(self):
        from tests.test_access_keys import gui_app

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
        self.assertTrue(self.schedule())
        self.poll()
        self.assertTrue(self.monitor.ready, self.monitor.warning)

    def poll_once(self, _delay):
        self.poll()
        if self.monitor.warning:
            raise UserSyncError(self.monitor.warning)
        self.assertTrue(self.box.item[0].startswith("ok|"))

    async def test_mobile_password_and_approved_pin_keep_their_authority_without_browser_probe(self):
        request = {**self.password_request, "mode": "webcodecs", "mobile_video": 1}
        invalid = Ed25519PrivateKey.generate()
        self.assertEqual(await self.ws_auth(request, invalid), ["auth_challenge", "auth_fail"])
        self.host._build_viewer_state.assert_not_called()
        self.assertIn("auth_ok", await self.ws_auth(request, self.password))
        self.host.approval_callback.assert_not_awaited()
        self.assertEqual((await self.ws_auth({**self.pin, "mobile_video": 1}))[:2],
                         ["auth_pending", "auth_ok"])
        self.host.approval_callback.assert_awaited_once()
        self.assertEqual(self.host._build_viewer_state.call_count, 2)
        self.host._get_state_payload.assert_not_awaited()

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
        self.a.unlink()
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
        self.assertTrue(self.monitor.epoch)
        self.assertTrue(self.box.item[0].startswith("ask|"))
        account = {"proof_mode": "account", "public_key": public_key_hex(self.password)}
        self.assertEqual(await self.ws_auth(account), ["auth_fail"])
        await self.check_local_access()


class GraphExchangeTests(unittest.TestCase):
    """Real GraphStore and Mailbox against an offline, conditional host reply."""

    def setUp(self):
        from tests import test_account_mailbox as fixtures
        from cloud_directory import account_seal
        from onedrive_graph import GraphStore
        import requests

        self.f = fixtures
        self.cancel = threading.Event()
        self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda b, protect: b[::-1]))
        login = Mock(home_id="owner")
        login.token.return_value = fixtures.TOKEN
        self.enterContext(patch("onedrive_auth.MicrosoftLogin", return_value=login))
        self.http = self.enterContext(patch.object(requests.Session, "request", autospec=True,
                                                   side_effect=self.simulate))
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.service = SyncService(WORK, LocalProfile(path / "user.bin"))
        writer = "a" * 32
        self.name = "pva1-" + writer + ".pvlist"
        records = {HOME: {"seq": 1, "label": "家"}}
        self.service.local.write(dict(writer="b" * 32, location=MICROSOFT_CLIENT_ID, account="fixture",
                                      identity="owner", mode="account_graph", cache="cache", checked=0,
                                      records=records, sources=[self.name]))
        self.service.load()
        self.record = account_seal(writer, records)
        self.version = fixtures.ONE
        self.body = fixtures.OPEN
        self.owner = fixtures.USER
        self.grants = account_host.Grants()
        self.grants.reset(fixtures.EPOCH)
        self.before_write = None
        self.lookups = 0
        self.service._login = login
        self.service._store = GraphStore(login.token, account=True)
        self.service._store.read_all()  # A successful UI refresh from the current login.
        self.http.reset_mock()

    def simulate(self, pool, method, url, **options):
        from account_access import respond
        f = self.f
        self.assertFalse(pool.trust_env)
        self.assertEqual(options["headers"]["Authorization"], "Bearer " + f.TOKEN)
        path = url.split("?")[0]
        if path == f.DRIVE + "special/approot":
            return f.reply({"id": f.FOLDER, "folder": {}, "shared": f.SHARED})
        if path == f.DRIVE + "items/" + f.FOLDER + "/children":
            return f.reply({"value": [dict(id="A!3", name=self.name, file={}, size=len(self.record),
                                           eTag=f.ONE, cTag=f.ONE)]})
        if path == f.DRIVE + "items/A!3/content":
            return f.reply(self.record)
        if path == f.PATH:
            self.lookups += 1
            if self.lookups == 2 and self.before_write:
                self.before_write()
            return f.info(self.body, eTag=self.version, lastModifiedBy=self.owner)
        if path == f.FILE + "/content":
            if method == "GET":
                return f.reply(self.body.encode())
            self.assertEqual(method, "PUT")
            self.assertEqual(options["headers"]["If-Match"], self.version)
            cfg = AppConfig(device_id=HOME, pin="synthetic", cert_spki_pin=base64.b64encode(b"x"*32).decode())
            slot = Slot()
            slot.item = options["data"].decode(), f.TWO
            slot.writes = [self.body, slot.item[0]]
            respond(slot, slot.item, f.EPOCH, cfg, self.grants, lambda: True)
            self.body, self.version = slot.item
            # A host can already have answered by the sparse PUT verification.
            return f.reply({"id": "A!2"})
        self.fail("Unexpected request outside the test folder")

    def test_cached_directory_streamlined_exchange_and_immediate_reply(self):
        stages = []
        with patch.object(self.cancel, "wait", side_effect=AssertionError("unnecessary wait")):
            result = account_host.connect(self.service, HOME, self.cancel, stages.append)
        self.assertEqual(stages, ["directory", "verify", "send", "wait", "confirm"])
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(result.seed))
        self.assertTrue(self.grants.consume(public_key_hex(key)))
        calls = self.http.call_args_list
        # Two directory reads, marker metadata + body + CAS preflight, PUT,
        # then the fast reply's metadata + body + final version verification.
        self.assertEqual(len(calls), 9)
        self.assertEqual(len({id(call.args[0]) for call in calls}), 1)
        self.assertEqual(sum("special/approot?" in c.args[2] for c in calls), 1)
        self.assertEqual(sum("/children?" in c.args[2] for c in calls), 1)
        self.assertFalse(any("/A!3/content" in c.args[2] for c in calls))
        self.assertEqual(sum(c.args[1] == "PUT" for c in calls), 1)

    def test_cancel_or_unlink_during_final_metadata_check_prevents_put(self):
        for interrupt in (self.cancel.set, self.service.unlink):
            with self.subTest(interrupt=interrupt):
                self.cancel.clear()
                self.lookups = 0
                self.before_write = interrupt
                with self.assertRaises(UserSyncError):
                    account_host.connect(self.service, HOME, self.cancel)
                self.assertFalse(any(c.args[1] == "PUT" for c in self.http.call_args_list))

    def test_live_owner_checks_apply_even_with_warm_ui_directory(self):
        self.owner = {"user": {"id": "another-account"}}
        with self.assertRaisesRegex(UserSyncError, "AC-AUTH"):
            account_host.connect(self.service, HOME, self.cancel)
        self.assertFalse(any(c.args[1] == "PUT" for c in self.http.call_args_list))
