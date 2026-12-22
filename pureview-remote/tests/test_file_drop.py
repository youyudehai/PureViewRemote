"""Exercise the Explorer-to-Tk bridge without opening any user files."""
from collections import deque
import ctypes as ct
from ctypes import wintypes as wt
import os
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import file_drop


def query_for(paths):
    def query(handle, index, buffer, length):
        if index == 0xFFFFFFFF:
            return len(paths)
        if buffer is not None:
            buffer.value = paths[index]
        return len(paths[index])
    return query


class FileDropTests(unittest.TestCase):
    def test_invalid_selection_never_sends_a_subset(self):
        for bad in ([], ["valid", ""], ["x" * 32768], ["abc"] * (file_drop.MAX_DROP_FILES + 1)):
            self.assertEqual(file_drop._paths(query_for(bad), 1), [])
        self.assertEqual(file_drop._paths(Mock(side_effect=[1, 12, 0]), 1), [])

    def test_delivery_is_deferred_and_discarded_on_destroy(self):
        paths = [r"C:\测试 文档.pdf", "D:\\" + "folder\\" * 45 + "image.jpg"]
        target = file_drop._DropWindow.__new__(file_drop._DropWindow)
        target.events = deque()
        target.hwnd = None
        hwnd = 0x112233445566
        target._root = Mock(return_value=hwnd)
        target._subclass = Mock(return_value=True)
        target._proc = target._message
        target._accept, target._finish = Mock(), Mock()
        target._remove = Mock(return_value=True)
        target._default = Mock(return_value=47)
        target._query = query_for(paths)
        win, callback = Mock(), Mock()
        with (patch.object(file_drop, "os", SimpleNamespace(name="nt")),
              patch.object(file_drop, "_DropWindow", return_value=target),
              patch.dict(file_drop._active)):
            self.assertTrue(file_drop.install(win, callback))
            target._accept.assert_called_once_with(hwnd, True)
            self.assertEqual(target._message(hwnd, 123, 1, 0, 1, 0), 47)
            self.assertEqual(target._message(hwnd, file_drop._WM_DROPFILES, 32, 0, 1, 0), 0)
            target._finish.assert_called_once_with(32)
            callback.assert_not_called()
            win.after.call_args.args[1]()
            win.after_idle.call_args.args[0]()
            callback.assert_called_once_with(paths)
            destroy = win.bind.call_args.args[1]
            destroy(SimpleNamespace(widget=Mock()))
            target._remove.assert_not_called()
            target._query = Mock(side_effect=OSError())
            target._message(hwnd, file_drop._WM_DROPFILES, 45, 0, 1, 0)
            target._finish.assert_called_with(45)
            destroy(SimpleNamespace(widget=win))
            target._accept.assert_called_with(hwnd, False)
            target._remove.assert_called_once_with(hwnd, target._proc, 1)
            self.assertNotIn(hwnd, file_drop._active)
            self.assertFalse(target.events)
            win.after_cancel.assert_called_once()
            callback.assert_called_once()

    def test_keep_native_proc_alive_until_windows_finishes_destroy(self):
        target = file_drop._DropWindow.__new__(file_drop._DropWindow)
        target.events = deque()
        target.hwnd, target._proc = 123, target._message
        target._accept = Mock()
        target._remove = Mock(return_value=False)
        target._default = Mock(return_value=16)
        with patch.dict(file_drop._active, {123: target}):
            target.close()
            self.assertIs(file_drop._active[123], target)
            self.assertEqual(target._message(123, file_drop._WM_NCDESTROY, 0, 0, 1, 0), 16)
            self.assertNotIn(123, file_drop._active)
            self.assertIsNone(target.hwnd)

    @unittest.skipUnless(os.name == "nt", "Win32 shell and window manager required")
    def test_windows_tk_receives_unicode_drop_and_removes_subclass(self):
        import tkinter as tk
        win = tk.Tk()
        try:
            received = []

            def accept(paths):
                received.append(paths)
                win.quit()

            before = set(file_drop._active)
            self.assertTrue(file_drop.install(win, accept))
            hwnd, = set(file_drop._active) - before
            # Send a real wide DROPFILES block to our own test window. WM_DROPFILES
            # transfers ownership to DragFinish, including on rejection.
            paths = [r"C:\示例 文档.txt", r"C:\🖥\图片.png"]
            raw = struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(paths) + "\0\0").encode("utf-16le")
            kernel, user = ct.WinDLL("kernel32"), ct.WinDLL("user32")
            kernel.GlobalAlloc.argtypes, kernel.GlobalAlloc.restype = (wt.UINT, ct.c_size_t), wt.HANDLE
            kernel.GlobalLock.argtypes, kernel.GlobalLock.restype = (wt.HANDLE,), ct.c_void_p
            kernel.GlobalUnlock.argtypes = (wt.HANDLE,)
            user.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
            user.SendMessageW.restype = ct.c_ssize_t
            handle = kernel.GlobalAlloc(2, len(raw))
            self.assertTrue(handle)
            data = kernel.GlobalLock(handle)
            self.assertTrue(data)
            ct.memmove(data, raw, len(raw))
            kernel.GlobalUnlock(handle)
            user.SendMessageW(hwnd, file_drop._WM_DROPFILES, handle, 0)
            self.assertFalse(received)
            timeout = win.after(3000, win.quit)
            win.mainloop()
            win.after_cancel(timeout)
            self.assertEqual(received, [paths])
        finally:
            win.destroy()
        self.assertNotIn(hwnd, file_drop._active)
