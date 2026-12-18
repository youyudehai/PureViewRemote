"""Offline tray lifecycle and dispatch, with a native Win32 smoke check on Windows."""

import ctypes as ct
import os
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import tray_icon as tray


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.root = Mock()
        self.window = Mock(events=deque())
        self.window.notify.return_value = True
        self.running = True
        self.unattended = False
        self.actions = Mock()
        self.icon = tray.TrayIcon(
            self.root, "icon.ico", on_show=self.actions.show,
            on_toggle=self.actions.toggle, on_exit=self.actions.exit,
            is_running=lambda: self.running, on_unavailable=self.actions.lost,
            is_unattended=lambda: self.unattended,
        )
        self.enterContext(patch.object(tray, "os", SimpleNamespace(name="nt")))
        self.enterContext(patch.object(tray, "_TrayWindow", return_value=self.window))
        self.addCleanup(self.icon.stop)

    def poll(self, event=None):
        if event:
            self.window.events.append(event)
        self.root.after.call_args.args[1]()

    def test_show_toggle_and_exit_are_dispatched_on_tk_tick(self):
        self.assertTrue(self.icon.start())
        self.window.notify.assert_called_once_with(tray._NIM_ADD, True, False)
        self.window.events.append("show")
        self.actions.show.assert_not_called()
        self.poll()
        self.actions.show.assert_called_once_with()
        self.window.menu.return_value = tray._TOGGLE
        self.poll("menu")
        self.window.menu.assert_called_once_with(True, False)
        self.actions.toggle.assert_called_once_with()
        self.running = False
        self.poll()
        self.window.notify.assert_called_with(tray._NIM_MODIFY, False, False)
        self.unattended = True
        self.poll()
        self.window.notify.assert_called_with(tray._NIM_MODIFY, False, True)
        self.actions.exit.side_effect = self.icon.stop
        self.window.menu.return_value = tray._EXIT
        timer_count = self.root.after.call_count
        self.poll("menu")
        self.assertEqual(self.root.after.call_count, timer_count)
        self.assertFalse(self.icon.available)
        self.actions.exit.assert_called_once_with()
        self.actions.lost.assert_not_called()
        self.icon.stop()
        self.window.close.assert_called_once_with()

    def test_toggle_ignored_if_service_stopped_while_menu_was_open(self):
        def stop_during_menu(*_args):
            self.running = False
            return tray._TOGGLE

        self.window.menu.side_effect = stop_during_menu
        self.icon.start()
        self.poll("menu")
        self.actions.toggle.assert_not_called()
        self.window.notify.assert_called_with(tray._NIM_MODIFY, False, False)

    def test_explorer_restart_and_silent_loss(self):
        self.icon.start()
        self.poll("restart")
        self.assertEqual(self.window.notify.call_args_list, [call(tray._NIM_ADD, True, False)] * 2)
        self.window.notify.side_effect = [False, True]
        self.icon._next_check = 0
        self.poll()
        self.assertEqual(self.window.notify.call_args_list[-2:], [
            call(tray._NIM_MODIFY, True, False), call(tray._NIM_ADD, True, False),
        ])
        self.assertTrue(self.icon.available)
        self.actions.lost.assert_not_called()

    def test_recovery_failure_requests_visible_window(self):
        self.icon.start()
        self.window.notify.return_value = False
        with self.assertLogs(tray.log, level="ERROR"):
            self.poll("restart")
        self.assertFalse(self.icon.available)
        self.actions.lost.assert_called_once_with()
        self.window.close.assert_called_once_with()

    def test_start_error_releases_partial_resources(self):
        self.window.open.side_effect = OSError("missing icon")
        with self.assertLogs(tray.log, level="ERROR"):
            self.assertFalse(self.icon.start())
        self.actions.lost.assert_called_once_with()
        self.window.close.assert_called_once_with()
        self.root.after.assert_not_called()

    def test_stop_cancels_pending_callback(self):
        self.icon.start()
        self.icon.stop()
        self.root.after_cancel.assert_called_once_with(self.root.after.return_value)
        self.poll("show")  # Already pending when stopped.
        self.actions.show.assert_not_called()


class NativeDispatchTests(unittest.TestCase):
    def test_tooltip_and_menu_expose_current_access_mode(self):
        window = object.__new__(tray._TrayWindow)
        window.data = tray._IconData(hWnd=10)
        window._notify = Mock(return_value=True)
        window._create_menu = Mock(return_value=11)
        window._append = Mock(return_value=True)
        window._cursor = Mock(return_value=True)
        window._foreground = Mock()
        window._popup = Mock(return_value=tray._SHOW)
        window._post = Mock()
        window._destroy_menu = Mock()
        for running, unattended, label, toggle in (
            (True, True, "无人值守已开启", "暂停被控服务"),
            (False, False, "需本机确认", "启动被控服务"),
        ):
            self.assertTrue(window.notify(tray._NIM_MODIFY, running, unattended))
            self.assertIn(label, window.data.szTip)
            self.assertEqual(window.menu(running, unattended), tray._SHOW)
            self.assertEqual([c.args[-1] for c in window._append.call_args_list],
                             [label, "显示主窗口", toggle, "退出"])
            window._append.reset_mock()
        self.assertEqual(window._destroy_menu.call_count, 2)

    def test_native_message_filter_and_deferred_dispatch(self):
        window = object.__new__(tray._TrayWindow)
        window._taskbar_created = 0xC001
        window.events = deque()
        window.data = tray._IconData(uID=1)
        window._default = Mock(return_value=42)
        for msg, uid, event in (
            (tray._TRAY_MESSAGE, 1, tray._WM_LBUTTONDBLCLK),
            (tray._TRAY_MESSAGE, 1, tray._WM_RBUTTONUP),
            (window._taskbar_created, 0, 0),
        ):
            self.assertEqual(window._dispatch(100, msg, uid, event, 1, 0), 0)
        self.assertEqual(list(window.events), ["show", "menu", "restart"])
        self.assertEqual(window._dispatch(100, tray._TRAY_MESSAGE, 2, tray._WM_RBUTTONUP, 1, 0), 42)

    @unittest.skipUnless(os.name == "nt", "Windows API")
    def test_win32_window_receives_native_messages(self):
        # A Windows runner can exercise the real callback ABI even without Explorer.
        self.assertEqual(ct.sizeof(tray._IconData), 976 if ct.sizeof(ct.c_void_p) == 8 else 956)
        window = tray._TrayWindow()
        self.addCleanup(window.close)
        window.open(Path(__file__).resolve().parents[1] / "web" / "icon.ico")
        send = ct.WinDLL("user32").SendMessageW
        send.argtypes = [ct.c_void_p, ct.c_uint, ct.c_size_t, ct.c_ssize_t]
        send.restype = ct.c_ssize_t
        send(window.data.hWnd, tray._TRAY_MESSAGE, 1, tray._WM_LBUTTONDBLCLK)
        send(window.data.hWnd, window._taskbar_created, 0, 0)
        self.assertEqual(list(window.events), ["show", "restart"])
