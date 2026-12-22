"""Exercise the launcher's real Tk controls with no host, viewer, or network."""

import os
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import device_history
from config import AppConfig
from tests import desktop_imports, destroy_tk_root

DEVICE = "12345678"
OTHER = "87654321"
PASSWORD = "Offline-fixture01"
CODE = "TestCode-42"


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class RecentDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with desktop_imports():
            import gui_app
        cls.module = gui_app

    def setUp(self):
        gui_app = self.module
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        if os.name != "nt":
            # Use real per-user DPAPI on Windows. Keep an ephemeral vault on Xvfb.
            vault = {}

            def fake_dpapi(data, *, protect):
                if not protect:
                    return vault[data]
                handle = os.urandom(32)
                vault[handle] = data
                return handle

            self.enterContext(patch.object(device_history, "_WINDOWS", True))
            self.enterContext(patch.object(device_history, "_dpapi", fake_dpapi))

        self.tunnel = self.enterContext(patch.object(gui_app, "EasyTierClientTunnel",
                                                    side_effect=lambda **kw: Mock()))
        self.enterContext(patch.object(gui_app.messagebox, "showwarning"))
        config = AppConfig(device_id="11112222")
        config.ensure_secrets()
        config.save(self.path)
        self.open_launcher(config)

    def open_launcher(self, config):
        gui_app = self.module
        self.gui = gui = gui_app.PureViewGUI.__new__(gui_app.PureViewGUI)
        gui.config = config
        gui.root = gui_app.tk.Tk()
        self.window = self.enterContext(ExitStack())
        self.window.callback(destroy_tk_root, gui.root)
        gui.root.withdraw()
        gui.show_pin = gui._exiting = gui._changing_access = False
        gui.client_tunnel = gui._approval_window = None
        gui.tray, gui.host = Mock(available=True), Mock(running=True)
        gui.host.update_history.side_effect = self.persist
        # Futures here complete synchronously. Keep callback ordering without
        # waiting for a wall-clock timer or running a worker thread.
        schedule = gui.root.after
        gui.root.after = lambda delay, fn, *args: schedule(0, fn, *args)
        gui.root.report_callback_exception = Mock()
        gui._build_ui()
        gui.root.update()

    def tearDown(self):
        self.gui.root.report_callback_exception.assert_not_called()
        self.assertFalse(self.gui._history_jobs)
        self.assertNotIn(PASSWORD, self.path.read_text(encoding="utf-8"))

    def persist(self, did, method, secret, *, remove=False):
        cfg = self.gui.config
        result = cfg.delete_device(did, path=self.path) if remove else cfg.save_device(
            did, secret, method=method, path=self.path)
        future = Future()
        future.set_result(result)
        return future

    def seed(self, did=DEVICE, secret=PASSWORD, method="password"):
        self.assertTrue(self.gui.config.save_device(did, secret, method=method, path=self.path))
        self.gui._refresh_recent_list()
        return self.gui.config.recent_devices[0]

    def row_action(self, *, delete=False):
        row = self.gui._recent_box.winfo_children()[0]
        action = next(w for w in row.winfo_children()
                      if isinstance(w, self.module.Action) and (w._symbol == "trash") == delete)
        action.invoke()
        self.gui.root.update()

    def status(self, state):
        self.tunnel.call_args.kwargs["on_status"](state, "offline test")
        self.gui.root.update()

    def test_reopen_restores_explicit_choices_but_no_target_secret_or_auto_connection(self):
        g = self.gui
        g.host.save_settings.side_effect = lambda: g.config.save(self.path)
        g.host.save_settings.assert_not_called()
        g._methods["password"].invoke()
        g.var_target_id.set(OTHER)
        g.var_target_pin.set(PASSWORD)
        g.var_remember.set(True)
        g._home_tabs["synced"].invoke()
        g._resolution_buttons["controller"].invoke()
        g._resolution_buttons["controller"].invoke()
        self.assertEqual(g.host.save_settings.call_count, 3)
        self.assertTrue(g._try_parse_token_into_fields(f"PV-{OTHER}-654321"))
        self.assertEqual(g.var_method.get(), "code")
        self.assertEqual(g.host.save_settings.call_count, 3)
        self.assertFalse(g.config.recent_devices)
        g.root.report_callback_exception.assert_not_called()

        self.window.close()
        self.open_launcher(AppConfig.load(self.path))
        new = self.gui
        self.assertEqual(new.var_method.get(), "password")
        self.assertEqual(new._home_mode, "synced")
        self.assertEqual(new.resolution_mode, "controller")
        self.assertTrue(new._resolution_override)
        self.assertEqual((new.var_target_id.get(), new.var_target_pin.get()), ("", ""))
        self.assertFalse(new.var_remember.get())
        new.host.save_settings.assert_not_called()
        self.tunnel.assert_not_called()

    def test_file_only_uses_recalled_password_without_consuming_desktop_resolution(self):
        g = self.gui
        g._on_recent_select(self.seed())
        g._resolution_buttons["controller"].invoke()
        g.btn_transfer.invoke()
        params = self.tunnel.call_args.kwargs
        self.assertTrue(params["files_only"])
        self.assertEqual((params["device_id"], params["password_mode"], params["auth_code"]),
                         (DEVICE, True, PASSWORD))
        self.assertFalse(params["resolution_override"])
        self.assertNotIn("account_seed", params)
        self.assertEqual(g.entry_target_pin.get(), "")
        self.assertEqual(g._client_title["text"], "文件传输")
        self.assertEqual(g.btn_transfer._text, "取消连接")
        client = g.client_tunnel
        client.start.assert_called_once_with(auto_open_window=True)
        g.btn_connect.invoke()
        g._resolution_buttons["remote"].invoke()
        client.cancel.assert_not_called()
        self.status("connected")
        g.host.update_history.assert_not_called()
        self.status("authenticated")
        self.assertEqual(g.btn_transfer._text, "断开连接")
        self.assertEqual(g.config.launcher.resolution, "controller")
        g.host.update_history.assert_called_once_with(DEVICE, "password", PASSWORD, remove=False)
        g.btn_transfer.invoke()
        client.cancel.assert_called_once()
        self.assertIsNone(g.client_tunnel)
        self.assertEqual(g.btn_transfer._text, "文件传输")
        self.row_action()
        desktop = self.tunnel.call_args.kwargs
        self.assertFalse(desktop.get("files_only", False))
        self.assertTrue(desktop["resolution_override"])
        self.assertEqual(desktop["resolution_mode"], "controller")
        params["on_status"]("stopped", "旧文件窗口已关闭")
        g.root.update()
        g.btn_transfer.invoke()
        self.assertIsNotNone(g.client_tunnel)
        g.client_tunnel.cancel.assert_not_called()
        self.assertEqual(self.tunnel.call_count, 2)

    def test_file_only_validates_target_and_never_falls_back_to_remote_desktop(self):
        g = self.gui
        g.var_target_id.set(g.config.device_id)
        g.var_target_pin.set(CODE)
        g.btn_transfer.invoke()
        g._on_recent_select(self.seed())
        g.var_target_id.set(OTHER)
        g.btn_transfer.invoke()
        self.tunnel.assert_not_called()
        g.var_target_id.set(f"PV-{OTHER}-654321")
        g.btn_transfer.invoke()
        params = self.tunnel.call_args.kwargs
        self.assertTrue(params["files_only"])
        self.assertEqual((params["device_id"], params["password_mode"], params["auth_code"]),
                         (OTHER, False, "654321"))
        self.status("error")
        self.tunnel.assert_called_once()
        g.host.update_history.assert_not_called()
        self.assertEqual(g.btn_connect._text, "连接电脑")
        self.assertEqual(g.btn_transfer._text, "文件传输")
        self.assertEqual(g.entry_target_id["state"], "normal")
        self.assertIsNone(g.client_tunnel)

    def test_stream_size_selection_applies_to_next_connection_and_saved_device(self):
        g = self.gui
        self.seed()
        self.row_action()
        self.assertEqual(self.tunnel.call_args.kwargs["resolution_mode"], "remote")
        self.assertFalse(self.tunnel.call_args.kwargs["resolution_override"])
        g._resolution_buttons["controller"].invoke()
        self.assertIn("F8", g.lbl_client_status["text"])
        self.tunnel.assert_called_once()
        g.client_tunnel.cancel.assert_not_called()
        self.status("stopped")
        self.row_action()
        self.assertEqual(self.tunnel.call_args.kwargs["resolution_mode"], "controller")
        self.assertTrue(self.tunnel.call_args.kwargs["resolution_override"])
        self.status("stopped")
        g.var_target_id.set("192.0.2.1")
        g._methods["code"].invoke()
        g.var_target_pin.set(CODE)
        g._resolution_buttons["remote"].invoke()
        g.btn_connect.invoke()
        self.assertEqual(self.tunnel.call_args.kwargs["resolution_mode"], "remote")
        self.assertTrue(self.tunnel.call_args.kwargs["resolution_override"])
        self.assertEqual(self.tunnel.call_args.kwargs["device_id"], "192.0.2.1")

    def test_retry_preserves_resolution_until_success_then_uses_device_preference(self):
        g = self.gui
        g.host.save_settings.side_effect = lambda: g.config.save(self.path)
        self.seed()
        g._resolution_buttons["controller"].invoke()
        self.row_action()
        self.status("error")
        self.assertEqual(AppConfig.load(self.path).launcher.resolution, "controller")
        self.row_action()
        self.assertTrue(self.tunnel.call_args.kwargs["resolution_override"])
        self.assertEqual(self.tunnel.call_args.kwargs["resolution_mode"], "controller")
        self.status("authenticated")
        self.assertEqual(AppConfig.load(self.path).launcher.resolution, "last")
        self.assertEqual(g.config.launcher.method, "code")  # History recall is not a tab choice.
        self.status("stopped")
        self.row_action()
        self.assertFalse(self.tunnel.call_args.kwargs["resolution_override"])
        self.status("stopped")
        g._resolution_buttons["remote"].invoke()
        g._resolution_buttons["last"].invoke()
        self.row_action()
        self.assertFalse(self.tunnel.call_args.kwargs["resolution_override"])

    def test_same_choice_during_login_is_reserved_for_next_connection(self):
        g = self.gui
        self.seed()
        g._resolution_buttons["remote"].invoke()
        self.row_action()
        self.status("connected")
        g._resolution_buttons["remote"].invoke()
        self.status("authenticated")
        self.status("stopped")
        self.row_action()
        self.assertTrue(self.tunnel.call_args.kwargs["resolution_override"])
        self.assertEqual(self.tunnel.call_args.kwargs["resolution_mode"], "remote")

    def test_password_recorded_once_after_authentication_and_reconnected_in_one_click(self):
        g = self.gui
        g.entry_target_id.insert(0, "1234 5678")
        g._methods["password"].invoke()
        self.assertFalse(g.var_remember.get())
        g.entry_target_pin.insert(0, PASSWORD)
        g.chk_remember.invoke()
        g.btn_connect.invoke()
        self.assertEqual(g.entry_target_pin.get(), "")
        self.status("connected")
        g.host.update_history.assert_not_called()
        self.assertFalse(AppConfig.load(self.path).recent_devices)
        self.status("authenticated")
        self.status("authenticated")
        g.host.update_history.assert_called_once_with(DEVICE, "password", PASSWORD, remove=False)
        self.assertIsNone(g._pending_history)
        self.status("stopped")
        g.config = AppConfig.load(self.path)
        self.assertIn("protected_credential", g.config.recent_devices[0])
        g._refresh_recent_list()
        self.row_action()
        self.assertEqual(self.tunnel.call_count, 2)
        params = self.tunnel.call_args.kwargs
        self.assertEqual((params["device_id"], params["password_mode"], params["auth_code"]),
                         (DEVICE, True, PASSWORD))
        g.client_tunnel.start.assert_called_once_with(auto_open_window=True)

    def test_failure_cancel_and_stale_success_do_not_replace_history(self):
        g = self.gui
        self.seed()
        before = self.path.read_bytes()
        self.row_action()
        stale = self.tunnel.call_args.kwargs["on_status"]
        self.status("error")
        self.assertIsNone(g._pending_history)
        self.row_action()
        active = g.client_tunnel
        stale("authenticated", "late message from old viewer")
        g.root.update()
        self.assertIs(g.client_tunnel, active)
        g.btn_connect.invoke()
        active.cancel.assert_called_once()
        self.status("authenticated")
        g.host.update_history.assert_not_called()
        self.assertIsNone(g._pending_history)
        self.assertEqual(self.path.read_bytes(), before)

    def test_recalled_password_cannot_follow_an_edited_destination_or_method(self):
        g = self.gui
        item = self.seed()
        for target in (OTHER, "192.0.2.5:8443"):
            g._on_recent_select(item)
            self.assertEqual(g.var_target_pin.get(), PASSWORD)
            g.var_target_id.set(target)
            self.assertEqual(g.var_target_pin.get(), "")
            self.assertFalse(g.var_remember.get())
            g.btn_connect.invoke()
            self.tunnel.assert_not_called()
        self.assertEqual(g.chk_remember.cget("state"), "disabled")
        g._on_recent_select(item)
        g._methods["code"].invoke()
        self.assertEqual(g.var_target_pin.get(), "")
        self.assertFalse(g.var_remember.get())
        g._on_recent_select(item)
        g.var_target_id.set(f"PV-{OTHER}-654321")
        g.btn_connect.invoke()
        params = self.tunnel.call_args.kwargs
        self.assertEqual((params["device_id"], params["password_mode"], params["auth_code"]),
                         (OTHER, False, "654321"))
        self.status("authenticated")
        self.assertEqual(g.config.recall_device(OTHER), "")
        self.assertEqual(g.config.recall_device(DEVICE, "password"), PASSWORD)

    def test_unchecking_forgets_only_after_success_and_reconnect_requires_input(self):
        g = self.gui
        g._on_recent_select(self.seed(DEVICE, CODE, "code"))
        self.assertEqual(g.var_target_pin.get(), CODE)
        g.chk_remember.invoke()
        g.btn_connect.invoke()
        self.status("connected")
        self.assertEqual(AppConfig.load(self.path).recall_device(DEVICE), CODE)
        self.status("authenticated")
        self.status("stopped")
        row = AppConfig.load(self.path).recent_devices[0]
        self.assertEqual(row["device_id"], DEVICE)
        self.assertNotIn("protected_credential", row)
        self.row_action()
        self.assertEqual(g.var_target_pin.get(), "")
        self.tunnel.assert_called_once()

    def test_delete_confirms_and_clears_only_the_selected_device(self):
        g = self.gui
        self.seed(OTHER, CODE, "code")
        g._on_recent_select(self.seed())
        with patch.object(self.module.messagebox, "askyesno", side_effect=[False, True]):
            self.row_action(delete=True)
            self.assertEqual(g.var_target_pin.get(), PASSWORD)
            g.host.update_history.assert_not_called()
            self.row_action(delete=True)
        self.assertEqual(g.var_target_pin.get(), "")
        self.assertEqual(g.var_target_id.get(), "")
        self.assertFalse(g.var_remember.get())
        saved = AppConfig.load(self.path)
        self.assertEqual([r["device_id"] for r in saved.recent_devices], [OTHER])
        self.assertEqual(saved.recall_device(OTHER), CODE)

    def test_closing_main_hides_to_tray_and_viewer_exit_ends_only_the_tunnel(self):
        g = self.gui
        self.seed()
        self.row_action()
        self.status("authenticated")
        client = g.client_tunnel
        g.root.deiconify()
        g.root.update()
        g._on_close()
        g.root.update()
        self.assertEqual(g.root.state(), "withdrawn")
        client.cancel.assert_not_called()
        self.assertIs(g.client_tunnel, client)
        self.status("stopped")
        self.assertIsNone(g.client_tunnel)
        self.assertEqual(g.root.state(), "withdrawn")
        g.tray.stop.assert_not_called()
        g.host.stop.assert_not_called()
        self.assertFalse(g._exiting)
