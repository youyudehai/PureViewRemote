"""Exercise diagnostics and actual entry points without showing a Windows system dialog."""
from contextlib import nullcontext
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import easytier_mgr as mesh
import startup_access as access
from config import AppConfig
from tests import destroy_tk_root


class StartupAccessTests(unittest.TestCase):
    def setUp(self):
        self.windows = SimpleNamespace(platform="win32", executable="PureViewRemote.exe")
        self.enterContext(patch.object(access, "sys", self.windows))
        self.enterContext(patch.object(access, "is_frozen", return_value=True))
        self.reg = Mock(HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2, REG_SZ=1)
        self.reg.OpenKey.side_effect = lambda root, key: nullcontext(root)
        self.enterContext(patch.dict(sys.modules, {"winreg": self.reg}))

    def test_compatibility_check_reads_only_exact_executable_flags(self):
        self.reg.QueryValueEx.side_effect = [("~ HIGHDPIAWARE RunAsAdmin", 1), ("~ RUNASADMIN", 1)]
        self.assertEqual(access.admin_layers(self.windows.executable), (["当前用户", "所有用户"], True))
        self.assertEqual([c.args for c in self.reg.QueryValueEx.call_args_list],
                         [(1, self.windows.executable), (2, self.windows.executable)])
        self.reg.SetValueEx.assert_not_called()
        self.reg.DeleteValue.assert_not_called()

    def test_partial_read_and_similar_names_do_not_claim_admin_is_forced(self):
        self.reg.QueryValueEx.side_effect = [("NOTRUNASADMIN", 1), PermissionError()]
        self.assertEqual(access.admin_layers(self.windows.executable), ([], False))
        self.reg.QueryValueEx.side_effect = FileNotFoundError()
        self.assertEqual(access.admin_layers(self.windows.executable), ([], True))

    def test_process_privilege_and_runtime_are_independent(self):
        self.reg.QueryValueEx.side_effect = FileNotFoundError()
        for elevated, fixed, title, note in (
                (True, False, "管理员", "本次解压"),
                (False, True, "普通权限", "固定目录"),
                (False, False, "普通权限", "临时组件"),
                (None, None, "无法读取", "初始化")):
            with (patch.object(access, "process_elevated", return_value=elevated),
                  patch.object(access, "using_fixed_path", return_value=fixed)):
                header, hint, info = access.report(True)
                self.assertIn(title, header)
                self.assertIn(note, info)
                self.assertIn("快捷方式", hint)
                self.assertIn("无需提权", hint)
                self.assertIn("虚拟网卡模式可能需要", access.report(False)[1])

    def test_open_properties_only_uses_current_executable_and_never_runs_it(self):
        shell = Mock()
        with patch.object(access.ctypes, "WinDLL", return_value=shell, create=True):
            self.assertTrue(access.open_properties(123))
            shell.SHObjectProperties.assert_called_once_with(123, 2, "PureViewRemote.exe", None)
            shell.SHObjectProperties.side_effect = OSError()
            self.assertFalse(access.open_properties(123))
            self.windows.platform = "linux"
            self.assertFalse(access.open_properties(123))
            self.assertEqual(shell.SHObjectProperties.call_count, 2)

    def test_frozen_pair_never_uses_an_external_executable_or_user_path(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        core, cli = folder / "easytier-core.exe", folder / "easytier-cli.exe"
        core.touch()
        with (patch.object(mesh, "is_frozen", return_value=True),
              patch.object(mesh, "stable_mesh_dir", return_value=folder) as select,
              patch.object(mesh.shutil, "which", side_effect=AssertionError("No PATH lookup")),
              patch.dict(os.environ, {"ET_CONFIG_FILE": "ignored", "PATH": "ignored"})):
            self.assertEqual(mesh.find_easytier_binaries(Path("external")), (None, None))
            cli.touch()
            self.assertEqual(mesh.find_easytier_binaries(), (core, cli))
            select.assert_called_with(mesh.EASYTIER_DIR)
            for name in (core, cli):
                options = mesh.mesh_process_options(name)
                self.assertEqual(options["cwd"], str(mesh.EASYTIER_DIR))
                self.assertNotIn("ET_CONFIG_FILE", options["env"])
                self.assertTrue(options["env"]["PATH"].endswith("System32"))

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Windows Tk or Xvfb")
    def test_node_settings_offer_permission_check_without_restarting_or_changing_host(self):
        with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
            import gui_app as gui
        app = gui.PureViewGUI.__new__(gui.PureViewGUI)
        app.root = gui.tk.Tk()
        self.addCleanup(destroy_tk_root, app.root)
        app.root.report_callback_exception = Mock()
        app.config, app.host, app._theme = AppConfig(), Mock(), "light"
        app._exiting = app.show_pin = False
        app._build_ui()
        app._open_node_settings()
        app.root.update()

        def descendants(parent):
            for child in parent.winfo_children():
                yield child
                yield from descendants(child)

        def click(name):
            next(w for w in descendants(app._node_editor) if getattr(w, "_text", "") == name).invoke()
            app.root.update()

        with (patch.object(access, "report", return_value=("普通权限", "兼容性", "固定目录")),
              patch.object(access, "open_properties", return_value=True) as show):
            click("权限检查")
            show.assert_not_called()
            click("打开 EXE 属性")
            show.assert_called_once()
            click("关闭")
            app.root.report_callback_exception.assert_not_called()
            app.host.start.assert_not_called()
            app.host.stop.assert_not_called()
            app.host.save_settings.assert_not_called()
