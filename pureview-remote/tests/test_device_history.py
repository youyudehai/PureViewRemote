"""Offline history persistence, credential isolation and migration regressions."""

import base64
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import device_history
from config import AppConfig
from easytier_mgr import EasyTierStatus
from network_info import NetworkInfo

with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
    import server


DEVICE = "12345678"
OTHER = "23456789"
PASSWORD = "  密码 test-Password 123 \t"
CODE = "Code-only-fixture-42"


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        self.cfg = AppConfig.load(self.path)
        # A temporary fake user vault, never a plaintext fallback in app code.
        self.vault = {}

        def dpapi(data, *, protect):
            if protect:
                handle = os.urandom(64)
                self.vault[handle] = data
                return handle
            if data not in self.vault:
                raise OSError("wrong user or damaged data")
            return self.vault[data]

        self.enterContext(patch.object(device_history, "_WINDOWS", True))
        self.dpapi = self.enterContext(patch.object(device_history, "_dpapi", side_effect=dpapi))

    def test_credentials_remain_protected_until_explicit_recall(self):
        self.assertTrue(self.cfg.save_device("1234 5678", PASSWORD, method="password", path=self.path))
        self.assertTrue(self.cfg.save_device(OTHER, " " + CODE + " ", path=self.path))
        text = self.path.read_text(encoding="utf-8")
        for secret in (PASSWORD.strip(), CODE, '"auth_code"'):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, repr(self.cfg.recent_devices))
        self.dpapi.reset_mock()
        loaded = AppConfig.load(self.path)
        loaded.video.fps = 30
        loaded.save(self.path)
        self.dpapi.assert_not_called()
        self.assertEqual(loaded.recall_device(DEVICE, "password"), PASSWORD)
        self.assertEqual(loaded.recall_device(OTHER), CODE)
        self.assertEqual(loaded.recall_device(DEVICE), "")
        self.assertEqual(loaded.recall_device(OTHER, "password"), "")

    def test_blob_cannot_be_transplanted_between_devices_methods_or_purposes(self):
        self.cfg.remember_device(DEVICE, PASSWORD, method="password")
        row = self.cfg.recent_devices[0]
        row["device_id"] = OTHER
        self.assertEqual(self.cfg.recall_device(OTHER, "password"), "")
        row.update(device_id=DEVICE, method="code")
        self.assertEqual(self.cfg.recall_device(DEVICE), "")
        row["method"] = "password"
        handle = next(iter(self.vault))
        self.vault[handle] = b"OtherApplication" + self.vault[handle]
        self.assertEqual(self.cfg.recall_device(DEVICE, "password"), "")
        self.vault.clear()
        self.assertEqual(self.cfg.recall_device(DEVICE, "password"), "")
        self.assertIn("protected_credential", row)

    def test_wrong_user_or_corruption_never_uses_a_plaintext_fallback(self):
        self.cfg.save_device(DEVICE, CODE, path=self.path)
        data = json.loads(self.path.read_text(encoding="utf-8"))
        row = data["recent_devices"][0]
        original = row["protected_credential"]
        row["auth_code"] = "injected-code"
        for bad in ("", 123, [], "!", base64.b64encode(b"unprotected").decode(), original[:-4] + "AAAA"):
            with self.subTest(bad=type(bad)):
                row["protected_credential"] = bad
                self.path.write_text(json.dumps(data), encoding="utf-8")
                loaded = AppConfig.load(self.path)
                self.assertEqual(loaded.recall_device(DEVICE), "")
                self.assertNotIn("injected-code", self.path.read_text(encoding="utf-8"))

    def test_protection_failure_stores_only_the_identifier(self):
        self.cfg.save_device(DEVICE, PASSWORD, method="password", path=self.path)
        self.dpapi.side_effect = OSError("vault unavailable")
        self.assertFalse(self.cfg.save_device(DEVICE, PASSWORD, method="password", path=self.path))
        self.assertEqual(self.cfg.recent_devices[0]["method"], "password")
        self.assertNotIn("protected_credential", self.cfg.recent_devices[0])
        self.assertNotIn(PASSWORD.strip(), self.path.read_text(encoding="utf-8"))
        with patch.object(device_history, "_WINDOWS", False):
            self.assertFalse(self.cfg.save_device(OTHER, CODE, path=self.path))
        self.assertNotIn(CODE, self.path.read_text(encoding="utf-8"))

    def test_empty_login_clears_secret_and_delete_removes_only_selected_row(self):
        self.cfg.save_device(DEVICE, PASSWORD, method="password", path=self.path)
        self.cfg.save_device(OTHER, CODE, path=self.path)
        self.assertTrue(self.cfg.save_device(DEVICE, "", method="password", path=self.path))
        self.assertEqual(len(self.cfg.recent_devices), 2)
        self.assertEqual(self.cfg.recent_devices[0]["device_id"], DEVICE)
        self.assertNotIn("protected_credential", self.cfg.recent_devices[0])
        self.assertEqual(AppConfig.load(self.path).recall_device(DEVICE, "password"), "")
        self.assertTrue(self.cfg.delete_device(OTHER, path=self.path))
        self.assertFalse(self.cfg.delete_device(OTHER, path=self.path))
        loaded = AppConfig.load(self.path)
        self.assertEqual([r["device_id"] for r in loaded.recent_devices], [DEVICE])
        self.assertNotIn("protected_credential", self.path.read_text(encoding="utf-8"))

    def test_legacy_migration_encrypts_opted_in_codes_and_discards_plain_passwords(self):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["recent_devices"] = [
            {"device_id": "1234 5678", "auth_code": CODE, "label": "家里电脑"},
            {"device_id": DEVICE, "auth_code": "old-duplicate"},
            {"device_id": OTHER, "method": "password", "auth_code": PASSWORD, "password": PASSWORD},
            {"device_id": "192.0.2.10", "auth_code": CODE}, {}, None,
        ]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        loaded = AppConfig.load(self.path)
        self.assertEqual(loaded.pin, self.cfg.pin)
        self.assertEqual(len(loaded.recent_devices), 2)
        self.assertEqual(loaded.recent_devices[0]["label"], "家里电脑")
        self.assertEqual(loaded.recall_device(DEVICE), CODE)
        self.assertEqual(loaded.recall_device(OTHER, "password"), "")
        for secret in (CODE, "old-duplicate", PASSWORD.strip(), '"auth_code"'):
            self.assertNotIn(secret, self.path.read_text(encoding="utf-8"))
        self.dpapi.side_effect = OSError("unavailable")
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(AppConfig.load(self.path).recall_device(DEVICE), "")
        self.assertNotIn(CODE, self.path.read_text(encoding="utf-8"))

    def test_limited_history_and_replacement(self):
        for i in range(10):
            self.assertTrue(self.cfg.remember_device(str(12345670 + i), CODE))
        self.assertEqual(len(self.cfg.recent_devices), 8)
        self.assertFalse(self.cfg.remember_device("192.0.2.10", PASSWORD, method="password"))
        self.assertFalse(self.cfg.remember_device(DEVICE, CODE, method="other"))
        self.cfg.remember_device(DEVICE, PASSWORD, method="password")
        self.assertEqual(self.cfg.recall_device(DEVICE), "")
        self.assertEqual(self.cfg.recall_device(DEVICE, "password"), PASSWORD)
        self.assertEqual(len(self.cfg.recent_devices), 8)

    def test_raw_pairing_tokens_are_not_saved_as_public_identifiers(self):
        with patch.object(Path, "replace") as replace:
            for value in ("PV-12345678-654321", "12345678-654321", "1234 5678:654321"):
                self.assertFalse(self.cfg.save_device(value, CODE, path=self.path))
            self.assertFalse(self.cfg.save_device(DEVICE, CODE, method="other", path=self.path))
            replace.assert_not_called()
        self.assertEqual(self.cfg.recent_devices, [])

    def test_failed_atomic_writes_keep_the_last_saved_credential(self):
        self.cfg.save_device(DEVICE, CODE, path=self.path)
        before = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.cfg.save_device(DEVICE, PASSWORD, method="password", path=self.path)
            with self.assertRaises(PermissionError):
                self.cfg.delete_device(DEVICE, path=self.path)
        self.assertEqual(self.cfg.recall_device(DEVICE), CODE)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_migration_io_failure_does_not_overwrite_host_identity(self):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["recent_devices"] = [{"device_id": DEVICE, "auth_code": CODE}]
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with patch.object(Path, "replace", side_effect=PermissionError) as replace:
            with self.assertRaises(PermissionError):
                AppConfig.load(self.path)
            replace.assert_called_once()
        self.assertEqual(AppConfig.load(self.path).device_id, self.cfg.device_id)

    def test_other_saves_cannot_reintroduce_cleartext_or_lose_history(self):
        self.cfg.recent_devices = [{"device_id": DEVICE, "password": PASSWORD, "auth_code": CODE}]
        self.cfg.save(self.path)
        self.assertNotIn(CODE, self.path.read_text(encoding="utf-8"))
        self.assertNotIn(PASSWORD.strip(), self.path.read_text(encoding="utf-8"))
        trust = [{"public_key": "f1" * 32, "name": "trusted laptop"}]
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [pool.submit(self.cfg.save_device, DEVICE, PASSWORD, method="password", path=self.path),
                     pool.submit(self.cfg.save_device, OTHER, CODE, path=self.path),
                     pool.submit(self.cfg.save_trust, trust, self.path),
                     pool.submit(self.cfg.save, self.path)]
            for task in tasks:
                task.result()
        loaded = AppConfig.load(self.path)
        self.assertEqual(loaded.recall_device(DEVICE, "password"), PASSWORD)
        self.assertEqual(loaded.recall_device(OTHER), CODE)
        self.assertEqual(loaded.trusted_devices, trust)

    def test_web_and_udp_state_omit_history(self):
        self.cfg.remember_device(DEVICE, PASSWORD, method="password")
        host = server.PureViewServer.__new__(server.PureViewServer)
        host.config = self.cfg
        host.video = SimpleNamespace(config=self.cfg.video, hot_bitrate=False)
        host.easytier = Mock()
        host.easytier.get_status.return_value = EasyTierStatus()
        with (patch.object(server, "detect_gpu_info", return_value={}),
              patch.object(server, "list_monitors", return_value=[]),
              patch.object(server, "get_network_info", return_value=NetworkInfo())):
            state = json.dumps([host._build_viewer_state(), host._build_state_payload()])
        self.assertNotIn("recent_devices", state)
        self.assertNotIn(self.cfg.recent_devices[0]["protected_credential"], state)


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class WindowsHistoryTests(unittest.TestCase):
    def test_current_windows_user_round_trip(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.json"
        cfg = AppConfig.load(path)
        self.assertTrue(cfg.save_device(DEVICE, PASSWORD, method="password", path=path))
        self.assertNotIn(PASSWORD.strip(), path.read_text(encoding="utf-8"))
        self.assertEqual(AppConfig.load(path).recall_device(DEVICE, "password"), PASSWORD)
