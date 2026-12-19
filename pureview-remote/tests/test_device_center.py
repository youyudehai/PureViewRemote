"""Real Tk interactions with temporary local profiles and a simulated OneDrive client."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from cloud_sync import LocalProfile, Snapshot, SyncService
from config import AppConfig
from tests import destroy_tk_root

FIRST, OTHER = "12345678", "87654321"


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class DeviceCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.name != "nt":
            cls.enterClassContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app
        cls.module = gui_app

    def setUp(self):
        module = self.module
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("onedrive_folder.discover_roots", return_value=[self.folder]))
        self.roots = self.enterContext(patch("cloud_sync.discover_roots", return_value=[self.folder]))
        if os.name != "nt":
            self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda data, protect: data[::-1]))
        self.enterContext(patch.object(module, "read_theme", return_value="dark"))
        gui = self.gui = module.PureViewGUI.__new__(module.PureViewGUI)
        gui.config = AppConfig(device_id=FIRST)
        gui.config.ensure_secrets()
        gui.root = module.tk.Tk()
        self.addCleanup(destroy_tk_root, gui.root)
        gui.root.geometry("960x688")
        gui.root.report_callback_exception = Mock()
        gui.show_pin = gui._exiting = gui._changing_access = False
        gui.client_tunnel = gui._approval_window = None
        gui.host, gui.tray = Mock(), Mock()
        gui._build_ui()
        gui.root.update()
        self.center = gui._devices()
        self.center.service.local = LocalProfile(self.folder / "state" / "onedrive.bin")
        self.addCleanup(self.center.stop)

    def tearDown(self):
        self.gui.root.report_callback_exception.assert_not_called()

    def drain(self):
        until = time.monotonic() + 8
        while self.center.busy and time.monotonic() < until:
            self.gui.root.update()
            time.sleep(.01)
        self.gui.root.update()
        self.assertFalse(self.center.busy)

    def test_setup_refresh_read_other_writer_and_disconnect(self):
        g, dc = self.gui, self.center
        dc.start()
        self.drain()
        self.roots.assert_not_called()
        self.assertFalse(dc.service.local.path.exists())
        g.btn_devices.invoke()
        self.drain()
        self.assertEqual(dc.location.get(), str(self.folder))
        dc.label.set("书房")
        dc.submit.invoke()
        self.drain()
        self.assertEqual(dc.state.items, {FIRST: "书房"}, dc.error)
        self.assertTrue(dc.timer)
        dc._show_key()
        g.root.update()
        children = [c for c in dc.window.winfo_children() if isinstance(c, self.module.tk.Toplevel)]
        children[0].destroy()
        second = SyncService(OTHER, LocalProfile(self.folder / "other" / "onedrive.bin"))
        second.setup("folder", str(self.folder), dc.service.key(), "公司", False)
        dc.refresh()
        self.drain()
        self.assertEqual(dc.state.items[OTHER], "公司")
        for theme in ("light", "dark"):
            g._theme = theme
            g._paint_theme()
            dc.search.set("公司")
            dc._filter()
            g.root.update()
            self.assertEqual(len(dc.rows.winfo_children()), 1)
        with patch("device_center.messagebox.askyesno", return_value=True):
            dc._remove(OTHER)
            self.drain()
            second.refresh()
            self.assertNotIn(OTHER, second.state.items)
            dc._unlink()
            self.drain()
        self.assertFalse(dc.service.local.path.exists())
        self.assertTrue(second.local.path.exists())
        self.assertEqual(dc.state, Snapshot())
        self.assertFalse(dc.secret.get())
        g.host.stop.assert_not_called()

    def test_join_no_credentials_carry_over_and_no_implicit_connection(self):
        g, dc = self.gui, self.center
        g.btn_devices.invoke()
        self.drain()
        dc._mode("graph")
        dc._switch(False)
        dc.submit.invoke()
        self.assertIn("ID", dc.error)
        dc._mode("folder")
        self.drain()
        dc.secret.set("wrong")
        dc.submit.invoke()
        self.drain()
        self.assertTrue(dc.error)
        self.assertFalse(dc.state.mode)
        other = SyncService(OTHER, LocalProfile(self.folder / "other" / "onedrive.bin"))
        from cloud_directory import new_key
        other.setup("folder", str(self.folder), new_key(), "备用机", True)
        dc.secret.set(other.key())
        dc.submit.invoke()
        self.drain()
        self.assertEqual(dc.state.items[OTHER], "备用机")
        self.assertFalse(dc.secret.get())
        g.var_target_pin.set("previous-device-secret")
        with patch.object(g, "_on_connect_click") as click:
            dc._connect(FIRST)
            self.assertIsNotNone(dc.window)
            dc._connect(OTHER)
            self.assertIsNone(dc.window)
            self.assertEqual(g.var_target_id.get().replace(" ", ""), OTHER)
            self.assertFalse(g.var_target_pin.get())
            click.assert_not_called()
            g.config.recent_devices = [dict(device_id=OTHER, method="code")]
            with patch.object(g.config, "recall_device", return_value="fixture") as recall:
                dc._connect(OTHER)
                recall.assert_called_once_with(OTHER, "code")
                click.assert_called_once_with()
                self.assertEqual(g.var_target_pin.get(), "fixture")

    def test_directory_work_does_not_block_tk_or_spawn_parallel_operations(self):
        dc = self.center
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow():
            started.set()
            release.wait(5)
            raise RuntimeError("sensitive raw provider detail")

        dc.start()
        self.drain()
        self.roots.side_effect = slow
        self.gui.btn_devices.invoke()
        self.assertTrue(started.wait(1))
        probe = Mock()
        self.gui.root.after(0, probe)
        dc._discover()
        self.gui.root.update()
        probe.assert_called_once()
        self.roots.assert_called_once()
        self.assertTrue(dc.busy)
        dc.close()
        release.set()
        self.drain()
        self.assertTrue(dc.error)
        self.assertNotIn("sensitive", dc.error)
        self.assertIsNone(dc.window)

    def test_help_and_header_fit_under_constrained_width(self):
        g = self.gui
        g._fit_hardware(("Long hardware label" * 15, "1920×1080"))
        self.assertEqual(g.lbl_hw["text"], "1920×1080")
        with patch("device_center.webbrowser.open") as external:
            self.center.about()
            g.root.update()
            external.assert_not_called()
