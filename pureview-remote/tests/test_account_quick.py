"""Controller lifecycle. Mock only Graph transport and the per-user vault."""
from threading import Event, Lock
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import account_quick as quick
from access_keys import public_key_hex
from account_access import Connection
from cloud_sync import LocalProfile, SyncService
from device_center import _account_request
from host_trust import Registry, enrollment_key
from tests.test_account_host import GraphFixture, HOME, WORK
from version_info import MICROSOFT_CLIENT_ID


class ControllerTrustTests(GraphFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.login = self.b.graph_login
        self.file = self.b.local.path.with_suffix(".controller-trust.bin")
        self.key = Ed25519PrivateKey.generate()
        self.grant = Connection(HOME, 9555, self.key.private_bytes_raw().hex(), "1"*24)
        self.cloud = self.enterContext(patch("account_host.connect", return_value=self.grant))
        self.phases = []

    def connect(self, service=None, verify=False):
        return _account_request(Lock(), service or self.b, HOME, Event(), self.phases.append, verify=verify)

    def test_enroll_after_ack_and_restart_without_cloud(self):
        before = self.b.local.read(), dict(self.records)
        first = self.connect()
        self.assertFalse(first.resume)
        self.assertFalse(self.file.exists())
        proof = first.proof()
        self.assertEqual(enrollment_key(HOME, public_key_hex(self.key), proof), proof["trust_key"])
        self.assertIsNone(enrollment_key(WORK, public_key_hex(self.key), proof))
        self.assertNotEqual(self.grant.seed, first.candidate)
        self.assertTrue(first.confirm(self.b))
        self.assertEqual((self.b.local.read(), self.records), before)
        self.assertNotIn(first.candidate.encode(), self.file.read_bytes())
        self.assertNotIn(self.grant.seed, str(quick._Vault(self.b.local).read()))
        self.assertNotIn(first.candidate, repr(first))

        restart = SyncService(WORK, LocalProfile(self.b.local.path))
        restart.load()
        self.cloud.side_effect = AssertionError("unexpected OneDrive request")
        with patch("requests.Session.request", side_effect=AssertionError("unexpected HTTP")):
            cached = self.connect(restart)
        self.assertTrue(cached.resume)
        self.assertIsNone(cached.proof())
        self.assertFalse(cached.confirm(restart))
        self.assertEqual(cached.connection, Connection(HOME, 9555, first.candidate, "1"*24))
        self.assertEqual(self.phases, ["quick"])
        self.cloud.assert_called_once()

    def test_declined_or_legacy_ack_never_reused(self):
        first, second = self.connect(), self.connect()
        self.assertNotEqual(first.candidate, second.candidate)
        self.assertFalse(self.file.exists())
        self.assertEqual(self.cloud.call_count, 2)

    def test_signout_invalidates_inflight_confirm_and_stale_launcher(self):
        first = self.connect()
        first.confirm(self.b)
        stale = SyncService(WORK, LocalProfile(self.b.local.path))
        stale.load()
        self.b.unlink()
        self.assertFalse(self.file.exists())
        self.assertFalse(first.confirm(stale))
        self.assertIsNone(quick.resume(stale, self.login, HOME))
        self.b.setup_account("account_graph", MICROSOFT_CLIENT_ID, WORK)
        self.assertNotEqual(self.b.graph_login, self.login)
        self.assertFalse(first.confirm(self.b))
        self.assertIsNone(quick.resume(self.b, self.b.graph_login, HOME))

    def test_host_removal_prunes_keys_even_if_readded(self):
        first = self.connect()
        first.confirm(self.b)
        self.b.refresh(target=HOME, label=None)
        self.assertFalse(self.file.exists())
        self.assertFalse(first.confirm(self.b))
        self.a.refresh()
        self.a.refresh(target=HOME, label="added again")
        self.b.refresh()
        self.assertFalse(self.connect().resume)

    def test_rejected_attempt_cannot_erase_new_trust(self):
        self.connect().confirm(self.b)
        old = self.connect()
        new = self.connect(verify=True)
        self.assertFalse(new.resume)
        self.assertTrue(new.confirm(self.b))
        old.forget(self.b)
        active = self.connect()
        self.assertEqual(active.connection.seed, new.candidate)
        active.forget(self.b)
        self.assertFalse(self.file.exists())

    def test_removed_host_loses_local_registry_even_after_readd(self):
        registry = Registry(self.a.local.path, self.a.graph_login)
        self.assertTrue(registry.enroll("scope", public_key_hex(self.key), "phone"))
        self.b.refresh(target=HOME, label=None)
        self.a.refresh()
        self.assertFalse(registry.file.path.exists())
        self.a.refresh(target=HOME, label="Home")
        self.assertEqual(registry.read("scope"), {})
        self.assertTrue(registry.enroll("scope", public_key_hex(self.key), "phone"))
        self.a.unlink()
        self.assertFalse(registry.file.path.exists())

    def test_bad_or_wrong_vault_never_used(self):
        self.connect().confirm(self.b)
        vault = quick._Vault(self.b.local)
        data = vault.read()
        data["targets"][HOME]["port"] = True
        vault.write(data)
        self.assertFalse(self.connect().resume)
        self.file.write_bytes(self.b.local.path.read_bytes())
        self.assertFalse(self.connect().resume)
        self.file.write_bytes(b"corrupt")
        self.assertFalse(self.connect().resume)
        self.b.unlink()
        self.assertFalse(self.file.exists())
