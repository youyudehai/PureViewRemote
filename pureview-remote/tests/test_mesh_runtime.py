"""Synthetic component bytes only. Windows folder and token calls are simulated."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import mesh_runtime as runtime


class MeshRuntimeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.local = root / "用户" / "AppData" / "Local"
        self.local.mkdir(parents=True)
        self.base = self.local / "PureViewRemote" / "runtime" / "easytier"
        self.bundle = root / "_MEI123" / "bin" / "easytier"
        self.bundle.mkdir(parents=True)
        self.files = {"easytier-core.exe", "easytier-cli.exe", "wintun.dll", "Packet.dll", "version.txt"}
        for name in self.files:
            (self.bundle / name).write_bytes(name.encode())
        self.app = SimpleNamespace(platform="win32", frozen=True, _MEIPASS=str(self.bundle.parents[1]))
        self.enterContext(patch.object(runtime, "sys", self.app))
        self.api = Mock()
        self.api.GetDriveTypeW.return_value = 3
        self.api.SHGetFolderPathW.side_effect = self.folder
        self.enterContext(patch.object(runtime.ctypes, "WinDLL", return_value=self.api, create=True))
        self.addCleanup(runtime._select.cache_clear)

    def folder(self, unused, number, *_args):
        _args[-1].value = str({0x401C: self.local, 0x4028: self.local.parents[1]}[number])
        return 0

    def select(self):
        return runtime.stable_mesh_dir(self.bundle)

    def test_one_install_across_extraction_paths_and_new_version_only_for_changed_bytes(self):
        (self.bundle / "other.dll").write_bytes(b"ignore")
        (self.bundle / "config.json").write_bytes(b"ignore")
        dest = self.select()
        self.assertEqual(dest.parent, self.base)
        self.assertEqual({p.name for p in dest.iterdir()}, self.files)
        for name in self.files:
            self.assertEqual((dest / name).read_bytes(), (self.bundle / name).read_bytes())
        new = self.bundle.parents[2] / "_MEI999" / "bin" / "easytier"
        self.bundle = shutil.copytree(self.bundle, new)
        self.app._MEIPASS = str(new.parents[1])
        self.assertEqual(self.select(), dest)
        runtime._select.cache_clear()  # next process, updated build
        (new / "wintun.dll").write_bytes(b"new")
        self.assertNotEqual(self.select(), dest)
        self.assertEqual((dest / "wintun.dll").read_bytes(), b"wintun.dll")
        self.assertEqual(len(list(self.base.iterdir())), 2)

    def test_optional_files_and_thread_safe_cache(self):
        for name in ("Packet.dll", "version.txt"):
            (self.bundle / name).unlink()
        with ThreadPoolExecutor(max_workers=6) as pool:
            paths = list(pool.map(runtime.stable_mesh_dir, [self.bundle] * 32))
        self.assertEqual(len(set(paths)), 1)
        self.assertEqual(paths[0].parent, self.base)
        self.assertEqual({p.name for p in paths[0].iterdir()}, runtime._REQUIRED)
        with patch.object(Path, "lstat", side_effect=AssertionError("disk access")):
            self.assertEqual(self.select(), paths[0])
        self.api.GetTokenInformation.assert_called_once()

    def test_independent_publishers_race_on_complete_directories_only(self):
        gate = threading.Barrier(2, timeout=5)
        rename = Path.rename

        def publish(stage, dest):
            self.assertEqual({p.name for p in stage.iterdir()}, self.files)
            self.assertFalse(dest.exists())
            gate.wait()
            return rename(stage, dest)

        # Bypass the process-local lock and cache to simulate two independent launches.
        with patch.object(Path, "rename", publish), ThreadPoolExecutor(max_workers=2) as pool:
            winners = list(pool.map(runtime._select.__wrapped__, [self.bundle] * 2))
        self.assertEqual(winners[0], winners[1])
        self.assertEqual(list(self.base.iterdir()), [winners[0]])

    def test_next_launch_refuses_corrupt_reused_or_extra_files_without_repair(self):
        dest = self.select()
        for name in ("easytier-core.exe", "Packet.dll", "extra.dll", "extra.exe", "config.json"):
            with self.subTest(name=name):
                path = dest / name
                path.write_bytes(b"changed")
                runtime._select.cache_clear()
                self.assertEqual(self.select(), self.bundle)
                self.assertEqual(path.read_bytes(), b"changed")
                path.unlink()
                if name in self.files:
                    shutil.copyfile(self.bundle / name, path)
        (dest / "wintun.dll").unlink()
        runtime._select.cache_clear()
        self.assertEqual(self.select(), self.bundle)

    def test_source_or_untrusted_caller_does_not_touch_windows_or_cache(self):
        self.assertEqual(runtime.stable_mesh_dir(self.local), self.local)
        for key, value in (("platform", "linux"), ("frozen", False), ("_MEIPASS", None)):
            with patch.object(self.app, key, value):
                self.assertEqual(self.select(), self.bundle)
        self.api.GetTokenInformation.assert_not_called()
        self.assertFalse(self.base.exists())

    def test_elevated_unverified_or_redirected_user_stays_in_bundle(self):
        def elevated(_handle, _class, value, *_args):
            value._obj.value = 1
            return True
        for check, result in (("GetTokenInformation", elevated), ("GetTokenInformation", lambda *_: 0),
                              ("SHGetFolderPathW", lambda *_: -1), ("GetDriveTypeW", lambda *_: 4)):
            runtime._select.cache_clear()
            with patch.object(self.api, check, side_effect=result):
                self.assertEqual(self.select(), self.bundle)
        self.assertFalse(self.base.exists())

    def test_invalid_roots_reparse_points_and_hard_links(self):
        for root in (Path("relative"), self.local / "..", Path(self.local.anchor)):
            with self.assertRaises(OSError):
                runtime._check_tree(root)
        fake = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(Path, "lstat", return_value=fake), self.assertRaises(OSError):
            runtime._plain(self.local)
        (self.local / "duplicate").hardlink_to(self.bundle / "wintun.dll")
        self.assertEqual(self.select(), self.bundle)
        self.assertFalse(self.base.exists())

    def test_link_in_destination_chain_is_never_followed(self):
        try:
            (self.local / "PureViewRemote").symlink_to(self.bundle, target_is_directory=True)
        except OSError:
            self.skipTest("Directory symlinks unavailable")
        self.assertEqual(self.select(), self.bundle)
        self.assertFalse((self.bundle / "runtime").exists())

    def test_permission_or_copy_error_does_not_publish_partial_version(self):
        for failure in (PermissionError(), lambda _src, dst, _size: dst.write(b"bad")):
            runtime._select.cache_clear()
            with patch.object(shutil, "copyfileobj", side_effect=failure):
                self.assertEqual(self.select(), self.bundle)
            self.assertEqual(list(self.base.iterdir()), [])
        (self.bundle / "easytier-cli.exe").unlink()
        runtime._select.cache_clear()
        self.assertEqual(self.select(), self.bundle)
