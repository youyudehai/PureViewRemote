"""v1.7 user journeys. Only temporary folders and an in-memory personal drive."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import cloud_directory as directory
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, Snapshot, SyncService
import onedrive_folder


HOME, OFFICE, TABLET = "12345678", "87654321", "24681357"
APP_ID = "4cdaa473-b456-4b4c-87c3-0e1ec455b9e8"


class SyncModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / "fake OneDrive"
        self.root.mkdir()
        self.account = self.root / "PureView Remote - Account"
        self.encrypted = self.root / "PureView Remote"
        self.vault = {}
        self.enterContext(patch("cloud_sync._dpapi", side_effect=self._dpapi))
        self.discovery = self.enterContext(patch.object(onedrive_folder, "discover_roots", return_value=[self.root]))
        self.graph = {False: {}, True: {}}
        self.api = self.enterContext(patch("onedrive_graph.GraphStore", side_effect=self._graph))
        self.login = self.enterContext(patch("onedrive_auth.MicrosoftLogin", side_effect=self._login))
        self.sessions = []
        # A directory should not need any remote-control credential or grant.
        for name in ("config.AppConfig.load", "config.AppConfig.recall_device", "device_history.recall",
                     "access_keys.load_controller_key", "access_keys.password_key"):
            self.enterContext(patch(name, side_effect=AssertionError(name)))
        self.a, self.b = self._client(HOME), self._client(OFFICE)

    def _client(self, did, user="default"):
        return SyncService(did, LocalProfile(self.temp / user / did / "onedrive.bin"))

    def _dpapi(self, payload, *, protect):
        if not protect:
            return self.vault[payload]
        handle = str(len(self.vault)).encode()
        self.vault[handle] = payload
        return handle

    def _login(self, client_id, cache="", home_id=""):
        self.assertEqual(client_id, APP_ID)
        self.assertIn(home_id, ("", "test-personal-account"))
        login = Mock(home_id="test-personal-account", username="example@example.test")
        login.serialize.return_value = "private-token-cache"
        login.token.return_value = "private-access-token"
        self.sessions.append(login)
        return login

    def _graph(self, token, *, account=False):
        def read():
            token()
            return self.graph[account].copy()

        return Mock(read_all=read, put=self.graph[account].__setitem__)

    @staticmethod
    def _files(folder):
        return {p.name: p.read_bytes() for p in folder.iterdir()}

    def _no_keys(self):
        for name in ("new_key", "clean_key", "merge", "seal"):
            self.enterContext(patch.object(directory, name, side_effect=AssertionError(name)))

    def _assert_account(self, client, mode):
        self.assertEqual(client.state.mode, mode)
        self.assertNotIn("key", client.local.read())
        with self.assertRaises(UserSyncError):
            client.key()

    def test_account_setup_and_restart_have_no_key_or_active_peer_dependency(self):
        self._no_keys()
        self.a.setup_account("account_folder", str(self.root), "家里")
        self._assert_account(self.a, "account_folder")
        self.a.unlink()
        self.assertFalse(self.a.local.path.exists())
        self.b.setup_account("account_folder", str(self.root), "办公室")
        self.assertEqual(self.b.state.items, {HOME: "家里", OFFICE: "办公室"})
        fresh = self._client(OFFICE)
        fresh.load()
        self._assert_account(fresh, "account_folder")
        before = self._files(self.account)
        fresh.refresh()
        self.assertEqual(self._files(self.account), before)
        self.assertEqual(fresh.state.items, self.b.state.items)
        self.assertFalse(self.encrypted.exists())
        self.assertEqual(len(before), 2)
        for name, content in before.items():
            self.assertRegex(name, r"^pva1-[a-f0-9]{32}\.pvlist$")
            row = json.loads(content)
            self.assertEqual(set(row), {"schema", "version", "writer", "records"})
            for change in row["records"].values():
                self.assertEqual(set(change), {"seq", "label"})
        self.login.assert_not_called()
        self.api.assert_not_called()

    def test_account_offline_cache_preserves_removal_after_reconnect(self):
        self.a.setup_account("account_folder", str(self.root), "家里")
        self.b.setup_account("account_folder", str(self.root), "办公室")
        self.a.refresh()
        self.a.refresh(target=OFFICE, label=None)
        fresh = self._client(OFFICE)
        self.discovery.return_value = []
        fresh.load()
        self.assertIn(OFFICE, fresh.state.items)
        before = self._files(self.account)
        with self.assertRaises(UserSyncError):
            fresh.refresh()
        self.assertEqual(self._files(self.account), before)
        self.discovery.return_value = [self.root]
        fresh.refresh()
        self.assertEqual(fresh.state.items, {HOME: "家里"})
        fresh.refresh()
        self.assertEqual(self._files(self.account), before)

    def test_repeated_account_enrollment_preserves_custom_name_without_new_writes(self):
        self.a.setup_account("account_folder", str(self.root), "私人工作站")
        self.a.unlink()
        before = self._files(self.account)
        self.a.setup_account("account_folder", str(self.root), "WINDOWS-PC")
        self.assertEqual(self.a.state.items, {HOME: "私人工作站"})
        self.assertEqual(self._files(self.account), before)

    def test_graph_login_alone_reads_list_and_keeps_oauth_local(self):
        self._no_keys()
        self.a.setup_account("account_graph", APP_ID, "家里")
        self.b.setup_account("account_graph", APP_ID, "办公室")
        self.assertEqual(self.b.state.items, {HOME: "家里", OFFICE: "办公室"})
        for session in self.sessions:
            session.sign_in.assert_called_once()
        fresh = self._client(HOME)
        fresh.load()
        fresh.refresh()
        self._assert_account(fresh, "account_graph")
        self.assertEqual(fresh.state.items, self.b.state.items)
        self.sessions[-1].sign_in.assert_not_called()
        self.assertFalse(self.graph[False])
        data = b"".join(self.graph[True].values())
        for secret in (b"private-token-cache", b"private-access-token", b"test-personal-account",
                       b"example@example.test", APP_ID.encode()):
            self.assertNotIn(secret, data)
        self.discovery.assert_not_called()

    def _transfer_fixture(self):
        self.enterContext(patch("cloud_sync.MICROSOFT_CLIENT_ID", APP_ID))
        self.a.setup_account("account_folder", str(self.root), "家里")
        self.b.setup_account("account_folder", str(self.root), "办公室")
        self.a.refresh()
        (self.account / "pvm1-12345678.pvlink").write_bytes(b"private-mobile-fixture")

    def test_transfer_preview_reads_only_and_commit_switches_without_credentials(self):
        self._transfer_fixture()
        before, profile = self._files(self.account), self.a.local.read()
        preview = self.a.preview_folder_transfer()
        self.sessions[-1].sign_in.assert_called_once()
        self.assertEqual(preview.account, "example@example.test")
        self.assertEqual(preview.additions, {HOME: "家里", OFFICE: "办公室"})
        self.assertNotIn(preview.account, repr(preview))
        self.assertFalse(self.graph[True])
        self.assertEqual(self.a.local.read(), profile)
        self.a.transfer_folder(preview)
        self.assertEqual(self._files(self.account), before)
        fresh = self._client(HOME)
        fresh.load()
        fresh.refresh()
        self._assert_account(fresh, "account_graph")
        self.assertEqual(fresh.state.items, preview.additions)
        self.assertNotEqual(fresh.local.read()["writer"], profile["writer"])
        self.assertEqual(fresh.local.read()["location"], APP_ID)
        self.assertEqual(len(self.graph[True]), 1)
        payload = next(iter(self.graph[True].values()))
        for marker in (b"private-", b"test-personal-account", b"example@example.test"):
            self.assertNotIn(marker, payload)
        self.b.refresh()
        self._assert_account(self.b, "account_folder")

    def test_transfer_preserves_target_names_and_deletions(self):
        self._transfer_fixture()
        old = self._client(HOME, "prior")
        old.setup_account("account_graph", APP_ID, "保留新名称")
        desk = self._client(OFFICE, "prior")
        desk.setup_account("account_graph", APP_ID, "删除前")
        desk.refresh(target=OFFICE, label=None)
        before = self.graph[True].copy()
        preview = self.a.preview_folder_transfer()
        self.assertFalse(preview.additions)
        self.a.transfer_folder(preview)
        self.assertEqual(self.a.state.items, {HOME: "保留新名称"})
        self.assertEqual(before, self.graph[True])

    def test_transfer_rechecks_source_and_destination_before_upload(self):
        self._transfer_fixture()
        preview = self.a.preview_folder_transfer()
        self.b.refresh(target=OFFICE, label="改名")
        with self.assertRaises(UserSyncError):
            self.a.transfer_folder(preview)
        self.assertFalse(self.graph[True])
        preview = self.a.preview_folder_transfer()
        self._client(TABLET).setup_account("account_graph", APP_ID, "第三台")
        now = self.graph[True].copy()
        with self.assertRaises(UserSyncError):
            self.a.transfer_folder(preview)
        self.assertEqual(self.graph[True], now)
        self._assert_account(self.a, "account_folder")

    def test_transfer_rejects_unidentified_or_changed_account_and_preserves_failed_profile(self):
        self._transfer_fixture()
        original = self.a.local.read()
        with patch.object(self.a, "_open", return_value=(Mock(read_all=lambda: {}), Mock(username=""))):
            with self.assertRaises(UserSyncError):
                self.a.preview_folder_transfer()
        preview = self.a.preview_folder_transfer()
        preview.login.home_id = "wrong"
        with self.assertRaises(UserSyncError):
            self.a.transfer_folder(preview)
        preview = self.a.preview_folder_transfer()
        preview.store.put = Mock(side_effect=UserSyncError("offline"))
        with self.assertRaises(UserSyncError):
            self.a.transfer_folder(preview)
        self.assertEqual(self.a.local.read(), original)
        self.assertFalse(self.graph[True])
        preview = self.a.preview_folder_transfer()
        with patch.object(self.a.local, "write", side_effect=UserSyncError("disk")):
            with self.assertRaisesRegex(UserSyncError, "仍使用原目录"):
                self.a.transfer_folder(preview)
        self.assertEqual(self.a.local.read(), original)
        self.a.refresh()
        self._assert_account(self.a, "account_folder")
        preview = self.a.preview_folder_transfer()
        self.assertFalse(preview.additions)
        self.a.transfer_folder(preview)
        self._assert_account(self.a, "account_graph")

    def test_shared_directory_requires_only_key_and_folder_even_after_restart(self):
        folder = self.temp / "共享目录"
        folder.mkdir()
        self.discovery.side_effect = AssertionError("unexpected OneDrive discovery")
        key = directory.new_key()
        self.a.setup("shared", str(folder), key, "家里", True)
        encrypted = folder / "PureView Remote"
        before = self._files(encrypted)
        with self.assertRaises(UserSyncError):
            self.b.setup("shared", str(folder), directory.new_key(), "其他", False)
        self.assertEqual(self._files(encrypted), before)
        self.assertFalse(self.b.local.path.exists())
        self.b.setup("shared", str(folder), key, "办公室", False)
        fresh = self._client(HOME)
        fresh.load()
        self.assertEqual(fresh.key(), key)
        fresh.refresh()
        self.assertEqual(fresh.state.items, {HOME: "家里", OFFICE: "办公室"})
        self.b.refresh(target=HOME, label="游戏机")
        fresh.refresh()
        self.assertEqual(fresh.state.items[HOME], "游戏机")
        files = self._files(encrypted)
        for name, content in files.items():
            self.assertRegex(name, r"^pv1-[a-f0-9]{32}\.pvault$")
            for raw in (key, HOME, OFFICE, "游戏机", "办公室"):
                self.assertNotIn(raw.encode(), content)
        with self.assertRaises(UserSyncError):
            fresh.migrate_account()
        self.assertEqual(self._files(encrypted), files)
        self.assertFalse((folder / "PureView Remote - Account").exists())
        self.login.assert_not_called()
        self.api.assert_not_called()
        self.discovery.assert_not_called()

    def test_legacy_keeps_encryption_unless_user_explicitly_migrates(self):
        key = directory.new_key()
        self.a.setup("folder", str(self.root), key, "旧设备", True)
        old = self._files(self.encrypted)
        restored = self._client(HOME)
        restored.load()
        restored.refresh()
        self.assertEqual(restored.key(), key)
        self.assertFalse(self.account.exists())
        self.b.setup_account("account_folder", str(self.root), "办公室")
        self.assertEqual(self.b.state.items, {OFFICE: "办公室"})
        restored.migrate_account()
        self._assert_account(restored, "account_folder")
        self.b.refresh()
        self.assertEqual(self.b.state.items, {HOME: "旧设备", OFFICE: "办公室"})
        self.assertEqual(self._files(self.encrypted), old)
        self.assertNotIn(key.encode(), b"".join(self._files(self.account).values()))
        reloaded = self._client(HOME)
        reloaded.load()
        self._assert_account(reloaded, "account_folder")
        self.assertEqual(reloaded.state.items, restored.state.items)
        with self.assertRaises(UserSyncError):
            restored.migrate_account()

    def test_migration_neither_overwrites_new_names_nor_resurrects_removed_devices(self):
        key = directory.new_key()
        self.a.setup("folder", str(self.root), key, "旧名称", True)
        self.b.setup("folder", str(self.root), key, "旧办公室", False)
        self._client(TABLET).setup("folder", str(self.root), key, "新平板", False)
        self.a.refresh()
        old = self._files(self.encrypted)
        home = self._client(HOME, "account")
        office = self._client(OFFICE, "account")
        home.setup_account("account_folder", str(self.root), "已重命名")
        office.setup_account("account_folder", str(self.root), "办公室")
        office.refresh(target=OFFICE, label=None)
        self.a.migrate_account()
        home.refresh()
        self.assertEqual(home.state.items, {HOME: "已重命名", TABLET: "新平板"})
        self.assertEqual(self.a.state.items, home.state.items)
        self.assertEqual(self._files(self.encrypted), old)

    def test_graph_migration_retains_original_namespace_and_identity(self):
        key = directory.new_key()
        self.a.setup("graph", APP_ID, key, "老电脑", True)
        before = self.graph[False].copy()
        fresh = self._client(HOME)
        fresh.load()
        fresh.migrate_account()
        self._assert_account(fresh, "account_graph")
        self.assertEqual(fresh.local.read()["identity"], "test-personal-account")
        self.assertEqual(self.graph[False], before)
        self.b.setup_account("account_graph", APP_ID, "新电脑")
        self.assertEqual(self.b.state.items, {HOME: "老电脑", OFFICE: "新电脑"})
        self.assertNotIn(key.encode(), b"".join(self.graph[True].values()))

    def test_changed_source_requires_confirmation_again_before_migrating(self):
        key = directory.new_key()
        self.a.setup("folder", str(self.root), key, "家", True)
        self.b.setup("folder", str(self.root), key, "尚未确认的电脑", False)
        with self.assertRaises(UserSyncError):
            self.a.migrate_account()
        self.assertEqual(self.a.state.mode, "folder")
        self.assertEqual(self.a.state.items[OFFICE], "尚未确认的电脑")
        self.assertFalse(self.account.exists())
        self.a.migrate_account()
        self._assert_account(self.a, "account_folder")
        self.assertEqual(self.a.state.items[OFFICE], "尚未确认的电脑")

    def test_failed_migration_preserves_encrypted_profile_and_old_sync(self):
        key = directory.new_key()
        self.a.setup("folder", str(self.root), key, "旧设备", True)
        before = self.a.local.path.read_bytes()
        old = self._files(self.encrypted)
        with patch.object(onedrive_folder.FolderStore, "put", side_effect=UserSyncError("offline")):
            with self.assertRaises(UserSyncError):
                self.a.migrate_account()
        self.assertEqual(self.a.local.path.read_bytes(), before)
        self.assertEqual(self.a.key(), key)
        self.assertEqual(self.a.state.mode, "folder")
        self.assertEqual(self._files(self.encrypted), old)
        self.a.refresh(target=HOME, label="旧设备可继续使用")
        self.assertEqual(directory.devices(directory.merge(key, self._files(self.encrypted))),
                         {HOME: "旧设备可继续使用"})

    def test_failed_local_migration_commit_leaves_old_profile_loadable_and_retryable(self):
        key = directory.new_key()
        self.a.setup("folder", str(self.root), key, "原名称", True)
        old = self._files(self.encrypted)
        before = self.a.local.path.read_bytes()
        with patch.object(self.a.local, "write", side_effect=UserSyncError("disk full")):
            with self.assertRaises(UserSyncError):
                self.a.migrate_account()
        self.assertEqual(self.a.local.path.read_bytes(), before)
        self.assertEqual(self.a.key(), key)
        restored = self._client(HOME)
        restored.load()
        self.assertEqual(restored.key(), key)
        restored.migrate_account()
        self._assert_account(restored, "account_folder")
        self.assertEqual(restored.state.items, {HOME: "原名称"})
        self.assertEqual(self._files(self.encrypted), old)

    def test_setup_rejects_mode_confusion(self):
        key = directory.new_key()
        for mode in ("folder", "graph", "shared", ""):
            with self.subTest(mode=mode), self.assertRaises(UserSyncError):
                self.a.setup_account(mode, str(self.root), "家里")
        for mode in ("account_folder", "account_graph"):
            with self.subTest(mode=mode), self.assertRaises(UserSyncError):
                self.a.setup(mode, str(self.root), key, "家里", True)
        self.assertFalse(self.a.local.path.exists())
        self.assertEqual(self.a.state, Snapshot())
        self.assertEqual(self._files(self.root), {})
        self.login.assert_not_called()
