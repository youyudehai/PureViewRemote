"""Live Tk palette changes must not recreate forms or restart the host."""

import asyncio
from concurrent.futures import Future
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import appearance
from tests import destroy_tk_root


class AppearanceTests(unittest.TestCase):
    def setUp(self):
        pair = Path(self.enterContext(tempfile.TemporaryDirectory())) / "appearance.txt"
        self.enterContext(patch.object(appearance, "PREFERENCE", pair))

    def test_invalid_files_and_interrupted_write(self):
        self.assertEqual(appearance.read_theme(), "dark")
        appearance.PREFERENCE.write_bytes(b"light!" * 20)
        self.assertEqual(appearance.read_theme(), "dark")
        appearance.write_theme("light")
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            appearance.write_theme("dark")
        self.assertEqual(appearance.read_theme(), "light")
        self.assertEqual(list(appearance.PREFERENCE.parent.iterdir()), [appearance.PREFERENCE])
        with self.assertRaises(ValueError):
            appearance.write_theme("system")

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_switch_both_ways_keeps_form_session_and_open_node_dialog(self):
        if os.name != "nt":
            self.enterContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app as m
        from config import AppConfig
        import tkinter as tk

        g = m.PureViewGUI.__new__(m.PureViewGUI)
        g.root = tk.Tk()
        self.addCleanup(destroy_tk_root, g.root)
        g.root.configure(bg=m.BG)
        g.root.geometry("880x590")
        g.config = AppConfig(device_id="11112222", pin="888888")
        g._exiting = g.show_pin = False
        g.host = Mock(_settings_lock=asyncio.Lock())
        g.client_tunnel = session = Mock()
        g.root.report_callback_exception = Mock()
        g._build_ui()
        g.root.update()
        g._methods["password"].invoke()
        g.var_target_id.set("1234 5678")
        g.var_target_pin.set("Offline-test-typed")
        g.var_remember.set(True)
        g._open_node_settings()
        dlg = next(w for w in g.root.winfo_children() if isinstance(w, tk.Toplevel))
        fields = {w.winfo_name(): w for box in dlg.winfo_children() for w in box.winfo_children()}
        fields["peers"].insert("end", "\nudp://192.0.2.1:11010")
        fields["shanghai"].invoke()
        g.root.update()

        def run(coro, _):
            result = Future()
            result.set_result(asyncio.run(coro))
            return result

        with patch.object(m.asyncio, "run_coroutine_threadsafe", side_effect=run):
            for mode, bg in (("light", "#f3f6fc"), ("dark", m.BG)):
                g.btn_theme.invoke()
                g.root.update()
                self.assertEqual(appearance.read_theme(), mode)
                self.assertEqual(g.root["bg"], bg)
                self.assertEqual(dlg["bg"], bg)
                self.assertTrue(g.var_remember.get())
                self.assertEqual(g.var_target_pin.get(), "Offline-test-typed")
                self.assertEqual(g.var_method.get(), "password")
                self.assertEqual(g.var_target_id.get(), "1234 5678")
                self.assertIs(g.client_tunnel, session)
        session.cancel.assert_not_called()
        g.host.stop.assert_not_called()
        save = next(
            w
            for box in dlg.winfo_children()
            for row in box.winfo_children()
            for w in row.winfo_children()
            if getattr(w, "_text", None) == "保存并生效"
        )
        save.invoke()
        self.assertTrue(g.host.save_settings.call_args.kwargs["shanghai"])
        self.assertIn("udp://192.0.2.1:11010", g.host.save_settings.call_args.kwargs["peers"])
        g.root.report_callback_exception.assert_not_called()
