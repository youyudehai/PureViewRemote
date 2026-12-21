"""Opt-in phone records, with isolated OneDrive folders and mocked Microsoft Graph."""
import base64
import gc
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from cloud_directory import new_key
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, Snapshot, SyncService
from config import AppConfig
from device_center import DeviceCenter
from mobile_pairing import MobileRecord, pairing_links
from onedrive_graph import GraphStore
from tests import destroy_tk_root
from tests.test_onedrive_graph import ACCOUNT, TOKEN, page, record, response, root


DID, OTHER = "12345678", "87654321"


def host(did=DID, digest=b"a"):
    config = AppConfig(device_id=did, port=9443, cert_spki_pin=base64.b64encode(digest * 32).decode())
    config.ensure_secrets()
    return config


class MobileCloudTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.folder = self.base / "PureView Remote - Account"
        self.enterContext(patch("onedrive_folder.discover_roots", return_value=[self.base]))
        self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda data, protect: data[::-1]))
        self.config = host()
        self.record = MobileRecord.from_host(self.config, running=True)
        self.path = self.folder / self.record.name
        self.sync = SyncService(DID, LocalProfile(self.base / "profile" / "onedrive.bin"))

    def enroll(self):
        self.sync.setup_account("account_folder", self.base, "书房")

    def test_explicit_publish_exact_mesh_bytes_preserves_v17_and_replaces_old_pin(self):
        self.enroll()
        original = {p: p.read_bytes() for p in self.folder.iterdir()}
        self.assertEqual(len(original), 1)
        self.assertFalse(self.path.exists())
        self.sync.publish_mobile(self.record)
        self.assertEqual(self.path.name, "pvm1-12345678.pvlink")
        state = {"network": {"lan_ips": ["192.168.1.1"], "easytier_running": True},
                 "pair_token": self.config.make_pair_token()}
        self.assertEqual(self.path.read_bytes(), pairing_links(self.config, state).mesh.encode("utf-8"))
        self.assertEqual({p: p.read_bytes() for p in self.folder.glob("*.pvlist")}, original)
        self.assertEqual(set(self.sync.local.read()["sources"]), {p.name for p in original})
        with patch("onedrive_folder.os.replace") as replace:
            self.sync.publish_mobile(self.record)
            replace.assert_not_called()
        updated = MobileRecord.from_host(host(digest=b"b"), running=True)
        self.sync.publish_mobile(updated)
        self.sync.refresh()
        self.assertEqual(self.sync.state.items, {DID: "书房"})
        self.sync.unlink()
        self.assertEqual(self.path.read_bytes(), updated.payload)

    def test_refuse_unlisted_device_or_changed_profile(self):
        self.enroll()
        second = SyncService(OTHER, LocalProfile(self.base / "second" / "onedrive.bin"))
        second.setup_account("account_folder", self.base, "公司")
        with self.assertRaises(UserSyncError):
            self.sync.publish_mobile(MobileRecord.from_host(host(OTHER), running=True))
        second.refresh(target=DID, label=None)
        self.assertIn(DID, self.sync.state.items)
        with self.assertRaisesRegex(UserSyncError, "移除"):
            self.sync.publish_mobile(self.record)
        self.assertNotIn(DID, self.sync.state.items)
        self.sync.local.clear()
        with self.assertRaises(UserSyncError):
            self.sync.publish_mobile(self.record)
        self.assertFalse(list(self.folder.glob("*.pvlink")))

    def test_no_publication_for_shared_key_or_legacy_account(self):
        for mode in ("shared", "folder"):
            self.sync.setup(mode, str(self.base), new_key(), "办公室", True)
            with self.assertRaises(UserSyncError):
                self.sync.publish_mobile(self.record)
            self.sync.unlink()
            for item in (self.base / "PureView Remote").glob("*.pvault"):
                item.unlink()
        self.assertFalse(list(self.base.rglob("*.pvlink")))

    def test_reject_malformed_old_file_and_conflict_copy_without_breaking_directory(self):
        self.enroll()
        self.path.write_bytes(b"unrelated")
        with self.assertRaises(UserSyncError):
            self.sync.publish_mobile(self.record)
        self.assertEqual(self.path.read_bytes(), b"unrelated")
        self.path.rename(self.folder / "pvm1-12345678 (1).pvlink")
        with self.assertRaisesRegex(UserSyncError, "冲突"):
            self.sync.publish_mobile(self.record)
        self.sync.refresh()
        self.assertEqual(self.sync.state.items, {DID: "书房"})

    def test_no_password_token_or_arbitrary_content_permitted(self):
        link = self.record.payload
        for invalid in (link + b"\n", link.replace(b"/#", b"/?pair=secret#"),
                        link.replace(b"&mesh=1", b""), link.replace(b":9443", b":65536"),
                        link.replace(b"12345678", b"87654321"), link.replace(b"10.126.126.1", b"10.0.0.2")):
            with self.assertRaises(UserSyncError):
                MobileRecord(DID, invalid)
        with self.assertRaises(UserSyncError):
            MobileRecord.from_host(self.config, running=False)
        with patch.object(self.config, "use_tls", False), self.assertRaises(UserSyncError):
            MobileRecord.from_host(self.config, running=True)
        with patch.object(self.config.easytier, "peers", []), self.assertRaises(UserSyncError):
            MobileRecord.from_host(self.config, running=True)

    def test_button_requires_confirmation_and_never_runs_status_probe_on_ui_thread(self):
        self.enroll()
        dc = DeviceCenter.__new__(DeviceCenter)
        dc.state, dc.service, dc.did = self.sync.state, self.sync, DID
        dc.app = Mock(config=self.config)
        dc.busy, dc.window, dc._run = False, None, Mock()
        probe = dc.app.host.server.easytier.get_status
        probe.return_value.running = True
        with patch("device_center.messagebox.askyesno", side_effect=[False, True]) as ask:
            dc._mobile()
            dc._run.assert_not_called()
            dc._mobile()
            self.assertEqual(ask.call_args.kwargs["default"], "no")
            self.assertEqual(dc._run.call_args.args[0], "mobile")
            probe.assert_not_called()
            dc._run.call_args.args[1]()
        self.assertEqual(self.path.read_bytes(), self.record.payload)


