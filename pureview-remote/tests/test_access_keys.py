"""Offline checks of password setup, local trust and identity persistence."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import (load_controller_key, password_key, password_pin, public_key_hex,
                         sign_challenge, valid_public_key, verify_signature)
from config import AppConfig
from tests import desktop_imports, destroy_tk_root

with desktop_imports():
    import gui_app


PASSWORD = "Offline-fixture01"
DEVICE = "12345678"


class KeyTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt" or os.getenv("DISPLAY"), "Tk display required")
    def test_local_password_and_long_term_approval_buttons(self):
        cfg = AppConfig()
        cfg.ensure_secrets()
        with (patch("device_center.DeviceCenter.start"), patch.object(AppConfig, "load", return_value=cfg), patch.object(gui_app, "TrayIcon"),
              patch.object(gui_app, "_HostEngine"), patch.object(gui_app.PureViewGUI, "_probe_hardware_bg")):
            app = gui_app.PureViewGUI()
            self.addCleanup(destroy_tk_root, app.root)
            app.host.server = None
            app.host.running = True
            app.host._trust_device_async = AsyncMock(return_value=True)
            app.root.update()
            self.assertTrue(app.btn_password.winfo_ismapped())
            self.assertTrue(app.btn_trust.winfo_ismapped())

            def click(dialog, text):
                buttons = [btn for row in dialog.winfo_children() for btn in row.winfo_children()
                           if isinstance(btn, gui_app.tk.Button)]
                next(btn for btn in buttons if btn.cget("text") == text).invoke()

            with patch.object(app, "_request_access_change") as change:
                app.btn_password.invoke()
                app.root.update()
                dialog = next(w for w in app.root.winfo_children() if isinstance(w, gui_app.tk.Toplevel))
                fields = [w for w in dialog.winfo_children() if isinstance(w, gui_app.tk.Entry)]
                self.assertEqual(len(fields), 2)
                for field in fields:
                    self.assertTrue(field.cget("show"))
                    field.insert(0, PASSWORD)
                click(dialog, "保存并开启无人值守")
                change.assert_called_once_with(True, password=PASSWORD)

            async def approve():
                key = public_key_hex(Ed25519PrivateKey.generate())
                pending = asyncio.create_task(app._handle_approval_async("laptop", "127.0.0.1", key,
                                                                         files_only=True))
                await asyncio.sleep(0)
                app.root.update()
                self.assertIn("文件传输", app._approval_window.title())
                buttons = [btn.cget("text") for row in app._approval_window.winfo_children()
                           for btn in row.winfo_children() if isinstance(btn, gui_app.tk.Button)]
                self.assertCountEqual(buttons, ["允许本次传输", "拒绝"])
                click(app._approval_window, "允许本次传输")
                self.assertTrue(await asyncio.wait_for(pending, 2))
                app.host._trust_device_async.assert_not_awaited()
                pending = asyncio.create_task(app._handle_approval_async("laptop", "127.0.0.1", key))
                await asyncio.sleep(0)
                app.root.update()
                click(app._approval_window, "允许并长期授权")
                self.assertTrue(await asyncio.wait_for(pending, 2))
                app.host._trust_device_async.assert_awaited_once_with(key, "laptop")
                app.root.update()

            asyncio.run(approve())

    def test_password_compatibility_and_domain_separation(self):
        key = password_key(PASSWORD, DEVICE)
        public = public_key_hex(key)
        self.assertEqual(public, "2e8dd1a266d349b08d256c5dca2f7a9ebf03f6972987f93e8c84cfa2022a150b")
        self.assertEqual(password_pin(key), "81127fce2483476d")
        nonce = "2f" * 32
        sig = sign_challenge(key, "password", DEVICE, nonce)
        self.assertTrue(verify_signature(public, "password", DEVICE, nonce, sig))
        self.assertFalse(verify_signature(public, "device", DEVICE, nonce, sig))
        self.assertFalse(verify_signature(public, "password", "11111111", nonce, sig))
        self.assertFalse(verify_signature(public, "password", DEVICE, "ff" * 32, sig))
        for bad in (None, {}, "01" + "00" * 31, "0" * 64, "g" * 64, "f" * 65):
            self.assertFalse(valid_public_key(bad))
            self.assertFalse(verify_signature(bad, "password", DEVICE, nonce, sig))

    def test_identity_is_protected_or_unavailable(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "controller.key"
        key = load_controller_key(path)
        if os.name != "nt":
            self.assertIsNone(key)
            self.assertFalse(path.exists())
            return
        self.assertIsNotNone(key)
        self.assertNotIn(key.private_bytes_raw(), path.read_bytes())
        self.assertEqual(public_key_hex(key), public_key_hex(load_controller_key(path)))
        path.write_bytes(b"damaged")
        self.assertIsNone(load_controller_key(path))
        self.assertEqual(path.read_bytes(), b"damaged")

    def test_unchecked_password_is_not_retained_for_a_pending_connection(self):
        gui = gui_app.PureViewGUI.__new__(gui_app.PureViewGUI)
        gui.client_tunnel = gui._saved_selection = None
        gui.config = AppConfig()
        gui.config.remember_device(DEVICE)
        gui.host, gui.btn_connect, gui.var_remember = Mock(), Mock(), Mock()
        gui._connection_view = Mock()
        gui.var_remember.get.return_value = False
        gui.var_target_id, gui.var_target_pin, gui.var_method = Mock(), Mock(), Mock()
        gui.var_target_id.get.return_value = DEVICE
        gui.var_method.get.return_value = "password"
        gui.var_target_pin.get.return_value = PASSWORD
        with patch.object(gui_app, "EasyTierClientTunnel") as tunnel:
            gui._on_connect_click()
            self.assertTrue(tunnel.call_args.kwargs["password_mode"])
            tunnel.return_value.start.assert_called_once()
        gui.var_target_pin.set.assert_called_with("")
        self.assertEqual(gui._pending_history, (DEVICE, "password", ""))
        gui.host.update_history.assert_not_called()
        self.assertEqual(gui.config.recent_devices[0]["method"], "code")
        self.assertNotIn(PASSWORD, str(gui.config.recent_devices))


class AccessLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        self.enterContext(patch.object(gui_app, "CONFIG_PATH", self.path))
        self.host = host = gui_app._HostEngine.__new__(gui_app._HostEngine)
        self.cfg = host.config = AppConfig.load(self.path)
        host._settings_lock = asyncio.Lock()
        host.running = True
        host.on_state_change, host.on_event = Mock(), Mock()
        host._start_locked = AsyncMock()
        self.server = host.server = Mock(_stopping=False, stop=AsyncMock())
        self.server._has_any_client.return_value = False
        self.key = public_key_hex(Ed25519PrivateKey.generate())

    async def test_password_rotates_access_and_leaves_pin_attended(self):
        previous = self.cfg.make_pair_token()
        await self.host._trust_device_async(self.key, "laptop")
        await self.host._change_access_async(True, password=PASSWORD)
        self.server.stop.assert_awaited_once()
        self.host._start_locked.assert_awaited_once()
        saved = AppConfig.load(self.path)
        self.assertTrue(saved.password_active)
        self.assertTrue(saved.require_approval)
        self.assertFalse(saved.unattended_active)
        self.assertFalse(saved.verify_pin_or_token(token=previous))
        self.assertFalse(saved.trusted_devices)
        self.assertEqual(saved.password_public_key, self.cfg.password_public_key)
        self.assertEqual(saved.easytier.network_secret, self.cfg.easytier.network_secret)
        self.assertNotIn(PASSWORD, self.path.read_text("utf-8"))
        await self.host._change_access_async(False)
        updated = AppConfig.load(self.path)
        self.assertFalse(updated.password_active)
        self.assertFalse(updated.password_public_key)
        self.assertFalse(updated.verify_pin_or_token(pin=saved.pin))

    async def test_no_grants_during_a_remote_session_or_with_weak_password(self):
        for weak in ("", "short123", "a1" * 12, "lowercaseonly", " " + PASSWORD):
            self.assertFalse(gui_app._strong_password(weak))
        with self.assertRaises(ValueError):
            await self.host._change_access_async(True, password="short")
        self.server._has_any_client.return_value = True
        with self.assertRaises(RuntimeError):
            await self.host._change_access_async(True, password=PASSWORD)
        self.assertFalse(await self.host._trust_device_async(self.key, "laptop"))
        self.server.stop.assert_not_awaited()
        self.assertFalse(self.cfg.trusted_devices)

    async def test_grants_survive_restart_and_revoke_only_selected_key(self):
        other = public_key_hex(Ed25519PrivateKey.generate())
        for key in (self.key, self.key, other):
            self.assertTrue(await self.host._trust_device_async(key, "same name"))
        self.assertEqual(len(AppConfig.load(self.path).trusted_devices), 2)
        await self.host._revoke_device_async(self.key)
        self.server.stop.assert_awaited_once()
        self.host._start_locked.assert_awaited_once()
        saved = AppConfig.load(self.path)
        self.assertFalse(saved.is_trusted(self.key))
        self.assertTrue(saved.is_trusted(other))

    async def test_failed_write_grants_nothing(self):
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertFalse(await self.host._trust_device_async(self.key, "laptop"))
        self.assertFalse(self.cfg.is_trusted(self.key))
        self.assertFalse(AppConfig.load(self.path).trusted_devices)

    async def test_missing_host_secret_requires_new_local_approval(self):
        await self.host._trust_device_async(self.key, "laptop")
        data = json.loads(self.path.read_text("utf-8"))
        del data["token_secret"]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(AppConfig.load(self.path).trusted_devices)
