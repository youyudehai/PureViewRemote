"""Desktop lifecycle and local access changes without touching the network."""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from config import AppConfig
from pairing import parse_connect_token
from tests import destroy_tk_root

with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
    import gui_app


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.gui = gui = gui_app.PureViewGUI.__new__(gui_app.PureViewGUI)
        gui.config = AppConfig()
        gui.config.ensure_secrets()
        gui.root = Mock()
        gui.host = Mock(running=True)
        gui.tray = Mock(available=True)
        gui._exiting = gui._changing_access = False
        gui._approval_window = None
        gui.show_pin = True
        gui.lbl_pin = Mock()
        gui.btn_eye = Mock()
        gui._log_from_thread = Mock()
        gui.client_tunnel = None

    def test_close_hides_and_masks_but_preserves_host_and_client(self):
        gui = self.gui
        gui.client_tunnel = Mock()
        gui._on_close()
        gui.root.withdraw.assert_called_once()
        self.assertFalse(gui.show_pin)
        gui.host.stop.assert_not_called()
        gui.client_tunnel.stop.assert_not_called()
        gui.tray.stop.assert_not_called()
        gui._show_window()
        gui.root.deiconify.assert_called_once()

    def test_no_tray_falls_back_to_taskbar_and_lost_icon_restores(self):
        gui = self.gui
        gui.tray.available = False
        gui._on_close()
        gui.root.iconify.assert_called_once()
        gui.root.withdraw.assert_not_called()
        gui._tray_unavailable()
        gui.root.deiconify.assert_called_once()
        self.assertIn("关于与帮助", gui._log_from_thread.call_args.args[0])

    def test_explicit_exit_stops_service_once_before_destroy(self):
        gui = self.gui
        gui.host.stop.return_value.done.side_effect = [False, True]
        gui._quit()
        gui._quit()
        gui.root.after.call_args.args[1]()
        gui.root.destroy.assert_not_called()
        gui.root.after.call_args.args[1]()
        gui.host.stop.assert_called_once()
        gui.tray.stop.assert_called_once()
        gui.root.destroy.assert_called_once()

    def test_cancelling_opt_in_does_not_change_access_or_keys(self):
        gui = self.gui
        gui.var_unattended = Mock()
        gui.var_unattended.get.return_value = True
        original = gui.config.connect_token()
        with patch.object(gui_app.messagebox, "askyesno", return_value=False) as confirm:
            gui._on_unattended_toggle()
        self.assertEqual(confirm.call_args.kwargs["default"], "no")
        gui.var_unattended.set.assert_called_once_with(False)
        gui.host.change_access.assert_not_called()
        self.assertEqual(original, gui.config.connect_token())

    def test_copy_does_not_show_the_code_in_status(self):
        gui = self.gui
        gui.btn_copy_token = Mock()
        gui._log_from_thread = Mock()
        gui._copy_full_token()
        gui.root.clipboard_append.assert_called_once_with(gui.config.connect_token())
        self.assertNotIn(gui.config.pin, gui._log_from_thread.call_args.args[0])

    @unittest.skipUnless(os.name == "nt", "Windows Tk")
    def test_windows_main_window_closes_to_tray_and_restores_without_network(self):
        with (patch("device_center.DeviceCenter.start"), patch.object(gui_app.AppConfig, "load", return_value=self.gui.config),
              patch.object(gui_app, "_HostEngine"),
              patch.object(gui_app, "TrayIcon"),
              patch.object(gui_app.PureViewGUI, "_probe_hardware_bg")):
            app = gui_app.PureViewGUI()
            async def check_request():
                app._on_close()
                pending = asyncio.create_task(app._handle_approval_async("Offline test", "127.0.0.1"))
                await asyncio.sleep(0)
                app.root.update()
                self.assertEqual(app.root.state(), "normal")
                dialog = app._approval_window
                self.assertIsNotNone(dialog)
                buttons = [button for row in dialog.winfo_children() for button in row.winfo_children()
                           if isinstance(button, gui_app.tk.Button)]
                next(btn for btn in buttons if btn.cget("text") == "拒绝").invoke()
                self.assertFalse(await asyncio.wait_for(pending, 2))
                self.assertIsNone(app._approval_window)

            try:
                app.root.update()
                self.assertTrue(app.chk_unattended.winfo_ismapped())
                self.assertFalse(app.var_unattended.get())
                app._on_close()
                app.root.update()
                self.assertEqual(app.root.state(), "withdrawn")
                app.host.stop.assert_not_called()
                app._show_window()
                app.root.update()
                self.assertEqual(app.root.state(), "normal")
                asyncio.run(check_request())
            finally:
                destroy_tk_root(app.root)


class AccessChangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "config.json"
        self.enterContext(patch.object(gui_app, "CONFIG_PATH", self.path))
        self.host = host = gui_app._HostEngine.__new__(gui_app._HostEngine)
        host.config = AppConfig.load(self.path)
        host._settings_lock = asyncio.Lock()
        host.running = True
        host.on_state_change = Mock()
        host._start_locked = AsyncMock()
        host.server = Mock()
        host.server.stop = AsyncMock()
        host.server._has_any_client.return_value = False

    async def test_service_stop_revokes_account_grants_before_waiting_for_shutdown(self):
        host = self.host
        grants = host.config.account_grants = Mock()

        async def check_shutdown():
            self.assertFalse(host.running)
            grants.reset.assert_called_once_with()

        host.server.stop.side_effect = check_shutdown
        await host._stop_locked()
        self.assertIsNone(host.server)

    async def test_local_opt_in_rotates_keys_and_only_then_resumes(self):
        host, config, server = self.host, self.host.config, self.host.server
        old_pin, old_token, old_secret = config.pin, config.make_pair_token(), config.easytier.network_secret

        async def check_saved():
            saved = AppConfig.load(self.path)
            self.assertTrue(saved.unattended_active)
            self.assertEqual(saved.pin, config.pin)
            self.assertEqual(saved.make_pair_token(), config.make_pair_token())
            self.assertEqual(saved.easytier.network_secret, config.easytier.network_secret)

        host._start_locked.side_effect = check_saved
        await host._change_access_async(True)
        server.stop.assert_awaited_once()
        host._start_locked.assert_awaited_once()
        self.assertRegex(config.pin, r"^[A-Za-z0-9]{16}$")
        self.assertEqual(parse_connect_token(config.connect_token()), (config.device_id, config.pin))
        self.assertFalse(config.verify_pin_or_token(old_pin, old_token))
        self.assertNotEqual(old_secret, config.easytier.network_secret)

    async def test_active_remote_cannot_turn_on_unattended(self):
        self.host.server._has_any_client.return_value = True
        with self.assertRaises(RuntimeError):
            await self.host._change_access_async(True)
        self.assertFalse(self.host.config.unattended_active)
        self.host.server.stop.assert_not_called()

    async def test_disable_invalidates_credentials_and_preserves_pause(self):
        host = self.host
        host.running = False
        await host._change_access_async(True)
        pin, token = host.config.pin, host.config.make_pair_token()
        await host._change_access_async(False)
        saved = AppConfig.load(self.path)
        self.assertFalse(saved.unattended_active)
        self.assertTrue(saved.require_approval)
        self.assertFalse(saved.verify_pin_or_token(pin, token))
        host._start_locked.assert_not_called()

    async def test_failed_save_keeps_service_stopped_and_never_enables(self):
        before = self.path.read_bytes()
        with patch.object(AppConfig, "save", side_effect=PermissionError), self.assertRaises(PermissionError):
            await self.host._change_access_async(True)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.host.config.unattended_active)
        self.assertFalse(self.host.running)
        self.host._start_locked.assert_not_called()
