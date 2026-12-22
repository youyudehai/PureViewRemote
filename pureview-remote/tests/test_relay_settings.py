"""Exercise the actual F8 Tk controls without any tunnel, host or saved preferences."""
import os
import unittest
from unittest.mock import Mock, patch

import appearance
import native_viewer as viewer


OPTIONS = ("默认 183.230.36.171:11010", "上海电信 225284.xyz:11010")
tk = viewer.tk


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class RelaySettingsTests(unittest.TestCase):
    def setUp(self):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            self.v = viewer.NativeRemoteViewer("localhost", 0, "", client_name="test")
        self.v.authenticated = True
        self.v._relay_options = OPTIONS
        self.v._relay_available = True
        self.v._relay_pending = False
        self.v._relay_selected = 0
        self.v._relay_status = ""
        self.v._choose_relay = Mock()
        self.v.send_ctrl_reliable = Mock()

    def dialog(self, exercise, theme="dark"):
        mainloop = tk.Tk.mainloop

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def inspect(win):
            def tick():
                # Let one real status poll run, with a bounded Tk event loop.
                win.after(300, win.quit)
                mainloop(win)
                win.update_idletasks()

            win.report_callback_exception = Mock()
            try:
                win.update()
                controls = list(widgets(win))
                by_name = {w.winfo_name(): w for w in controls}
                self.canvas = next(w for w in controls if isinstance(w, tk.Canvas))
                self.form = by_name["video_form"]
                self.session = by_name["session"]
                self.help_button = by_name["relay_help"]
                self.box = by_name["relay_settings"]
                self.button = by_name["relay_switch"]
                self.menu = by_name["relay_menu"]
                self.popup = self.menu.nametowidget(self.menu["menu"])
                self.status = by_name["relay_status"]
                self.hint = by_name["relay_hint"]
                self.bitrate = next(w for w in controls if isinstance(w, tk.Scale))
                self.audio = next(w for w in controls if isinstance(w, tk.Checkbutton))
                self.apply = next(w for w in controls if isinstance(w, tk.Button) and w["text"] == "应用设置")
                exercise(tick)
                win.report_callback_exception.assert_not_called()
            finally:
                if win.tk.call("info", "commands", "."):
                    win.destroy()
            self.assertFalse(win.tk.call("after", "info"))

        with patch.object(appearance, "read_theme", return_value=theme), patch.object(tk.Tk, "mainloop", inspect):
            self.v._run_settings_tk()
        self.assertFalse(self.v._settings_open)

    def test_poll_preserves_draft_then_failed_switch_restores_confirmed_route_only(self):
        def request(index):
            self.v._relay_pending = True
            self.v._relay_status = "等待被控端确认"

        def exercise(tick):
            self.assertIn("P2P", self.menu["text"])
            self.assertEqual(str(self.button["state"]), "disabled")
            self.bitrate.set(23)
            self.audio.invoke()
            self.popup.invoke(2)
            tick()
            self.assertEqual(self.menu["text"], OPTIONS[1])
            self.v._choose_relay.assert_not_called()
            self.button.invoke()
            self.button.invoke()
            self.v._choose_relay.assert_called_once_with(2)
            self.assertEqual(str(self.menu["state"]), "disabled")
            self.assertEqual(str(self.button["state"]), "disabled")
            self.assertIn("等待被控端确认", self.status["text"])
            self.v._relay_status = "切换失败，已保持原线路"
            self.v._relay_pending = False
            tick()
            self.assertIn("自动", self.menu["text"])
            self.assertEqual(str(self.menu["state"]), "normal")
            self.assertIn("切换失败", self.status["text"])
            self.assertEqual(self.bitrate.get(), 23)
            self.assertFalse(self.audio.getboolean(self.audio.getvar(self.audio["variable"])))

        self.v._choose_relay.side_effect = request
        self.dialog(exercise)
        self.assertTrue(self.v.audio_enabled)
        self.v.send_ctrl_reliable.assert_not_called()

    def test_reopen_manual_then_switch_back_to_automatic(self):
        def request(index):
            self.v._relay_selected = index

        def exercise(tick):
            self.assertEqual(self.menu["text"], OPTIONS[1])
            self.assertEqual(self.menu["bg"], "#f5f8fd")
            self.popup.invoke(0)
            self.button.invoke()
            self.v._choose_relay.assert_called_once_with(0)
            self.assertIn("自动", self.menu["text"])
            self.assertEqual(str(self.button["state"]), "disabled")

        self.v._relay_selected = 2
        self.v._choose_relay.side_effect = request
        self.dialog(exercise, theme="light")
        self.v.send_ctrl_reliable.assert_not_called()

    def test_lan_hidden_and_legacy_host_disabled(self):
        def exercise(tick):
            self.assertFalse(self.box.winfo_ismapped())
            self.v._relay_options = OPTIONS
            tick()
            self.assertTrue(self.box.winfo_ismapped())
            self.assertEqual(str(self.menu["state"]), "disabled")
            self.assertEqual(str(self.button["state"]), "disabled")
            for part in ("v1.5.2", "直连", "被控端", "上海电信", "本次连接", "公共节点"):
                self.assertIn(part, self.hint["text"])
            self.button.invoke()

        self.v._relay_options = ()
        self.v._relay_available = False
        self.dialog(exercise)
        self.v._choose_relay.assert_not_called()

    def test_replaced_options_never_commit_stale_index(self):
        def exercise(tick):
            self.popup.invoke(2)
            self.v._relay_options = ("one.example:11010", "two.example:11010")
            self.button.invoke()
            self.assertIn("自动", self.menu["text"])
            self.assertEqual(self.popup.entrycget(2, "label"), "two.example:11010")

        self.dialog(exercise)
        self.v._choose_relay.assert_not_called()

    def test_apply_video_does_not_submit_route_draft(self):
        def exercise(tick):
            self.popup.invoke(1)
            self.bitrate.set(22)
            self.apply.invoke()

        self.dialog(exercise)
        self.v._choose_relay.assert_not_called()
        self.v.send_ctrl_reliable.assert_called_once_with({"type": "set_video", "bitrate_mbps": 22})

    def test_narrow_window_stacks_panels_and_keeps_apply_visible_while_scrolling(self):
        def exercise(_tick):
            self.assertGreaterEqual(self.session.winfo_y(), self.form.winfo_y() + self.form.winfo_height())
            y = self.apply.winfo_rooty()
            self.assertGreaterEqual(y, self.canvas.winfo_rooty() + self.canvas.winfo_height())
            self.assertLess(self.canvas.yview()[1], 1)
            self.canvas.yview_moveto(1)
            self.canvas.update_idletasks()
            self.assertEqual(self.canvas.yview()[1], 1)
            self.assertEqual(self.apply.winfo_rooty(), y)
            self.assertTrue(self.apply.winfo_ismapped())

        with (patch.object(tk.Tk, "winfo_screenwidth", return_value=640),
              patch.object(tk.Tk, "winfo_screenheight", return_value=480)):
            self.dialog(exercise)
        self.v.send_ctrl_reliable.assert_not_called()

    def test_wide_window_relay_details_keep_video_draft_and_slider_position(self):
        def exercise(tick):
            self.assertGreaterEqual(self.session.winfo_x(), self.form.winfo_x() + self.form.winfo_width())
            self.bitrate.set(24)
            y = self.bitrate.winfo_rooty()
            self.assertFalse(self.hint.winfo_ismapped())
            self.help_button.invoke()
            tick()
            self.assertTrue(self.hint.winfo_ismapped())
            self.assertEqual(self.bitrate.winfo_rooty(), y)
            self.assertEqual(self.bitrate.get(), 24)
            self.help_button.invoke()
            self.assertFalse(self.hint.winfo_manager())

        with patch.object(tk.Tk, "winfo_screenwidth", return_value=3840):
            self.dialog(exercise)
        self.v._choose_relay.assert_not_called()
        self.v.send_ctrl_reliable.assert_not_called()