class MobileGraphTests(unittest.TestCase):
    def test_only_selected_mobile_file_uses_graph_preconditions(self):
        request = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        store = GraphStore(lambda: TOKEN, account=True)
        first = MobileRecord.from_host(host(), running=True)
        updated = MobileRecord.from_host(host(digest=b"b"), running=True)
        current = record(name=first.name, size=len(first.payload))
        unrelated = record(name="pvm1-87654321.pvlink", id="A1!102", size=65537)
        directory = record(name=ACCOUNT, id="A1!103")
        request.side_effect = [
            root(), page(directory), response(b"abc"),
            root(), page(directory, unrelated), response(current, 201),
            root(), page(current, unrelated), response(first.payload), response(current),
            response(dict(current, eTag='"new"')),
            root(), page(directory, current),
        ]
        self.assertEqual(store.read_all(), {ACCOUNT: b"abc"})
        store.put_mobile(first)
        store.put_mobile(updated)
        self.assertEqual(store.read_all(), {ACCOUNT: b"abc"})
        create, replace = [call for call in request.call_args_list if call.args[1] == "PUT"]
        self.assertIn("/" + first.name + ":/content", create.args[2])
        self.assertEqual(create.kwargs["headers"]["If-None-Match"], "*")
        self.assertEqual(replace.kwargs["headers"]["If-Match"], current["eTag"])
        self.assertEqual(replace.kwargs["data"], updated.payload)
        with self.assertRaises(UserSyncError):
            GraphStore(lambda: TOKEN).put_mobile(first)


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class AccountEntryTests(unittest.TestCase):
    def setUp(self):
        gc.collect()
        if os.name != "nt":
            self.enterContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app
        g = gui_app.PureViewGUI.__new__(gui_app.PureViewGUI)
        g.root = gui_app.tk.Tk()
        self.addCleanup(destroy_tk_root, g.root)
        g.root.report_callback_exception = Mock()
        g.config = host()
        g._theme = "light"
        g._px = lambda value: round(value * max(1.0, g.root.winfo_fpixels("1i") / 96))
        g.btn_sync, g.btn_devices = Mock(), Mock()
        dc = self.center = DeviceCenter(g)
        dc.started = True
        dc._discover = Mock()
        dc._run = Mock()
        dc.roots = [r"C:\Users\Demo\OneDrive"]
        dc.location.set(dc.roots[0])
        dc.show()
        self.addCleanup(dc.stop)
        dc.window.geometry(f"{g._px(576)}x{g._px(475)}")
        g.root.update()

    def button(self, label):
        return next(button for button in self.center.controls if button._text == label)

    def tearDown(self):
        self.center.root.report_callback_exception.assert_not_called()

    def test_visible_login_and_detected_folder_are_separate_sources(self):
        dc = self.center
        for name in ("登录微软账号", "本机 OneDrive 目录"):
            self.assertTrue(self.button(name).winfo_ismapped())
        self.button("登录微软账号").invoke()
        self.assertEqual(dc.mode, "account_graph")
        self.assertFalse(dc.advanced)
        dc.submit.invoke()
        self.assertEqual(dc._run.call_args.args[1].args[:2],
                         ("account_graph", "ab64d775-7820-4051-ab0b-bf7dfb721a63"))
        dc._run.reset_mock()
        self.button("高级设置").invoke()
        dc.app_id.set("")
        dc.submit.invoke()
        self.assertIn("客户端", dc.error)
        dc._run.assert_not_called()
        dc.app_id.set("baad4427-b6f6-44d5-a399-748b467da7c1")
        dc.submit.invoke()
        self.assertEqual(dc._run.call_args.args[1].args[:2], ("account_graph", dc.app_id.get()))
        self.button("本机 OneDrive 目录").invoke()
        self.assertEqual(dc.mode, "account_folder")
        dc._discover.assert_called()
        dc.submit.invoke()
        self.assertEqual(dc._run.call_args.args[1].args[:2], ("account_folder", dc.roots[0]))

    def test_mobile_button_requires_enrollment_and_keeps_switch_in_compact_theme(self):
        dc = self.center
        for mode in ("account_folder", "account_graph", "shared", "graph"):
            for active in (True, False):
                dc.state = Snapshot(mode, "fixture", {DID: "书房"} if active else {})
                dc._render()
                dc.root.update()
                self.assertTrue(self.button("切换同步方式").winfo_ismapped())
                visible = [item._text for item in dc.controls if item.winfo_ismapped()]
                self.assertEqual("同步手机配对" in visible, active and dc.state.uses_account)
