"""Windows notification area controls. The existing Tk thread owns the icon and menu."""

from __future__ import annotations

import ctypes as ct
import logging
import os
import time
from collections import deque
from ctypes import wintypes as wt

log = logging.getLogger(__name__)

_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0, 1, 2
_TRAY_MESSAGE = 0x8001  # WM_APP + 1
_WM_LBUTTONDBLCLK, _WM_RBUTTONUP = 0x203, 0x205
_SHOW, _TOGGLE, _EXIT = 1, 2, 3


def _approval_text(unattended):
    return "无人值守已开启" if unattended else "需本机确认"


class _IconData(ct.Structure):
    """NOTIFYICONDATAW for Windows 10/11, including the unused balloon fields."""

    _fields_ = [
        ("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT),
        ("uFlags", wt.UINT), ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD), ("guidItem", ct.c_ubyte * 16), ("hBalloonIcon", wt.HICON),
    ]


class _TrayWindow:
    """Own a nonvisible top-level Win32 window to receive Explorer broadcasts.

    Tk dispatches the native messages. No competing event loop or background
    thread is needed. A separate window survives changes to Tk's window frame.
    """

    def __init__(self):
        user = ct.WinDLL("user32", use_last_error=True)
        common = ct.WinDLL("comctl32", use_last_error=True)
        shell = ct.WinDLL("shell32", use_last_error=True)
        uint_ptr, result = ct.c_size_t, ct.c_ssize_t
        proc = ct.WINFUNCTYPE(result, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, uint_ptr, uint_ptr)

        def bind(library, name, restype, *args):
            fn = getattr(library, name)
            fn.restype = restype
            fn.argtypes = args
            return fn

        self._register = bind(user, "RegisterWindowMessageW", wt.UINT, wt.LPCWSTR)
        self._create = bind(user, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR,
                            wt.DWORD, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND, wt.HMENU,
                            wt.HINSTANCE, ct.c_void_p)
        self._destroy = bind(user, "DestroyWindow", wt.BOOL, wt.HWND)
        self._load = bind(user, "LoadImageW", wt.HANDLE, wt.HINSTANCE, wt.LPCWSTR, wt.UINT,
                          ct.c_int, ct.c_int, wt.UINT)
        self._free_icon = bind(user, "DestroyIcon", wt.BOOL, wt.HICON)
        self._subclass = bind(common, "SetWindowSubclass", wt.BOOL, wt.HWND, proc, uint_ptr, uint_ptr)
        self._unhook = bind(common, "RemoveWindowSubclass", wt.BOOL, wt.HWND, proc, uint_ptr)
        self._default = bind(common, "DefSubclassProc", result, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        self._notify = bind(shell, "Shell_NotifyIconW", wt.BOOL, wt.DWORD, ct.POINTER(_IconData))
        self._create_menu = bind(user, "CreatePopupMenu", wt.HMENU)
        self._append = bind(user, "AppendMenuW", wt.BOOL, wt.HMENU, wt.UINT, uint_ptr, wt.LPCWSTR)
        self._destroy_menu = bind(user, "DestroyMenu", wt.BOOL, wt.HMENU)
        self._cursor = bind(user, "GetCursorPos", wt.BOOL, wt.LPPOINT)
        self._foreground = bind(user, "SetForegroundWindow", wt.BOOL, wt.HWND)
        self._popup = bind(user, "TrackPopupMenu", wt.UINT, wt.HMENU, wt.UINT, ct.c_int, ct.c_int,
                           ct.c_int, wt.HWND, ct.c_void_p)
        self._post = bind(user, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        self._proc = proc(self._dispatch)  # Retain the callback until the subclass is removed.
        self.events = deque()
        self.data = _IconData(cbSize=ct.sizeof(_IconData), uID=1, uFlags=7, uCallbackMessage=_TRAY_MESSAGE)

    def open(self, icon_path):
        self._taskbar_created = self._register("TaskbarCreated")
        # WS_EX_TOOLWINDOW, WS_POPUP. Message-only windows cannot receive TaskbarCreated.
        self.data.hWnd = self._create(0x80, "STATIC", "", 0x80000000, 0, 0, 0, 0, None, None, None, None)
        # IMAGE_ICON, LR_LOADFROMFILE | LR_DEFAULTSIZE. The caller owns this HICON.
        self.data.hIcon = self._load(None, os.fspath(icon_path), 1, 0, 0, 0x50)
        if not (self._taskbar_created and self.data.hWnd and self.data.hIcon
                and self._subclass(self.data.hWnd, self._proc, 1, 0)):
            raise ct.WinError(ct.get_last_error())

    def _dispatch(self, hwnd, msg, wparam, lparam, _subclass, _ref):
        # Never enter Tcl from within a native window procedure.
        if msg == self._taskbar_created:
            self.events.append("restart")
            return 0
        if msg == _TRAY_MESSAGE and wparam == self.data.uID:
            if lparam == _WM_LBUTTONDBLCLK:
                self.events.append("show")
            elif lparam == _WM_RBUTTONUP:
                self.events.append("menu")
            return 0
        return self._default(hwnd, msg, wparam, lparam)

    def notify(self, action, running, unattended):
        state = "被控服务运行中" if running else "被控服务已暂停"
        self.data.szTip = f"PureView Remote · {state} · {_approval_text(unattended)}"
        return bool(self._notify(action, ct.byref(self.data)))

    def menu(self, running, unattended):
        menu = self._create_menu()
        if not menu:
            raise ct.WinError(ct.get_last_error())
        try:
            for cmd, text in (
                (0, _approval_text(unattended)),
                (_SHOW, "显示主窗口"),
                (_TOGGLE, "暂停被控服务" if running else "启动被控服务"),
                (_EXIT, "退出"),
            ):
                if not self._append(menu, 0 if cmd else 1, cmd, text):
                    raise ct.WinError(ct.get_last_error())
            point = wt.POINT()
            if not self._cursor(ct.byref(point)):
                raise ct.WinError(ct.get_last_error())
            hwnd = self.data.hWnd
            self._foreground(hwnd)
            # TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON
            choice = self._popup(menu, 0x182, point.x, point.y, 0, hwnd, None)
            self._post(hwnd, 0, 0, 0)  # WM_NULL lets the next menu dismiss on an outside click.
            return choice
        finally:
            self._destroy_menu(menu)

    def close(self):
        if self.data.hWnd:
            self._notify(_NIM_DELETE, ct.byref(self.data))
            self._unhook(self.data.hWnd, self._proc, 1)
            self._destroy(self.data.hWnd)
            self.data.hWnd = None
        if self.data.hIcon:
            self._free_icon(self.data.hIcon)
            self.data.hIcon = None


class TrayIcon:
    """Call start/stop from Tk. The caller may hide its window only while available."""

    def __init__(self, root, icon_path, *, on_show, on_toggle, on_exit, is_running, on_unavailable,
                 is_unattended=lambda: False):
        self._root = root
        self._icon_path = icon_path
        self._actions = {_SHOW: on_show, _TOGGLE: on_toggle, _EXIT: on_exit}
        self._is_running = is_running
        self._is_unattended = is_unattended
        self._on_unavailable = on_unavailable
        self._window = None
        self._timer = None
        self.available = False

    def start(self) -> bool:
        if self.available or os.name != "nt":
            return self.available
        try:
            self._window = _TrayWindow()
            self._window.open(self._icon_path)
            self._refresh(_NIM_ADD)
            self.available = True
            self._timer = self._root.after(100, self._poll)
        except Exception:
            log.exception("Cannot start Windows notification icon")
            self.stop()
            self._on_unavailable()
        return self.available

    def _refresh(self, action):
        status = self._is_running(), self._is_unattended()
        if not self._window.notify(action, *status):
            # Explorer may already have restored the icon, or silently dropped it.
            fallback = _NIM_MODIFY if action == _NIM_ADD else _NIM_ADD
            if not self._window.notify(fallback, *status):
                raise OSError("Explorer did not accept the notification icon")
        self._last_status = status
        self._next_check = time.monotonic() + 15

    def _poll(self):
        self._timer = None
        if not self.available:
            return
        try:
            window = self._window
            while window.events:
                event = window.events.popleft()
                if event == "restart":
                    self._refresh(_NIM_ADD)
                    continue
                running = self._is_running()
                cmd = _SHOW if event == "show" else window.menu(running, self._is_unattended())
                if cmd == _TOGGLE and self._is_running() != running:
                    continue  # Don't accidentally enable a service that stopped while the menu was open.
                if cmd in self._actions:
                    self._actions[cmd]()
                    if not self.available:
                        return
            if self._last_status != (self._is_running(), self._is_unattended()) or time.monotonic() >= self._next_check:
                self._refresh(_NIM_MODIFY)
            self._timer = self._root.after(100, self._poll)
        except Exception:
            log.exception("Windows notification icon unavailable")
            self.stop()
            self._on_unavailable()

    def stop(self):
        self.available = False
        if self._timer is not None:
            self._root.after_cancel(self._timer)
            self._timer = None
        if self._window is not None:
            self._window.close()
            self._window = None
