"""Device-directory integration with local temporary profiles and in-memory cloud stores."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import cloud_directory as directory
import cloud_sync as sync
from cloud_errors import UserSyncError


FIRST, SECOND = "12345678", "87654321"
APP = "42a0d5af-d6a9-4939-91dc-c3602d018f06"
PRIVATE = "synthetic-private-oauth-cache"


class CloudSyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.key = directory.new_key()
        self.protected = {}
        self.dpapi = self.enterContext(patch.object(sync, "_dpapi", side_effect=self.wrap))
        self.blobs = {}
        self.folder = self.enterContext(patch.object(sync, "FolderStore", side_effect=self.open_folder))
        self.graph = self.enterContext(patch("onedrive_graph.GraphStore", side_effect=self.open_graph))
        self.auth = self.enterContext(patch("onedrive_auth.MicrosoftLogin", side_effect=self.login))
        self.sessions = []
        self.put = Mock(side_effect=self.blobs.__setitem__)
        self.a, self.b = self.device(FIRST), self.device(SECOND)

    def wrap(self, data, *, protect):
        # Stand in for Windows' per-user vault using opaque handles, never real DPAPI.
        if not protect:
            return self.protected[data]
        handle = str(len(self.protected)).encode()
        self.protected[handle] = data
        return handle

    def device(self, did):
        return sync.SyncService(did, sync.LocalProfile(self.root / did / "onedrive.bin"))

    def open_folder(self, location):
        return Mock(read_all=self.blobs.copy, put=self.put)

    def login(self, client_id, cache, home_id):
        account = Mock(home_id="personal-home", username="example@example.test")
        account.serialize.return_value = PRIVATE + str(len(self.sessions))
        account.token.return_value = "test-token"
        self.sessions.append(account)
        return account

    def open_graph(self, token):
        def read():
            token()
            return self.blobs.copy()

        def write(name, payload):
            token()
            self.put(name, payload)

        return Mock(read_all=read, put=write)

    def pair(self, mode="folder"):
        where = APP if mode == "graph" else str(self.root)
        self.a.setup(mode, where, self.key, "家里电脑", True)
        self.b.setup(mode, where, self.key.replace("-", "").lower(), "工作电脑", False)
        self.a.refresh()
        self.assertEqual(self.b.key(), self.a.key())
        self.assertEqual(self.a.state.items, {FIRST: "家里电脑", SECOND: "工作电脑"})
        self.assertEqual(self.a.state.items, self.b.state.items)
        self.assertEqual(len(self.blobs), 2)
        self.assertNotEqual(self.a.local.read()["writer"], self.b.local.read()["writer"])

    def test_folder_joins_and_only_publishes_local_edits(self):
        self.pair()
        for name, blob in self.blobs.items():
            rows = directory.merge(self.key, {name: blob})
            self.assertEqual(len(rows), 1)
            self.assertEqual(set(next(iter(rows.values()))), {"seq", "label"})
            for plaintext in (FIRST, SECOND, "家里电脑", self.key):
                self.assertNotIn(plaintext.encode(), blob)
        before = self.a.local.path.read_bytes()
        self.a.refresh()
        self.assertEqual(self.a.local.path.read_bytes(), before)
        self.assertEqual(self.put.call_count, 2)
        with self.assertRaises(UserSyncError):
            self.a.refresh(target="55554444", label="陌生设备")
        self.assertEqual(self.put.call_count, 2)
        self.auth.assert_not_called()
        self.graph.assert_not_called()

    def test_graph_restarts_silently_and_refreshes_only_the_local_oauth_cache(self):
        self.pair("graph")
        self.folder.assert_not_called()
        for session in self.sessions:
            session.sign_in.assert_called_once()
            self.assertTrue(session.token.called)
        old_profile = self.a.local.read()
        self.assertEqual(old_profile["identity"], "personal-home")
        self.assertEqual(old_profile["cache"], PRIVATE + "0")
        original = self.blobs.copy()
        restarted = self.device(FIRST)
        restarted.load()
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(restarted.state.items, self.b.state.items)
        restarted.refresh()
        self.auth.assert_called_with(APP, PRIVATE + "0", "personal-home")
        self.sessions[-1].sign_in.assert_not_called()
        self.assertEqual(restarted.local.read()["cache"], PRIVATE + "2")
        restarted.refresh(sign_in=True)
        self.auth.assert_called_with(APP, PRIVATE + "2", "personal-home")
        self.sessions[-1].sign_in.assert_called_once()
        self.assertEqual(self.blobs, original)
        self.assertNotIn(PRIVATE, repr(restarted.state))
        self.assertNotIn(PRIVATE.encode(), restarted.local.path.read_bytes())
        self.assertNotIn(PRIVATE.encode(), b"".join(self.blobs.values()))
        restarted.unlink()
        self.assertFalse(restarted.local.path.exists())
        self.assertEqual(restarted.state, sync.Snapshot())
        self.assertEqual(self.blobs, original)
        self.assertTrue(self.b.local.path.exists())

    def test_wrong_keys_or_mode_never_overwrite_an_existing_list(self):
        with self.assertRaises(UserSyncError):
            self.a.setup("folder", "temp", self.key, "家", False)
        with self.assertRaises(UserSyncError):
            self.a.setup("folder", "temp", self.key, None, True)
        self.put.assert_not_called()
        self.assertFalse(self.a.local.path.exists())
        self.a.setup("folder", "temp", self.key, "家", True)
        original = self.blobs.copy()
        for create, key in ((True, self.key), (False, directory.new_key()), (False, "bad")):
            with self.subTest(create=create), self.assertRaises(UserSyncError):
                self.b.setup("folder", "temp", key, "公司", create)
            self.assertEqual(self.blobs, original)
            self.assertEqual(self.b.state, sync.Snapshot())
            self.assertFalse(self.b.local.path.exists())

    def test_stale_edit_requires_confirmation_and_deletion_does_not_resurrect(self):
        self.pair()
        self.a.refresh(target=SECOND, label="公司台式机")
        original = self.blobs.copy()
        with self.assertRaises(UserSyncError) as caught:
            self.b.refresh(target=SECOND, label="过期编辑")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(self.b.state.items[SECOND], "公司台式机")
        self.assertEqual(self.blobs, original)
        self.b.refresh(target=SECOND, label=None)
        self.a.refresh()
        self.assertNotIn(SECOND, self.a.state.items)
        restarted = self.device(SECOND)
        restarted.load()
        restarted.refresh()
        self.assertNotIn(SECOND, restarted.state.items)
        self.assertIsNone(directory.merge(self.key, self.blobs)[SECOND]["label"])
        restarted.refresh(target=SECOND, label="已确认重新加入")
        self.a.refresh()
        self.assertEqual(self.a.state.items[SECOND], "已确认重新加入")

    def test_partial_sync_and_rollback_do_not_change_the_last_good_snapshot(self):
        self.pair()
        earlier = self.blobs.copy()
        self.a.refresh(target=FIRST, label="新名称")
        current, saved = self.blobs.copy(), self.a.state
        before = self.a.local.path.read_bytes()
        self.put.reset_mock()
        for partial in ({}, dict([next(iter(current.items()))]), earlier):
            self.blobs.clear()
            self.blobs.update(partial)
            with self.assertRaises(UserSyncError) as caught:
                self.a.refresh(target=SECOND, label="不要写入")
            self.assertTrue(caught.exception.retryable)
            self.assertEqual(self.a.state, saved)
            self.assertEqual(self.a.local.path.read_bytes(), before)
            self.put.assert_not_called()
        self.blobs.update(current)
        self.a.refresh()
        self.assertEqual(self.a.state.items[FIRST], "新名称")

    def test_first_upload_failure_keeps_the_key_and_waits_for_an_explicit_retry(self):
        self.put.side_effect = UserSyncError("稍后重试", retryable=True)
        with self.assertRaises(UserSyncError):
            self.a.setup("folder", "temp", self.key, "家里电脑", True)
        restarted = self.device(FIRST)
        restarted.load()
        self.assertEqual(restarted.key(), self.key)
        self.put.side_effect = self.blobs.__setitem__
        restarted.refresh()
        self.assertFalse(self.blobs)
        restarted.refresh(target=FIRST, label="家里电脑")
        self.assertEqual(directory.devices(directory.merge(self.key, self.blobs)), {FIRST: "家里电脑"})

    def test_dpapi_or_cache_failure_blocks_initial_upload(self):
        self.dpapi.side_effect = OSError(PRIVATE)
        with self.assertRaises(UserSyncError) as caught:
            self.a.setup("graph", APP, self.key, "家", True)
        self.assertNotIn(PRIVATE, str(caught.exception))
        self.dpapi.side_effect = self.wrap
        self.auth.side_effect = None
        self.auth.return_value = self.sessions[0]
        self.sessions[0].serialize.side_effect = UserSyncError("无法保存登录资料")
        with self.assertRaises(UserSyncError):
            self.a.setup("graph", APP, self.key, "家", True)
        self.assertFalse(self.a.local.path.exists())
        self.assertEqual(self.a.state, sync.Snapshot())
        self.put.assert_not_called()

    def test_graph_expiration_and_replaced_profile_do_not_reuse_prior_session(self):
        self.pair("graph")
        before = self.a.local.path.read_bytes()
        self.sessions[0].token.side_effect = UserSyncError("登录已过期")
        self.put.reset_mock()
        with self.assertRaises(UserSyncError):
            self.a.refresh(target=FIRST, label="不要写入")
        self.put.assert_not_called()
        self.assertEqual(self.a.local.path.read_bytes(), before)
        changed = dict(self.a.local.read(), mode="folder", location="temp", account="temp",
                       cache="", identity="")
        self.a.local.write(changed)
        self.a.load()
        self.a.refresh()
        self.folder.assert_called_once_with("temp")
        self.a.local.clear()
        self.a.load()
        self.assertEqual(self.a.state, sync.Snapshot())
        with self.assertRaises(UserSyncError):
            self.a.refresh()

    def test_unreadable_profile_blocks_accidental_relink_until_unlinked(self):
        self.pair()
        before = self.a.local.path.read_bytes()
        for cause in (FileNotFoundError(PRIVATE), b"wrong-namespace", sync._NAMESPACE + b"null"):
            self.dpapi.side_effect = [cause]
            with self.assertRaises(UserSyncError) as caught:
                self.a.load()
            self.assertNotIn(PRIVATE, str(caught.exception))
            self.assertTrue(self.a.state.recovery)
            with self.assertRaises(UserSyncError):
                self.a.refresh()
            with self.assertRaises(UserSyncError):
                self.a.setup("folder", "temp", self.key, "家", False)
            self.assertEqual(before, self.a.local.path.read_bytes())
        self.a.unlink()
        self.assertEqual(self.a.state, sync.Snapshot())
        self.assertFalse(self.a.local.path.exists())
        self.assertEqual(len(self.blobs), 2)

    def test_atomic_replace_preserves_previous_profile_and_cleans_temporary_file(self):
        profile = self.a.local
        profile.write({"private": PRIVATE})
        before = profile.path.read_bytes()
        with patch.object(sync.os, "replace", side_effect=PermissionError(PRIVATE)):
            with self.assertRaises(UserSyncError) as caught:
                profile.write({"private": "changed"})
        self.assertNotIn(PRIVATE, str(caught.exception))
        self.assertEqual(profile.path.read_bytes(), before)
        self.assertEqual(profile.read(), {"private": PRIVATE})
        self.assertEqual(list(profile.path.parent.iterdir()), [profile.path])

    def test_retry_backoff_respects_graph_throttle_and_permanent_failures(self):
        self.assertEqual(sync.retry_delay(0, None), 180)
        self.assertIsNone(sync.retry_delay(1, UserSyncError("请重新登录")))
        busy = UserSyncError("网络繁忙", retryable=True)
        self.assertEqual([sync.retry_delay(n, busy) for n in (0, 1, 2, 5, 99)], [30, 60, 120, 960, 960])
        throttled = UserSyncError("请求过多", retryable=True, retry_after=91.5)
        self.assertGreaterEqual(sync.retry_delay(0, throttled), 91.5)

    def test_load_has_no_side_effects_and_concurrent_operations_fail_fast(self):
        other = self.device(FIRST)
        with patch.object(sync, "discover_roots") as discover:
            other.load()
            self.assertFalse(other.local.path.parent.exists())
            discover.assert_not_called()
        with self.a.local.lock():
            with self.assertRaises(UserSyncError) as caught:
                other.setup("folder", "temp", self.key, "家", True)
            self.assertTrue(caught.exception.retryable)
            self.folder.assert_not_called()
        other.setup("folder", "temp", self.key, "家", True)
        self.a.load()
        original = self.blobs.copy()
        with other.local.lock():
            for operation in (self.a.refresh, self.a.unlink):
                with self.assertRaises(UserSyncError) as caught:
                    operation()
                self.assertTrue(caught.exception.retryable)
            self.assertTrue(self.a.local.path.exists())
            self.assertEqual(self.blobs, original)
        self.a.refresh()
        self.a.unlink()
        self.assertFalse(other.local.path.exists())

    def test_old_window_cannot_restore_unlinked_profile_or_reuse_tokens(self):
        self.a.setup("graph", APP, self.key, "家", True)
        other = self.device(FIRST)
        other.load()
        original = self.blobs.copy()
        self.sessions[0].token.reset_mock()
        other.unlink()
        with self.assertRaises(UserSyncError):
            self.a.refresh(target=FIRST, label="过期编辑")
        self.sessions[0].token.assert_not_called()
        self.assertIsNone(self.a._login)
        self.assertIsNone(self.a._store)
        self.assertIsNone(self.a._data)
        self.assertEqual(self.a.state, sync.Snapshot())
        self.assertFalse(self.a.local.path.exists())
        self.assertEqual(self.blobs, original)

    def test_second_setup_and_stale_unlink_do_not_replace_newer_profile(self):
        other = self.device(FIRST)
        other.load()
        self.a.setup("folder", "temp", self.key, "家", True)
        with self.assertRaises(UserSyncError):
            other.setup("graph", APP, directory.new_key(), "第二个目录", True)
        self.auth.assert_not_called()
        self.assertEqual(other.state, self.a.state)
        self.a.refresh(target=FIRST, label="新名称")
        before = self.a.local.path.read_bytes()
        with self.assertRaises(UserSyncError):
            other.unlink()
        self.assertEqual(other.state, self.a.state)
        self.assertEqual(self.a.local.path.read_bytes(), before)

    def test_recovery_unlink_only_removes_the_confirmed_damaged_profile(self):
        other = self.device(FIRST)
        self.a.local.path.parent.mkdir()
        self.a.local.path.write_bytes(b"damaged")
        for app in (self.a, other):
            with self.assertRaises(UserSyncError):
                app.load()
            self.assertTrue(app.state.recovery)
        self.a.unlink()
        self.a.setup("folder", "temp", self.key, "新列表", True)
        before = self.a.local.path.read_bytes()
        with self.assertRaises(UserSyncError):
            other.unlink()
        self.assertEqual(other.state, self.a.state)
        self.assertEqual(self.a.local.path.read_bytes(), before)
