"""Zero-dependency Windows SendInput driver for gaming (scancodes + relative mouse) and desktop control."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time

from monitors import MonitorInfo, enable_dpi_awareness, get_virtual_desktop

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

# Set proper 64-bit pointer types for clipboard APIs
_kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wt.HGLOBAL
_kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
_kernel32.GlobalUnlock.restype = wt.BOOL
_kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
_kernel32.GlobalFree.restype = wt.HGLOBAL

_user32.OpenClipboard.argtypes = [wt.HWND]
_user32.OpenClipboard.restype = wt.BOOL
_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wt.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wt.BOOL
_user32.GetClipboardData.argtypes = [wt.UINT]
_user32.GetClipboardData.restype = wt.HANDLE
_user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
_user32.SetClipboardData.restype = wt.HANDLE

_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1

_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_XDOWN = 0x0080
_MOUSEEVENTF_XUP = 0x0100
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_MOUSEEVENTF_VIRTUALDESK = 0x4000
_MOUSEEVENTF_ABSOLUTE = 0x8000

_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_SCANCODE = 0x0008

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wt.DWORD),
        ("u", _INPUT_UNION),
    ]


_user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wt.UINT


# DOM KeyboardEvent.code -> (XT hardware scancode, is_extended, vk_fallback)
# Using hardware scancodes ensures DirectInput / Raw Input 3D games respond reliably.
DOM_CODE_TO_SCAN: dict[str, tuple[int, bool, int]] = {
    "Escape": (0x01, False, 0x1B),
    "Digit1": (0x02, False, 0x31),
    "Digit2": (0x03, False, 0x32),
    "Digit3": (0x04, False, 0x33),
    "Digit4": (0x05, False, 0x34),
    "Digit5": (0x06, False, 0x35),
    "Digit6": (0x07, False, 0x36),
    "Digit7": (0x08, False, 0x37),
    "Digit8": (0x09, False, 0x38),
    "Digit9": (0x0A, False, 0x39),
    "Digit0": (0x0B, False, 0x30),
    "Minus": (0x0C, False, 0xBD),
    "Equal": (0x0D, False, 0xBB),
    "Backspace": (0x0E, False, 0x08),
    "Tab": (0x0F, False, 0x09),
    "KeyQ": (0x10, False, 0x51),
    "KeyW": (0x11, False, 0x57),
    "KeyE": (0x12, False, 0x45),
    "KeyR": (0x13, False, 0x52),
    "KeyT": (0x14, False, 0x54),
    "KeyY": (0x15, False, 0x59),
    "KeyU": (0x16, False, 0x55),
    "KeyI": (0x17, False, 0x49),
    "KeyO": (0x18, False, 0x4F),
    "KeyP": (0x19, False, 0x50),
    "BracketLeft": (0x1A, False, 0xDB),
    "BracketRight": (0x1B, False, 0xDD),
    "Enter": (0x1C, False, 0x0D),
    "ControlLeft": (0x1D, False, 0xA2),
    "KeyA": (0x1E, False, 0x41),
    "KeyS": (0x1F, False, 0x53),
    "KeyD": (0x20, False, 0x44),
    "KeyF": (0x21, False, 0x46),
    "KeyG": (0x22, False, 0x47),
    "KeyH": (0x23, False, 0x48),
    "KeyJ": (0x24, False, 0x4A),
    "KeyK": (0x25, False, 0x4B),
    "KeyL": (0x26, False, 0x4C),
    "Semicolon": (0x27, False, 0xBA),
    "Quote": (0x28, False, 0xDE),
    "Backquote": (0x29, False, 0xC0),
    "ShiftLeft": (0x2A, False, 0xA0),
    "Backslash": (0x2B, False, 0xDC),
    "KeyZ": (0x2C, False, 0x5A),
    "KeyX": (0x2D, False, 0x58),
    "KeyC": (0x2E, False, 0x43),
    "KeyV": (0x2F, False, 0x56),
    "KeyB": (0x30, False, 0x42),
    "KeyN": (0x31, False, 0x4E),
    "KeyM": (0x32, False, 0x4D),
    "Comma": (0x33, False, 0xBC),
    "Period": (0x34, False, 0xBE),
    "Slash": (0x35, False, 0xBF),
    "ShiftRight": (0x36, True, 0xA1),
    "NumpadMultiply": (0x37, False, 0x6A),
    "AltLeft": (0x38, False, 0xA4),
    "Space": (0x39, False, 0x20),
    "CapsLock": (0x3A, False, 0x14),
    "F1": (0x3B, False, 0x70),
    "F2": (0x3C, False, 0x71),
    "F3": (0x3D, False, 0x72),
    "F4": (0x3E, False, 0x73),
    "F5": (0x3F, False, 0x74),
    "F6": (0x40, False, 0x75),
    "F7": (0x41, False, 0x76),
    "F8": (0x42, False, 0x77),
    "F9": (0x43, False, 0x78),
    "F10": (0x44, False, 0x79),
    "NumLock": (0x45, True, 0x90),
    "ScrollLock": (0x46, False, 0x91),
    "Numpad7": (0x47, False, 0x67),
    "Numpad8": (0x48, False, 0x68),
    "Numpad9": (0x49, False, 0x69),
    "NumpadSubtract": (0x4A, False, 0x6D),
    "Numpad4": (0x4B, False, 0x64),
    "Numpad5": (0x4C, False, 0x65),
    "Numpad6": (0x4D, False, 0x66),
    "NumpadAdd": (0x4E, False, 0x6B),
    "Numpad1": (0x4F, False, 0x61),
    "Numpad2": (0x50, False, 0x62),
    "Numpad3": (0x51, False, 0x63),
    "Numpad0": (0x52, False, 0x60),
    "NumpadDecimal": (0x53, False, 0x6E),
    "IntlBackslash": (0x56, False, 0xE2),
    "F11": (0x57, False, 0x7A),
    "F12": (0x58, False, 0x7B),
    # Extended keys
    "NumpadEnter": (0x1C, True, 0x0D),
    "ControlRight": (0x1D, True, 0xA3),
    "NumpadDivide": (0x35, True, 0x6F),
    "PrintScreen": (0x37, True, 0x2C),
    "AltRight": (0x38, True, 0xA5),
    "Home": (0x47, True, 0x24),
    "ArrowUp": (0x48, True, 0x26),
    "PageUp": (0x49, True, 0x21),
    "ArrowLeft": (0x4B, True, 0x25),
    "ArrowRight": (0x4D, True, 0x27),
    "End": (0x4F, True, 0x23),
    "ArrowDown": (0x50, True, 0x28),
    "PageDown": (0x51, True, 0x22),
    "Insert": (0x52, True, 0x2D),
    "Delete": (0x53, True, 0x2E),
    "MetaLeft": (0x5B, True, 0x5B),
    "MetaRight": (0x5C, True, 0x5C),
    "ContextMenu": (0x5D, True, 0x5D),
    # Media keys (VK-only with scan=0)
    "AudioVolumeMute": (0, False, 0xAD),
    "AudioVolumeDown": (0, False, 0xAE),
    "AudioVolumeUp": (0, False, 0xAF),
    "MediaTrackNext": (0, False, 0xB0),
    "MediaTrackPrevious": (0, False, 0xB1),
    "MediaStop": (0, False, 0xB2),
    "MediaPlayPause": (0, False, 0xB3),
    "Pause": (0, False, 0x13),
}


def _send_inputs(items: list[_INPUT]) -> int:
    if not items:
        return 0
    arr = (_INPUT * len(items))(*items)
    return int(_user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT)))


class WindowsInputController:
    """Injects mouse, keyboard (scancode + Unicode), shortcuts, and clipboard sync."""

    def __init__(self, dry_run: bool = False) -> None:
        enable_dpi_awareness()
        self.dry_run = dry_run
        self._pressed_codes: set[str] = set()
        self._pressed_scans: set[tuple[int, bool]] = set()
        self._pressed_buttons: set[int] = set()
        self._vdesk_cache = get_virtual_desktop()
        self._vdesk_time = time.monotonic()

    def _get_vdesk(self):
        now = time.monotonic()
        if now - self._vdesk_time > 5.0:
            self._vdesk_cache = get_virtual_desktop()
            self._vdesk_time = now
        return self._vdesk_cache

    def move_abs(self, nx: float, ny: float, monitor: MonitorInfo | None = None) -> None:
        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        if self.dry_run:
            return
        vdesk = self._get_vdesk()
        if monitor is not None:
            px = monitor.x + nx * max(1, monitor.width - 1)
            py = monitor.y + ny * max(1, monitor.height - 1)
        else:
            px = vdesk.x + nx * max(1, vdesk.width - 1)
            py = vdesk.y + ny * max(1, vdesk.height - 1)

        ax = int(round((px - vdesk.x) * 65535.0 / max(1, vdesk.width - 1)))
        ay = int(round((py - vdesk.y) * 65535.0 / max(1, vdesk.height - 1)))
        ax = max(0, min(65535, ax))
        ay = max(0, min(65535, ay))

        inp = _INPUT(type=_INPUT_MOUSE)
        inp.mi = _MOUSEINPUT(
            dx=ax,
            dy=ay,
            mouseData=0,
            dwFlags=_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=0,
        )
        _send_inputs([inp])

    def move_rel(self, dx: int, dy: int) -> None:
        dx_i, dy_i = int(dx), int(dy)
        if dx_i == 0 and dy_i == 0:
            return
        if self.dry_run:
            return
        inp = _INPUT(type=_INPUT_MOUSE)
        inp.mi = _MOUSEINPUT(dx=dx_i, dy=dy_i, mouseData=0, dwFlags=_MOUSEEVENTF_MOVE, time=0, dwExtraInfo=0)
        _send_inputs([inp])

    def mouse_button(self, button: int, down: bool) -> None:
        # button: 0=left, 1=middle, 2=right, 3=back(X1), 4=forward(X2)
        if down:
            self._pressed_buttons.add(button)
        else:
            self._pressed_buttons.discard(button)
        if self.dry_run:
            return

        flag_map = {
            0: (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP, 0),
            1: (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP, 0),
            2: (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP, 0),
            3: (_MOUSEEVENTF_XDOWN, _MOUSEEVENTF_XUP, 1),
            4: (_MOUSEEVENTF_XDOWN, _MOUSEEVENTF_XUP, 2),
        }
        entry = flag_map.get(button)
        if not entry:
            return
        down_flag, up_flag, mdata = entry
        inp = _INPUT(type=_INPUT_MOUSE)
        inp.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=mdata, dwFlags=(down_flag if down else up_flag), time=0, dwExtraInfo=0)
        _send_inputs([inp])

    def mouse_wheel(self, dx: float, dy: float) -> None:
        if self.dry_run:
            return
        items: list[_INPUT] = []
        if dy:
            # Browser wheel deltaY > 0 means scroll down; Win32 WHEEL < 0 means scroll down
            delta = int(max(-1200, min(1200, -dy)))
            if delta != 0:
                inp = _INPUT(type=_INPUT_MOUSE)
                inp.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=delta & 0xFFFFFFFF, dwFlags=_MOUSEEVENTF_WHEEL, time=0, dwExtraInfo=0)
                items.append(inp)
        if dx:
            delta_x = int(max(-1200, min(1200, dx)))
            if delta_x != 0:
                inp = _INPUT(type=_INPUT_MOUSE)
                inp.mi = _MOUSEINPUT(dx=0, dy=0, mouseData=delta_x & 0xFFFFFFFF, dwFlags=_MOUSEEVENTF_HWHEEL, time=0, dwExtraInfo=0)
                items.append(inp)
        if items:
            _send_inputs(items)

    def key_event(self, code: str, down: bool) -> bool:
        entry = DOM_CODE_TO_SCAN.get(code)
        if entry is None:
            return False
        if down:
            self._pressed_codes.add(code)
        else:
            self._pressed_codes.discard(code)
        if self.dry_run:
            return True

        scan, is_ext, vk = entry
        inp = _INPUT(type=_INPUT_KEYBOARD)
        if scan > 0:
            flags = _KEYEVENTF_SCANCODE
            if is_ext:
                flags |= _KEYEVENTF_EXTENDEDKEY
            if not down:
                flags |= _KEYEVENTF_KEYUP
            inp.ki = _KEYBDINPUT(wVk=0, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
        else:
            flags = 0 if down else _KEYEVENTF_KEYUP
            inp.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
        _send_inputs([inp])
        return True

    def key_scancode(self, scan: int, is_ext: bool, down: bool) -> None:
        """Inject a raw Windows XT hardware scan code directly (for native SDL2 viewer)."""
        if scan <= 0:
            return
        key = (int(scan), bool(is_ext))
        if down:
            self._pressed_scans.add(key)
        else:
            self._pressed_scans.discard(key)
        if self.dry_run:
            return
        flags = _KEYEVENTF_SCANCODE
        if is_ext:
            flags |= _KEYEVENTF_EXTENDEDKEY
        if not down:
            flags |= _KEYEVENTF_KEYUP
        inp = _INPUT(type=_INPUT_KEYBOARD)
        inp.ki = _KEYBDINPUT(wVk=0, wScan=int(scan), dwFlags=flags, time=0, dwExtraInfo=0)
        _send_inputs([inp])

    def key_combo(self, codes: list[str]) -> None:
        for c in codes:
            self.key_event(c, True)
        time.sleep(0.02)
        for c in reversed(codes):
            self.key_event(c, False)

    def type_text(self, text: str) -> None:
        """Send arbitrary UTF-16 text (including Chinese IME text from phones) via KEYEVENTF_UNICODE."""
        if not text or self.dry_run:
            return
        utf16 = text.encode("utf-16-le")
        items: list[_INPUT] = []
        for i in range(0, len(utf16), 2):
            unit = utf16[i] | (utf16[i + 1] << 8)
            if unit == 0x000A:  # newline -> Enter
                self.key_event("Enter", True)
                self.key_event("Enter", False)
                continue
            down = _INPUT(type=_INPUT_KEYBOARD)
            down.ki = _KEYBDINPUT(wVk=0, wScan=unit, dwFlags=_KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
            up = _INPUT(type=_INPUT_KEYBOARD)
            up.ki = _KEYBDINPUT(wVk=0, wScan=unit, dwFlags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
            items.append(down)
            items.append(up)
        if items:
            _send_inputs(items)

    def release_all(self) -> None:
        """Prevent stuck keys/buttons when client blurs, exits pointer lock, or disconnects."""
        for code in list(self._pressed_codes):
            self.key_event(code, False)
        for scan, is_ext in list(self._pressed_scans):
            self.key_scancode(scan, is_ext, False)
        for btn in list(self._pressed_buttons):
            self.mouse_button(btn, False)

    def lock_workstation(self) -> None:
        if not self.dry_run:
            _user32.LockWorkStation()

    def get_clipboard_text(self) -> str:
        if self.dry_run:
            return ""
        if not _user32.OpenClipboard(None):
            return ""
        try:
            handle = _user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = _kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                _kernel32.GlobalUnlock(handle)
        except Exception:
            return ""
        finally:
            _user32.CloseClipboard()

    def set_clipboard_text(self, text: str) -> bool:
        if self.dry_run:
            return True
        encoded = (text + "\x00").encode("utf-16-le")
        if not _user32.OpenClipboard(None):
            return False
        try:
            _user32.EmptyClipboard()
            hmem = _kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
            if not hmem:
                return False
            ptr = _kernel32.GlobalLock(hmem)
            if not ptr:
                _kernel32.GlobalFree(hmem)
                return False
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                _kernel32.GlobalUnlock(hmem)
            if not _user32.SetClipboardData(_CF_UNICODETEXT, hmem):
                _kernel32.GlobalFree(hmem)
                return False
            return True
        except Exception:
            return False
        finally:
            _user32.CloseClipboard()
