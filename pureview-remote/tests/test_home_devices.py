"""Home screen device tabs, using real Tk widgets and in-memory snapshots."""

import gc
import os
import sys
import unittest
from unittest.mock import Mock, patch

from cloud_sync import Snapshot
from config import AppConfig
from tests import destroy_tk_root

LOCAL, FIRST, SECOND, THIRD = "12345678", "11112222", "33334444", "55556666"


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class HomeDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.name != "nt":
            cls.enterClassContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app
        cls.module = gui_app

    def setUp(self):
        gc.collect()
        module = self.module
        self.enterContext(patch.object(module, "read_theme", return_value="dark"))
        g = self.gui = module.PureViewGUI.__new__(module.PureViewGUI)
        g.config = AppConfig(device_id=LOCAL)
        g.config.ensure_secrets()
        g.config.recall_device = Mock(return_value="")
        g.root = module.tk.Tk()
        self.addCleanup(destroy_tk_root, g.root)
        g.root.geometry("880x690")
        g.root.report_callback_exception = Mock()
        g.show_pin = g._exiting = g._changing_access = False
        g.client_tunnel = g._approval_window = None
        g.host, g.tray, g._on_connect_click = Mock(), Mock(), Mock()
        g._build_ui()
        g.root.update()
        self.center = g._devices()
        self.addCleanup(self.center.stop)

    def tearDown(self):
        self.gui.root.report_callback_exception.assert_not_called()

    def snapshot(self, items, mode="account_folder"):
        self.center.state = Snapshot(mode, "fixture", items)
        self.gui._refresh_recent_list()
        self.gui.root.update()

    def labels(self):
        def visit(parent):
            for part in parent.winfo_children():
                if isinstance(part, self.module.tk.Label):
                    yield part["text"]
                yield from visit(part)
        return " ".join(visit(self.gui._recent_box))

    def action(self, title="连接"):
        row = self.gui._recent_box.winfo_children()[0]
        return next(w for w in row.winfo_children()
                    if isinstance(w, self.module.Action) and w._text == title)

    def test_synced_devices_show_without_opening_dialog_or_loading_credentials(self):
        g = self.gui
        self.snapshot({LOCAL: "本机设备"})
        self.assertEqual(g._home_mode, "recent")
        g.var_target_pin.set("old-pin")
        self.snapshot({LOCAL: "本机设备", FIRST: "书房"})
        self.assertEqual(g._home_mode, "synced")
        self.assertIsNone(self.center.window)
        self.assertNotIn("本机设备", self.labels())
        for text in ("书房", "1111 2222", "连接时验证"):
            self.assertIn(text, self.labels())
        g.config.recall_device.assert_not_called()
        self.action().invoke()
        self.assertEqual(g.var_target_id.get(), "1111 2222")
        self.assertEqual(g.var_target_pin.get(), "")
        self.assertEqual(g.var_method.get(), "password")
        g._on_connect_click.assert_not_called()
        self.snapshot({}, mode="")
        self.assertEqual(g._home_mode, "recent")
        self.assertNotIn("书房", self.labels())

    def test_shared_device_connect_requires_explicit_action_and_current_membership(self):
        g = self.gui
        g.config.recent_devices = [dict(device_id=FIRST, method="code", protected_credential="opaque")]
        g.config.recall_device.return_value = "fixture-code"
        self.snapshot({FIRST: "工作站"}, mode="shared")
        self.assertIn("本机已存授权码", self.labels())
        self.assertNotIn("opaque", self.labels())
        g.config.recall_device.assert_not_called()
        row = g._recent_box.winfo_children()[0]
        row.event_generate("<Button-1>", x=4, y=4)
        self.assertEqual(g.var_target_id.get(), "1111 2222")
        g._on_connect_click.assert_not_called()
        self.action().invoke()
        g._on_connect_click.assert_called_once()
        self.assertEqual(g.var_method.get(), "code")
        self.assertEqual(g.var_target_pin.get(), "fixture-code")
        self.assertNotIn("fixture-code", self.labels())
        self.center.state = Snapshot()
        self.action().invoke()
        g._on_connect_click.assert_called_once()

    def test_microsoft_device_defaults_to_account_and_cannot_fall_back_to_local_history(self):
        g = self.gui
        g.config.recent_devices = [dict(device_id=FIRST, method="password", protected_credential="opaque")]
        self.snapshot({FIRST: "工作站"}, mode="account_graph")
        self.assertEqual(g.var_method.get(), "account")
        self.assertFalse(g.lbl_account_access.winfo_ismapped())
        g.var_target_pin.set("old-pin")
        row = g._recent_box.winfo_children()[0]
        row.event_generate("<Button-1>", x=4, y=4)
        self.assertEqual(g.var_target_id.get(), "1111 2222")
        self.assertEqual(g.var_method.get(), "account")
        self.assertEqual(g.var_target_pin.get(), "")
        with patch.object(self.center, "_connect") as connect:
            self.action("同账号").invoke()
            connect.assert_called_once_with(FIRST)
        self.center.state = Snapshot("shared", "other", {FIRST: "工作站"})
        self.action("同账号").invoke()
        self.action("授权码").invoke()
        self.assertEqual(g.var_method.get(), "account")
        g.config.recall_device.assert_not_called()
        g._on_connect_click.assert_not_called()

    def test_loading_account_preserves_explicit_code_and_password_fields(self):
        g = self.gui
        for mode in ("code", "password"):
            self.snapshot({}, mode="")
            g._methods[mode].invoke()
            self.snapshot({LOCAL: "本机", FIRST: "工作站"}, mode="account_graph")
            self.assertEqual(g.var_method.get(), mode)
            self.assertTrue(g.lbl_account_access.winfo_ismapped())
            g.var_target_id.set(FIRST)
            g.var_target_pin.set("typed")
            self.snapshot({LOCAL: "本机", FIRST: "其他名称"}, mode="account_graph")
            self.assertEqual(g.var_target_pin.get(), "typed")
            self.assertEqual(g.var_target_id.get(), FIRST)
            g.var_target_pin.set("")
            g.var_target_id.set("")
        g._on_connect_click.assert_not_called()

    def test_late_refresh_respects_selection_and_keeps_pages_independent(self):
        g = self.gui
        g.config.recent_devices = [dict(device_id=did, method="password") for did in (THIRD, SECOND, FIRST)]
        g._home_tabs["recent"].invoke()
        self.snapshot({SECOND: "B", THIRD: "C", FIRST: "A"}, mode="account_graph")
        self.assertEqual(g._home_mode, "recent")
        g._next.invoke()
        self.assertIn("1111 2222", self.labels())
        g._home_tabs["synced"].invoke()
        self.assertIn("1111 2222", self.labels())
        self.assertNotIn("5555 6666", self.labels())
        g._next.invoke()
        self.assertIn("5555 6666", self.labels())
        g._theme = "light"
        g._paint_theme()
        g._home_tabs["recent"].invoke()
        self.assertEqual(g._recent_page, 1)
        g._home_tabs["synced"].invoke()
        self.assertEqual(g._synced_page, 1)
        self.snapshot({SECOND: "办公室"})
        self.assertEqual(g._synced_page, 0)
        self.assertIn("办公室", self.labels())
        self.assertFalse(g._next.winfo_ismapped())
        self.snapshot({LOCAL: "本机设备"})
        self.assertIn("暂无其他同步设备", self.labels())
        with patch.object(self.center, "show") as manage:
            self.action("管理同步").invoke()
            manage.assert_called_once()
        g._on_connect_click.assert_not_called()
