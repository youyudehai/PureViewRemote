"""Only temporary local folders, synthetic registry values and encrypted-record stand-ins."""
from contextlib import nullcontext
import os
from pathlib import Path, PureWindowsPath
import stat
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cloud_errors import UserSyncError
import onedrive_folder as folder


NAME = "pv1-" + "ab" * 16 + ".pvault"
ACCOUNT_NAME = "pva1-" + "ab" * 16 + ".pvlist"


class DiscoverTests(unittest.TestCase):
    def test_registered_folders_only_deduplicated(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            personal = home / "Personal"
            work = home / "Business"
            extra = home / "团队"
            for root in (personal, work, extra):
                root.mkdir()
            accounts = ["Personal", "Missing", "Business2", "Invalid"]
            registry = Mock(REG_SZ=1, REG_EXPAND_SZ=2)
            registry.OpenKey.side_effect = lambda parent, name: nullcontext(name)
            registry.QueryInfoKey.return_value = len(accounts), 0, 0
            registry.EnumKey.side_effect = lambda parent, i: accounts[i]
            registry.QueryValueEx.side_effect = [
                (str(personal), 1), FileNotFoundError(), (str(extra), 1), ("relative", 1),
            ]
            env = {"OneDriveConsumer": str(personal), "OneDrive": str(personal),
                   "OneDriveCommercial": str(work)}
            with patch.dict(os.environ, env), patch.dict(sys.modules, {"winreg": registry}):
                self.assertEqual(folder.discover_roots(), [personal, work, extra])
            registry.OpenKey.side_effect = PermissionError()
            with patch.dict(os.environ, dict.fromkeys(env, str(home / "Deleted"))), \
                    patch.dict(sys.modules, {"winreg": registry}):
                self.assertEqual(folder.discover_roots(), [])
            self.assertFalse((home / "Deleted").exists())

    def test_placeholder_tags_allowed_but_not_link_or_unknown_reparse_tags(self):
        def fake(tag):
            return SimpleNamespace(st_mode=stat.S_IFREG, st_reparse_tag=tag,
                                   st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        for tag in (0x9000001A, 0x9000101A, 0x9000F01A, 0x80000021, 0x80000015):
            self.assertFalse(folder._redirect(fake(tag)))
        for tag in (0, 0xA0000003, 0xA000000C, 0x8000001B):
            self.assertTrue(folder._redirect(fake(tag)))


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.home / "OneDrive 演示"
        self.root.mkdir()
        self.records = self.root / "PureView Remote"
        self.discover = self.enterContext(patch.object(folder, "discover_roots", return_value=[self.root]))
        self.store = folder.FolderStore(str(self.root))

    def test_round_trip_atomic_replacement_same_directory_and_no_unrelated_writes(self):
        self.assertEqual(self.store.read_all(), {})
        self.assertFalse(self.records.exists())
        self.store.put(NAME, b"record")
        unrelated = self.records / "family.pvault"
        unrelated.write_bytes(b"unchanged")
        (self.records / ".pv-running.tmp").write_bytes(b"pending")
        old = self.records / NAME
        replace = os.replace
        def verify(src, dst):
            self.assertEqual(old.read_bytes(), b"record")
            self.assertEqual(Path(src).parent, self.records)
            self.assertEqual(Path(dst), old)
            self.assertEqual(Path(src).read_bytes(), b"z" * 65536)
            replace(src, dst)
        with patch.object(folder.os, "replace", side_effect=verify) as swap:
            self.store.put(NAME, b"z" * 65536)
            swap.assert_called_once()
        self.assertEqual(self.store.read_all(), {NAME: b"z" * 65536})
        self.assertEqual(unrelated.read_bytes(), b"unchanged")
        self.assertEqual(len(list(self.records.iterdir())), 3)

    def test_account_writes_stay_out_of_legacy_shared_folder(self):
        account = folder.FolderStore(self.root, account=True)
        own = self.root / "PureView Remote - Account"
        self.assertEqual(account.read_all(), {})
        self.assertFalse(own.exists())
        account.put(ACCOUNT_NAME, b"account")
        self.assertEqual((own / ACCOUNT_NAME).read_bytes(), b"account")
        self.assertFalse(self.records.exists())
        self.store.put(NAME, b"encrypted legacy")
        with self.assertRaises(UserSyncError):
            self.store.put(ACCOUNT_NAME, b"wrong mode")
        with self.assertRaises(UserSyncError):
            account.put(NAME, b"wrong mode")
        (own / NAME).write_bytes(b"unrelated")
        (self.records / ACCOUNT_NAME).write_bytes(b"unrelated")
        self.assertEqual(account.read_all(), {ACCOUNT_NAME: b"account"})
        self.assertEqual(self.store.read_all(), {NAME: b"encrypted legacy"})
        self.discover.return_value = []
        with self.assertRaises(UserSyncError):
            account.put(ACCOUNT_NAME, b"unlinked")
        self.assertEqual((own / ACCOUNT_NAME).read_bytes(), b"account")

    def test_account_rejects_conflict_malformed_names_and_stale_overwrite(self):
        account = folder.FolderStore(self.root, account=True)
        own = self.root / "PureView Remote - Account"
        for name in (ACCOUNT_NAME.upper(), ACCOUNT_NAME + ".backup", "../" + ACCOUNT_NAME, NAME):
            with self.assertRaises(UserSyncError):
                account.put(name, b"invalid")
        self.assertFalse(own.exists())
        account.put(ACCOUNT_NAME, b"initial")
        account.read_all()
        (own / ACCOUNT_NAME).write_bytes(b"other writer")
        with self.assertRaises(UserSyncError):
            account.put(ACCOUNT_NAME, b"new")
        copy = own / ACCOUNT_NAME.replace(".pvlist", " (1).pvlist")
        copy.write_bytes(b"conflict")
        with self.assertRaisesRegex(UserSyncError, "冲突"):
            account.read_all()
        with self.assertRaisesRegex(UserSyncError, "冲突"):
            account.put(ACCOUNT_NAME, b"new")
        self.assertEqual((own / ACCOUNT_NAME).read_bytes(), b"other writer")

    def test_only_recognized_existing_roots_and_no_recreation_after_unlink(self):
        with self.assertRaises(UserSyncError):
            folder.FolderStore(self.home)
        self.discover.return_value = []
        for action in (self.store.read_all, lambda: self.store.put(NAME, b"data")):
            with self.assertRaises(UserSyncError) as exc:
                action()
            self.assertFalse(exc.exception.retryable)
        self.assertFalse(self.records.exists())
        self.discover.return_value = [self.root]
        self.root.rmdir()
        with self.assertRaises(UserSyncError):
            self.store.put(NAME, b"data")
        self.assertFalse(self.root.exists())

    def test_reject_bad_names_and_sizes_before_writing(self):
        for name in (None, "plain.pvault", "../" + NAME, "..\\" + NAME, NAME.upper(),
                     NAME + ":stream", NAME + "\n", NAME + ".tmp", NAME.replace("ab", "zz")):
            with self.subTest(name=name), self.assertRaises(UserSyncError):
                self.store.put(name, b"test")
        for payload in ("plaintext", b"", b"x" * 65537):
            with self.assertRaises(UserSyncError):
                self.store.put(NAME, payload)
        self.assertFalse(self.records.exists())
        self.records.mkdir()
        (self.records / NAME).write_bytes(b"y" * 65537)
        with self.assertRaises(UserSyncError):
            self.store.read_all()

    def test_64_limit_allows_replacing_own_file(self):
        self.records.mkdir()
        for i in range(64):
            (self.records / f"pv1-{i:032x}.pvault").write_bytes(b"record")
        own = "pv1-" + "0" * 32 + ".pvault"
        self.store.put(own, b"new")
        self.assertEqual(self.store.read_all()[own], b"new")
        with self.assertRaises(UserSyncError):
            self.store.put(NAME, b"new")
        (self.records / NAME).write_bytes(b"another")
        with self.assertRaises(UserSyncError):
            self.store.read_all()

    def test_conflict_copy_stops_read_and_write(self):
        self.store.put(NAME, b"initial")
        for suffix in ("-Work-Laptop", " (1)", " - 副本", "_other"):
            duplicate = self.records / NAME.replace(".pvault", suffix + ".pvault")
            duplicate.write_bytes(b"independent")
            for action in (self.store.read_all, lambda: self.store.put(NAME, b"new")):
                with self.assertRaisesRegex(UserSyncError, "冲突") as exc:
                    action()
                self.assertNotIn(suffix, str(exc.exception))
                self.assertFalse(exc.exception.retryable)
            self.assertEqual(duplicate.read_bytes(), b"independent")
            self.assertEqual((self.records / NAME).read_bytes(), b"initial")
            duplicate.unlink()

    def test_unsafe_folder_and_file_links(self):
        outside = self.home / "Outside"
        outside.mkdir()
        other = outside / NAME
        other.write_bytes(b"private")
        try:
            self.records.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Creating a symlink requires developer mode on this host")
        for check in (self.store.read_all, lambda: self.store.put(NAME, b"new")):
            with self.assertRaises(UserSyncError):
                check()
        self.records.unlink()
        self.records.mkdir()
        (self.records / NAME).symlink_to(other)
        for check in (self.store.read_all, lambda: self.store.put(NAME, b"new")):
            with self.assertRaises(UserSyncError):
                check()
        self.assertEqual(other.read_bytes(), b"private")

    def test_hardlinked_record_is_not_a_private_device_copy(self):
        self.records.mkdir()
        other = self.home / "non-device-file"
        other.write_bytes(b"private")
        (self.records / NAME).hardlink_to(other)
        for action in (self.store.read_all, lambda: self.store.put(NAME, b"new")):
            with self.assertRaises(UserSyncError):
                action()
        self.assertEqual(other.read_bytes(), b"private")

    def test_concurrent_update_or_copy_during_write_is_not_overwritten(self):
        self.store.put(NAME, b"old")
        target = self.records / NAME
        with patch.object(folder.os, "fsync", side_effect=lambda fd: target.write_bytes(b"concurrent")):
            with self.assertRaises(UserSyncError) as exc:
                self.store.put(NAME, b"new")
        self.assertTrue(exc.exception.retryable)
        self.assertEqual(target.read_bytes(), b"concurrent")
        copy = self.records / NAME.replace(".pvault", "-other.pvault")
        with patch.object(folder.os, "fsync", side_effect=lambda fd: copy.write_bytes(b"copy")):
            with self.assertRaisesRegex(UserSyncError, "冲突"):
                self.store.put(NAME, b"new")
        self.assertEqual(target.read_bytes(), b"concurrent")
        self.assertEqual(copy.read_bytes(), b"copy")
        self.assertEqual(len(list(self.records.iterdir())), 2)

    def test_same_writer_must_still_match_last_read(self):
        self.store.put(NAME, b"initial")
        self.store.read_all()
        other = self.records / ("pv1-" + "3" * 32 + ".pvault")
        other.write_bytes(b"another writer")
        self.store.put(NAME, b"own edit")
        (self.records / NAME).write_bytes(b"remote edit")
        with self.assertRaises(UserSyncError) as exc:
            self.store.put(NAME, b"stale edit")
        self.assertTrue(exc.exception.retryable)
        self.assertEqual(self.store.read_all(), {NAME: b"remote edit", other.name: b"another writer"})
        self.store.put(NAME, b"after reload")
        self.assertEqual(self.store.read_all()[NAME], b"after reload")

    def test_failed_replace_preserves_old_record_cleans_temp_and_redacts_paths(self):
        self.store.put(NAME, b"old")
        with patch.object(folder.os, "replace", side_effect=PermissionError("secret-token")):
            with self.assertRaises(UserSyncError) as exc:
                self.store.put(NAME, b"new")
        self.assertTrue(exc.exception.retryable)
        self.assertNotIn("secret-token", str(exc.exception))
        self.assertNotIn(str(self.root), str(exc.exception))
        self.assertEqual(list(self.records.iterdir()), [self.records / NAME])
        self.assertEqual(self.store.read_all(), {NAME: b"old"})

    def test_unlink_during_publish_aborts(self):
        self.store.put(NAME, b"old")
        self.discover.side_effect = [[self.root], []]
        with self.assertRaises(UserSyncError):
            self.store.put(NAME, b"new")
        self.assertEqual(list(self.records.iterdir()), [self.records / NAME])
        self.assertEqual((self.records / NAME).read_bytes(), b"old")

    def test_offline_placeholder_read_failure_is_retryable(self):
        self.store.put(NAME, b"old")
        with patch.object(Path, "open", side_effect=OSError("private file details")):
            with self.assertRaises(UserSyncError) as exc:
                self.store.read_all()
        self.assertTrue(exc.exception.retryable)
        self.assertNotIn("private", str(exc.exception))


class KeyFolderTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.share = self.home / "shared"
        self.share.mkdir()
        self.discover = self.enterContext(patch.object(folder, "discover_roots",
                                                       side_effect=AssertionError("No account discovery")))

    def test_two_writers_without_account_read_only_encrypted_records(self):
        first = folder.KeyFolderStore(self.share)
        second = folder.KeyFolderStore(str(self.share))
        self.assertEqual(first.read_all(), {})
        self.assertFalse(any(self.share.iterdir()))
        with self.assertRaises(UserSyncError):
            first.put(ACCOUNT_NAME, b"account")
        first.put(NAME, b"first")
        self.assertEqual(second.read_all(), {NAME: b"first"})
        other = "pv1-" + "43" * 16 + ".pvault"
        second.put(other, b"second")
        first.put(NAME, b"changed")
        self.assertEqual(second.read_all(), {NAME: b"changed", other: b"second"})
        self.assertEqual((self.share / "PureView Remote" / NAME).read_bytes(), b"changed")
        self.discover.assert_not_called()

    def test_selected_folder_must_exist_and_cannot_be_traversed(self):
        for path in (self.home / "missing", self.share / "..", Path("relative")):
            with self.assertRaises(UserSyncError):
                folder.KeyFolderStore(path)
        store = folder.KeyFolderStore(self.share)
        self.share.rmdir()
        for operation in (store.read_all, lambda: store.put(NAME, b"private")):
            with self.assertRaises(UserSyncError) as exc:
                operation()
            self.assertTrue(exc.exception.retryable)
            self.assertNotIn(str(self.share), str(exc.exception))
        self.assertFalse(self.share.exists())

    def test_ancestor_link_replacement_does_not_redirect_writes(self):
        root = self.share / "team"
        root.mkdir()
        store = folder.KeyFolderStore(root)
        elsewhere = self.home / "elsewhere"
        self.share.rename(elsewhere)
        try:
            self.share.symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            self.skipTest("Creating a symlink requires developer mode on this host")
        with self.assertRaises(UserSyncError):
            store.put(NAME, b"private")
        self.assertFalse((elsewhere / "team" / "PureView Remote").exists())

    def test_windows_path_validation_does_not_open_unc_or_device_paths(self):
        for path in (r"C:\family", r"\\server\family", r"\\server\folder\team"):
            self.assertTrue(folder._valid_key_root(PureWindowsPath(path)))
        for path in (r"C:relative", r"\\.\pipe\name", r"\\?\C:\team", r"C:\team:stream",
                     r"C:\team\..", r"C:\team.\other", r"\\server\folder\..\secret"):
            self.assertFalse(folder._valid_key_root(PureWindowsPath(path)))
