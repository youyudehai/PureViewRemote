"""Offline opt-in mailbox exchanges, using real encryption and synthetic identities."""
import base64
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from access_keys import public_key_hex
import account_access as access
from cloud_errors import UserSyncError
from config import AppConfig
from pairing import derive_easytier_credentials


DID = "12345678"
EPOCH = "ab" * 16
OPEN = "open|" + EPOCH
CLIENT = X25519PrivateKey.generate().public_key().public_bytes_raw().hex()
ASK = f"ask|{EPOCH}|{CLIENT}"


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig(device_id=DID, pin="synthetic-only", port=9443,
                             cert_spki_pin=base64.b64encode(b"x" * 32).decode())
        self.grants = Mock()
        self.check = Mock()
        self.cancel = Mock()
        self.cancel.is_set.return_value = False
        self.box = Mock()
        self.box.read.return_value = (OPEN, '"1"')
        self.box.write.return_value = '"2"'

    def exchange(self, *, start=OPEN, alter=lambda x: x, did=DID, ready=False, progress=None):
        """Single CAS mailbox. The host sees the request after one unmodified poll."""
        self.box.write.side_effect = ['"2"', '"3"']
        self.box.reply_ready = ready

        def read(previous=""):
            if not previous:
                return start, '"1"'
            self.assertEqual(previous, '"2"')
            if self.box.read.call_count == 2 and not ready:
                return None
            ask, first = self.box.write.call_args.args
            self.assertEqual(first, '"1"')
            self.assertEqual(access.parse(ask)[:2], ["ask", EPOCH])
            self.assertEqual(access.respond(self.box, (ask, previous), EPOCH, self.cfg, self.grants,
                                            self.check), '"3"')
            reply, version = self.box.write.call_args.args
            self.assertEqual(version, '"2"')
            return alter(reply), '"3"'

        self.box.read.side_effect = read
        return access.request(self.box, did, self.cancel, progress)

    def test_progress_and_adaptive_wait_do_not_change_the_proof(self):
        stages = []
        self.assertEqual(self.exchange(progress=stages.append).did, DID)
        self.assertEqual(stages, ["verify", "send", "wait", "confirm"])
        self.assertEqual([call.args[0] for call in self.cancel.wait.call_args_list], [.4, .6])

    def test_verified_response_during_submission_needs_no_extra_wait(self):
        self.assertEqual(self.exchange(ready=True).did, DID)
        self.cancel.wait.assert_not_called()
        self.grants.issue.assert_called_once()

    def test_cancel_from_progress_does_not_submit_or_consume(self):
        def stop(stage):
            if stage == "send":
                self.cancel.is_set.return_value = True

        with self.assertRaisesRegex(UserSyncError, "取消"):
            self.exchange(progress=stop)
        self.box.write.assert_not_called()
        self.grants.issue.assert_not_called()

    def test_one_time_grant_and_pairing_are_never_exposed_to_the_directory(self):
        first = self.exchange()
        self.assertEqual((first.did, first.port), (DID, self.cfg.port))
        self.assertEqual(first.mesh, derive_easytier_credentials(DID, self.cfg.pin)[1])
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(first.seed))
        self.grants.issue.assert_called_once_with(EPOCH, public_key_hex(key))
        self.check.assert_called_once_with()
        self.assertEqual(self.box.verify_root.call_count, 2)
        for secret in (self.cfg.pin, first.mesh, first.seed, "pvpin=", "#", "https://"):
            self.assertNotIn(secret, str(self.box.mock_calls))
            self.assertNotIn(secret, repr(first))
        prior = self.box.write.call_args.args[0]
        self.box.reset_mock()
        self.assertNotEqual(self.exchange(start=prior).seed, first.seed)
        self.box.reset_mock()
        self.assertNotEqual(self.exchange(start=ASK).seed, first.seed)

    def test_only_missing_marker_allows_manual_login(self):
        self.box.read.return_value = ("", "")
        self.assertIsNone(access.request(self.box, DID, self.cancel))
        for bad in (None, ("", '"1"'), (OPEN, ""), ("closed|" + EPOCH, '"1"'), (ASK + "\n", '"1"')):
            self.box.read.return_value = bad
            with self.assertRaises(UserSyncError):
                access.request(self.box, DID, self.cancel)
        self.box.write.assert_not_called()

    def test_rejects_malformed_or_future_markers(self):
        ok = f"ok|{EPOCH}|{CLIENT}|{CLIENT}|{'cd'*12}|{'A'*22}"
        self.assertEqual(access.parse(ok), ok.split("|"))
        for bad in (None, [], 42, OPEN + "|", ASK + "x", OPEN.upper(), ASK[:-1],
                    ok + "=", ok[:-1] + "B", ok + "x" * 1024, " " + ok, ok + "\n"):
            with self.assertRaises(UserSyncError):
                access.parse(bad)

    def test_signature_seed_and_mesh_secret_cannot_be_recovered_from_another_request(self):
        previous = self.exchange()
        old = self.box.write.call_args.args[0]
        for alter in (lambda _: old, lambda t: t.replace(EPOCH, "00"*16, 1),
                      lambda t: t.replace(t.split("|")[3], "00"*32, 1),
                      lambda t: t[:-7] + ("A" if t[-7] != "A" else "B") + t[-6:]):
            self.box.reset_mock()
            with self.assertRaises(UserSyncError) as caught:
                self.exchange(alter=alter)
            self.assertNotIn(previous.seed, str(caught.exception))
            self.assertNotIn(previous.mesh, str(caught.exception))
            self.assertNotIn(old, str(caught.exception))
        self.box.reset_mock()
        with self.assertRaises(UserSyncError):
            self.exchange(did="87654321")

    def test_bad_enrollment_and_non_requests_do_not_issue_keys(self):
        self.assertEqual(access.respond(self.box, (OPEN, '"1"'), EPOCH, self.cfg, self.grants, self.check), '"1"')
        for ask in (ASK.replace(EPOCH, "ff"*16, 1), ASK.replace(CLIENT, "00"*32), "ask|bad"):
            with self.assertRaises(UserSyncError):
                access.respond(self.box, (ask, '"1"'), EPOCH, self.cfg, self.grants, self.check)
        self.cfg.port = 65535
        with self.assertRaises(UserSyncError):
            access.respond(self.box, (ASK, '"1"'), EPOCH, self.cfg, self.grants, self.check)
        self.box.write.assert_not_called()
        self.grants.issue.assert_not_called()

    def test_host_revalidates_folder_and_membership_before_issuing(self):
        for operation in (self.box.verify_root, self.check, self.grants.issue):
            operation.side_effect = UserSyncError("revoked")
            with self.assertRaisesRegex(UserSyncError, "revoked"):
                access.respond(self.box, (ASK, '"1"'), EPOCH, self.cfg, self.grants, self.check)
            operation.side_effect = None
        self.box.write.assert_not_called()

    def test_failed_publication_revokes_the_pending_public_key(self):
        def failure(reply, etag):
            self.grants.issue.assert_called_once()
            raise UserSyncError("conflict")

        self.box.write.side_effect = failure
        with self.assertRaisesRegex(UserSyncError, "conflict"):
            access.respond(self.box, (ASK, '"1"'), EPOCH, self.cfg, self.grants, self.check)
        self.grants.release.assert_called_once_with(self.grants.issue.call_args.args[1])

    def test_timeout_and_cancel_during_graph_operations(self):
        elapsed = 0

        def advance(delay):
            nonlocal elapsed
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 2)
            elapsed += delay

        self.cancel.wait.side_effect = advance
        self.box.read.side_effect = lambda previous="": None if previous else (OPEN, '"1"')
        with patch.object(access.time, "monotonic", side_effect=lambda: elapsed), \
             self.assertRaisesRegex(UserSyncError, "未及时响应"):
            access.request(self.box, DID, self.cancel)
        self.assertEqual(elapsed, 45)
        delays = [call.args[0] for call in self.cancel.wait.call_args_list]
        self.assertLessEqual(max(delays[:7]), 1)
        self.assertEqual(delays[8:11], [2, 2, 2])
        self.assertLessEqual(len(delays), 28)
        self.box.write.assert_called_once()
        self.box.reset_mock()
        self.box.read.side_effect = lambda: setattr(self.cancel.is_set, "return_value", True) or (OPEN, '"1"')
        with self.assertRaisesRegex(UserSyncError, "取消"):
            access.request(self.box, DID, self.cancel)
        self.box.write.assert_not_called()
