"""Home screen device tabs, using real Tk widgets and in-memory snapshots."""

import gc
import os
import unittest
from unittest.mock import Mock, patch

from cloud_sync import Snapshot
from config import AppConfig
from tests import desktop_imports, destroy_tk_root

LOCAL, FIRST, SECOND, THIRD = "12345678", "11112222", "33334444", "55556666"


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class HomeDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with desktop_imports():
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

    def action(self, title=""):
        row = self.gui._recent_box.winfo_children()[0]
        return next(w for w in row.winfo_children()
                    if isinstance(w, self.module.Action) and w._text == title)

    def test_sync_follows_profile_and_footer_keeps_only_status_and_help(self):
        g = self.gui
        g.root.geometry("880x590")
        for mode, source in (("", "设备同步"), ("shared", "密钥同步"), ("account_graph", "账号同步")):
            self.snapshot({LOCAL: "本机", FIRST: "书房"}, mode=mode)
            self.center._status()
            g.root.update()
            self.assertTrue(g.btn_sync.winfo_ismapped())
            self.assertIn(source, g.btn_sync._text)
            self.assertIs(g.profile.master, g.btn_sync.master)
            self.assertGreaterEqual(g.btn_sync.winfo_y(), g.profile.winfo_y() + g.profile.winfo_height())
            self.assertLess(g.btn_sync.winfo_rooty(), g.btn_devices.winfo_rooty())
            self.assertGreaterEqual(g.btn_sync.winfo_width(), g.btn_sync.winfo_reqwidth())
            self.assertEqual(g.btn_password.master.grid_size(), (2, 1))
            self.assertTrue(g.btn_trust.winfo_ismapped())
        with patch.object(self.center, "show") as show:
            g.btn_sync.invoke()
            show.assert_called_once_with()
        children = g.lbl_log.master.winfo_children()
        self.assertEqual(len(children), 2)
        self.assertEqual([w._text for w in children if isinstance(w, self.module.Action)], ["关于与帮助"])

    def test_redrawing_switches_does_not_enable_access_or_disclose_a_saved_secret(self):
        g = self.gui
        g.var_remember.set(True)
        with patch.object(self.module.messagebox, "askyesno", return_value=False) as confirm:
            for mode in ("light", "dark"):
                g._theme = mode
                g._paint_theme()
                g.root.update()
                self.assertTrue(g.var_remember.get())
                self.assertFalse(g.var_unattended.get())
                for switch in (g.chk_remember, g.chk_unattended):
                    self.assertTrue(switch["image"])
                    self.assertNotEqual(switch["image"], switch["selectimage"])
            confirm.assert_not_called()
            g.chk_unattended.invoke()
            confirm.assert_called_once()
        self.assertFalse(g.var_unattended.get())
        g.host.change_access.assert_not_called()
        g.config.recall_device.assert_not_called()

    def test_device_art_and_selection_survive_layout_and_theme_changes(self):
        g = self.gui
        g.config.device_id = "11223344"
        self.snapshot({g.config.device_id: "本机", "12345678": "书房", "87654321": "办公室"},
                      mode="account_graph")
        g.var_target_id.set("1234 5678")
        for width, mode in ((1090, "light"), (880, "dark"), (1090, "light")):
            g.root.geometry(f"{width}x710")
            g._theme = mode
            g._paint_theme()
            g.root.update()
            self.assertEqual([row.did for row in g._device_rows if row.selected], ["12345678"])
            # Match Android DeviceArt.forDevice for the same two sample codes.
            artwork = {row.did: next(w._symbol for w in row.winfo_children()
                                     if getattr(w, "_symbol", "").startswith("device"))
                       for row in g._device_rows}
            self.assertEqual(artwork, {"12345678": "device2", "87654321": "device1"})
        g.config.recall_device.assert_not_called()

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

    def test_microsoft_sidebar_connects_by_account_without_loading_history_or_switching_manual_mode(self):
        g = self.gui
        g.config.recent_devices = [dict(device_id=FIRST, method="password", protected_credential="opaque")]
        g._methods["password"].invoke()
        self.snapshot({FIRST: "工作站"}, mode="account_graph")
        self.assertEqual(set(g._methods), {"password", "code"})
        self.assertEqual(g._client_title["text"], "手动连接")
        self.assertTrue(g.entry_target_pin.winfo_ismapped())
        self.assertEqual(g.var_method.get(), "password")
        g.var_target_pin.set("old-pin")
        row = g._recent_box.winfo_children()[0]
        row.event_generate("<Button-1>", x=4, y=4)
        self.assertEqual(g.var_target_id.get(), "1111 2222")
        self.assertEqual(g.var_method.get(), "password")
        self.assertEqual(g.var_target_pin.get(), "")
        with patch.object(self.center, "_connect") as connect:
            self.action("连接").invoke()
            connect.assert_called_once_with(FIRST)
            self.center.state = Snapshot("shared", "other", {FIRST: "工作站"})
            self.action("连接").invoke()
            row.event_generate("<Button-1>", x=4, y=4)
            connect.assert_called_once_with(FIRST)
        self.assertEqual(g.var_method.get(), "password")
        g.config.recall_device.assert_not_called()
        g._on_connect_click.assert_not_called()

    def test_double_click_on_synced_device_uses_account_only(self):
        g = self.gui
        self.snapshot({FIRST: "书房"}, mode="account_graph")
        row = g._device_rows[0]
        with patch.object(self.center, "_connect") as connect:
            for timestamp in (1000, 1100):
                row.event_generate("<ButtonPress-1>", x=6, y=8, time=timestamp)
                row.event_generate("<ButtonRelease-1>", x=6, y=8, time=timestamp + 10)
            connect.assert_called_once_with(FIRST)
        g.config.recall_device.assert_not_called()
        g._on_connect_click.assert_not_called()

    def test_active_tunnel_shows_progress_in_place_of_credentials_then_restores_manual_entry(self):
        g = self.gui
        self.snapshot({FIRST: "书房"}, mode="account_graph")
        g._methods["password"].invoke()
        g.var_target_id.set(FIRST)
        g.var_target_pin.set("old-pin")
        with patch.object(self.module, "EasyTierClientTunnel") as tunnel:
            g._start_tunnel(FIRST, "fixture", True)
        client = tunnel.return_value
        g._client_status_from_thread("authenticated", "已连接", client)
        g.root.update()
        self.assertEqual(g.btn_connect._text, "断开连接")
        self.assertEqual(g.var_target_pin.get(), "")
        self.assertFalse(g.entry_target_pin.winfo_ismapped())
        self.assertFalse(g.chk_remember.winfo_ismapped())
        self.assertTrue(g.lbl_client_status.winfo_ismapped())
        self.assertEqual(g.lbl_client_status["text"], "已连接")
        for mode in ("light", "dark"):
            g._theme = mode
            g._paint_theme()
            g.root.update()
            g.entry_target_id.insert("end", "9")
            self.assertEqual(g.var_target_id.get(), FIRST)
            self.assertEqual(g.entry_target_id["disabledbackground"], g.entry_target_id["background"])
            self.assertFalse(g._paste_button._enabled)
            self.assertTrue(g.btn_connect.winfo_ismapped())
        g._client_status_from_thread("stopped", "已断开", client)
        g.root.update()
        self.assertTrue(g.entry_target_pin.winfo_ismapped())
        self.assertTrue(g.chk_remember.winfo_ismapped())
        self.assertEqual(g.entry_target_id["state"], "normal")
        self.assertEqual(g.var_method.get(), "password")
        self.assertTrue(g._paste_button._enabled)
        self.assertEqual(g.lbl_client_status["text"], "已断开")

    def test_loading_account_preserves_explicit_code_and_password_fields(self):
        g = self.gui
        for mode in ("code", "password"):
            self.snapshot({}, mode="")
            g._methods[mode].invoke()
            self.snapshot({LOCAL: "本机", FIRST: "工作站"}, mode="account_graph")
            self.assertEqual(g.var_method.get(), mode)
            g.var_target_id.set(FIRST)
            g.var_target_pin.set("typed")
            self.snapshot({LOCAL: "本机", FIRST: "其他名称"}, mode="account_graph")
            self.assertEqual(g.var_target_pin.get(), "typed")
            self.assertEqual(g.var_target_id.get(), FIRST)
            g.var_target_pin.set("")
            g.var_target_id.set("")
        g._on_connect_click.assert_not_called()

    def test_editing_target_cancels_sidebar_account_progress_even_if_worker_already_finished(self):
        from account_access import Connection
        g = self.gui
        self.snapshot({FIRST: "书房", SECOND: "客厅"}, "account_graph")
        result = Connection(FIRST, 9555, "a" * 64, "b" * 24)
        with patch("account_host.connect", return_value=result), patch.object(g, "_start_tunnel") as tunnel:
            self.action("连接").invoke()
            g.root.update_idletasks()
            self.assertTrue(g.lbl_client_status.winfo_ismapped())
            self.assertFalse(g.entry_target_pin.winfo_ismapped())
            self.assertIn("核对设备", g.lbl_client_status["text"])
            self.assertIn("取消", g.btn_connect._text)
            target = self.center.connecting[0]
            event = self.center.connecting[1]
            g.var_target_id.set(SECOND if target == FIRST else FIRST)
            g.root.update()
            self.assertTrue(event.is_set())
            self.assertIsNone(self.center.connecting)
            self.assertIn("已取消", g.lbl_client_status["text"])
            self.assertEqual(g.btn_connect._text, "连接电脑")
            self.assertTrue(g.entry_target_pin.winfo_ismapped())
            self.assertEqual(g._client_title["text"], "手动连接")
            tunnel.assert_not_called()

    def test_status_updates_only_change_labels_and_preserve_selection_and_entry(self):
        g = self.gui
        self.snapshot({FIRST: "卧室", SECOND: "书房"}, mode="account_graph")
        row = g._device_rows[0]
        self.assertEqual(row.status["text"], "○ 未知")
        row.event_generate("<Button-1>", x=4, y=4)
        self.assertTrue(row.selected)
        g._methods["password"].invoke()
        g.var_target_pin.set("typed")
        arrow = row.connect
        with patch.object(self.center, "device_status", return_value="online") as presence:
            g._refresh_device_status()
            self.assertIn("在线", row.status["text"])
            presence.return_value = "offline"
            g._refresh_device_status()
            self.assertIn("离线", row.status["text"])
            presence.return_value = "stale"
            g._refresh_device_status()
            self.assertIn("未知", row.status["text"])
        self.assertIs(g._device_rows[0].connect, arrow)
        self.assertTrue(row.selected)
        self.assertEqual(g.var_target_pin.get(), "typed")
        g.var_target_id.set("")
        self.assertFalse(row.selected)
        g.config.recall_device.assert_not_called()

    def test_method_selector_labels_the_credential_entry_without_crowding_remember(self):
        g = self.gui
        for width, method, target in ((1090, "password", FIRST), (880, "code", FIRST),
                                      (880, "password", "192.0.2.1"), (764, "code", FIRST),
                                      (1090, "password", FIRST)):
            g.root.geometry(f"{width}x710")
            g.var_target_id.set(target)
            g._methods[method].invoke()
            g.root.update()
            entry = g.entry_target_pin.master
            remember = g.chk_remember
            self.assertTrue(remember.winfo_ismapped())
            self.assertGreaterEqual(remember.winfo_width(), remember.winfo_reqwidth())
            for button in g._methods.values():
                self.assertGreaterEqual(button.winfo_rooty(), g.entry_target_id.winfo_rooty()
                                        + g.entry_target_id.winfo_height())
                self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), entry.winfo_rooty())
                self.assertGreaterEqual(button.winfo_rootx(), entry.winfo_rootx())
                right = button.winfo_rootx() + button.winfo_width()
                self.assertLessEqual(right, entry.winfo_rootx() + entry.winfo_width())
                self.assertTrue(right <= remember.winfo_rootx() or
                                remember.winfo_rooty() >= entry.winfo_rooty() + entry.winfo_height())

    def test_sidebar_stays_left_and_controls_remain_mapped_when_resized(self):
        g = self.gui
        self.snapshot({LOCAL: "本机", FIRST: "长名称" * 8}, mode="account_graph")
        for w, h in ((1090, 710), (880, 590), (764, 564)):
            g.root.geometry(f"{w}x{h}")
            g.root.update()
            self.assertLess(g.profile.winfo_rootx(), g._client_panel.winfo_rootx())
            self.assertLess(g.profile.winfo_rooty(), g._recent_box.winfo_rooty())
            self.assertTrue(g._device_rows[0].connect.winfo_ismapped())
            self.assertTrue(g.btn_connect.winfo_ismapped())
            self.assertTrue(g.btn_transfer.winfo_ismapped())
            self.assertLess(g.entry_target_id.winfo_rooty(), g.entry_target_pin.winfo_rooty())
            self.assertLess(g.btn_connect.winfo_rootx(), g.btn_transfer.winfo_rootx())
            if w == 1090:
                self.assertLess(g.entry_target_id.winfo_rootx(), g.btn_connect.winfo_rootx())
            self.assertTrue(g.btn_host_toggle.winfo_ismapped())
            for action in (*g._methods.values(), *g._home_tabs.values()):
                self.assertTrue(action.winfo_ismapped())
                self.assertGreaterEqual(action.winfo_width(), action.winfo_reqwidth())

    def test_local_folder_toggle_rechecks_sessions_even_if_dialog_was_opened_first(self):
        g = self.gui
        g.config.file_transfer_enabled = False
        g.host.server._has_any_client.return_value = False
        g.btn_files.invoke()
        dialog = next(w for w in g.root.winfo_children() if isinstance(w, self.module.tk.Toplevel))
        toggle = next(w for body in dialog.winfo_children() for w in body.winfo_children()
                      if isinstance(w, self.module.tk.Checkbutton))
        g.host.server._has_any_client.return_value = True
        with patch.object(self.module.messagebox, "showinfo") as warning:
            toggle.invoke()
            warning.assert_called_once()
        self.assertFalse(g.config.file_transfer_enabled)
        g.host.save_settings.assert_not_called()
        g.host.server._has_any_client.return_value = False
        toggle.invoke()
        self.assertTrue(g.config.file_transfer_enabled)
        g.host.save_settings.assert_called_once()

    def test_late_refresh_respects_selection_and_keeps_pages_independent(self):
        g = self.gui
        extra = [f"7543{i:04}" for i in range(g._page_rows - 2)]
        g.config.recent_devices = [dict(device_id=did, method="password") for did in (THIRD, SECOND, *extra, FIRST)]
        g._home_tabs["recent"].invoke()
        self.snapshot({SECOND: "B", THIRD: "C", FIRST: "A", **{did: "BB" for did in extra}}, mode="account_graph")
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
