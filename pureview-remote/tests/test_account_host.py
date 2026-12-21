"""Private app-folder integration without a network, real user data or persisted keys."""
import base64
import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import public_key_hex
import account_host
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, SyncService
from config import AppConfig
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
