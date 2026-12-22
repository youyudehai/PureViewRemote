"""Optional Explorer drops for the Windows Tk file-transfer window."""

from __future__ import annotations

from collections import deque
import ctypes as ct
from ctypes import wintypes as wt
import logging
import os

from settings_bridge import MAX_DROP_FILES

_WM_DROPFILES = 0x0233
_WM_NCDESTROY = 0x0082
_GA_ROOT = 2
# Windows stores a raw pointer to the subclass procedure. Retain it even
# if Tk disappears first or removal fails during window destruction.
_active = {}


def _paths(query, handle):
    """Copy one whole selection before DragFinish. Never send a truncated subset."""
    count = query(handle, 0xFFFFFFFF, None, 0)
    if not 0 < count <= MAX_DROP_FILES:
        return []
    paths = []
    for index in range(count):
        length = query(handle, index, None, 0)
        if not 0 < length < 32768:
            return []
        buf = ct.create_unicode_buffer(length + 1)
        if query(handle, index, buf, length + 1) != length or not buf.value:
            return []
        paths.append(buf.value)
    return paths


class _DropWindow:
    def __init__(self):
        user = ct.WinDLL("user32")
        shell = ct.WinDLL("shell32")
        common = ct.WinDLL("comctl32")
        window_args = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        proc = ct.WINFUNCTYPE(ct.c_ssize_t, *window_args, ct.c_size_t, ct.c_size_t)

        def bind(library, name, result, *args):
            fn = getattr(library, name)
            fn.restype, fn.argtypes = result, args
            return fn

        self._root = bind(user, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
        self._accept = bind(shell, "DragAcceptFiles", None, wt.HWND, wt.BOOL)
        self._query = bind(shell, "DragQueryFileW", wt.UINT, wt.HANDLE, wt.UINT, wt.LPWSTR, wt.UINT)
        self._finish = bind(shell, "DragFinish", None, wt.HANDLE)
        self._subclass = bind(common, "SetWindowSubclass", wt.BOOL, wt.HWND, proc, ct.c_size_t, ct.c_size_t)
        self._remove = bind(common, "RemoveWindowSubclass", wt.BOOL, wt.HWND, proc, ct.c_size_t)
        self._default = bind(common, "DefSubclassProc", ct.c_ssize_t, *window_args)
        self._proc = proc(self._message)
        self.events = deque()
        self.hwnd = None

    def open(self, client):
        # Tk uses a child HWND for the client area and a wrapper for the frame.
        hwnd = self._root(client, _GA_ROOT)
        if not hwnd or hwnd in _active or not self._subclass(hwnd, self._proc, 1, 0):
            return False
        self.hwnd = hwnd
        _active[hwnd] = self
        self._accept(hwnd, True)
        return True

    def close(self, *, destroying=False):
        hwnd = self.hwnd
        if not hwnd:
            return
        self.events.clear()
        if not destroying:
            self._accept(hwnd, False)
        if self._remove(hwnd, self._proc, 1) or destroying:
            self.hwnd = None
            _active.pop(hwnd, None)

    def _message(self, hwnd, message, wparam, lparam, _id, _data):
        # Never enter Tcl, open files or show dialogs inside a native window proc.
        if message == _WM_DROPFILES:
            try:
                if len(self.events) < 8:
                    self.events.append(_paths(self._query, wparam))
            except (OSError, ValueError, MemoryError, ct.ArgumentError):
                self.events.append([])
            finally:
                self._finish(wparam)
            return 0
        if message == _WM_NCDESTROY:
            self.close(destroying=True)
        return self._default(hwnd, message, wparam, lparam)


def install(win, callback) -> bool:
    """Deliver complete drops as list[str] on the Tk thread, [] for an invalid batch."""
    if os.name != "nt":
        return False
    timer = None
    stopped = False

    def poll():
        nonlocal timer
        timer = None
        if not stopped and target.hwnd:
            timer = win.after_idle(deliver) if target.events else win.after(100, poll)

    def deliver():
        nonlocal timer
        timer = None
        try:
            if not stopped and target.events:
                callback(target.events.popleft())
        finally:
            poll()

    def destroy(event):
        nonlocal stopped
        if event.widget is win:
            stopped = True
            target.close()
            if timer is not None:
                win.after_cancel(timer)

    target = None
    try:
        win.update_idletasks()
        target = _DropWindow()
        if not target.open(win.winfo_id()):
            return False
        win.bind("<Destroy>", destroy, add="+")
        poll()
        return True
    except Exception:
        if target is not None:
            target.close()
        logging.getLogger(__name__).warning("Explorer file drop unavailable")
        return False
