"""Ultra-lightweight Windows hardware cursor shape tracker (standard IDC IDs + custom RGBA bitmap)."""

from __future__ import annotations

import ctypes
import os
import struct
import zlib
from dataclasses import dataclass

# Canonical system cursor IDs mapped 1:1 with SDL_SystemCursor on client
SYS_CURSOR_ARROW = 0
SYS_CURSOR_IBEAM = 1
SYS_CURSOR_WAIT = 2
SYS_CURSOR_CROSSHAIR = 3
SYS_CURSOR_WAITARROW = 4
SYS_CURSOR_SIZENWSE = 5
SYS_CURSOR_SIZENESW = 6
SYS_CURSOR_SIZEWE = 7
SYS_CURSOR_SIZENS = 8
SYS_CURSOR_SIZEALL = 9
SYS_CURSOR_NO = 10
SYS_CURSOR_HAND = 11

# Windows IDC_* resource IDs -> our canonical SYS_CURSOR_* IDs
_WIN_IDC_TO_SYS: tuple[tuple[int, int], ...] = (
    (32512, SYS_CURSOR_ARROW),      # IDC_ARROW
    (32513, SYS_CURSOR_IBEAM),      # IDC_IBEAM
    (32514, SYS_CURSOR_WAIT),       # IDC_WAIT
    (32515, SYS_CURSOR_CROSSHAIR),  # IDC_CROSS
    (32650, SYS_CURSOR_WAITARROW),  # IDC_APPSTARTING
    (32642, SYS_CURSOR_SIZENWSE),   # IDC_SIZENWSE
    (32643, SYS_CURSOR_SIZENESW),   # IDC_SIZENESW
    (32644, SYS_CURSOR_SIZEWE),     # IDC_SIZEWE
    (32645, SYS_CURSOR_SIZENS),     # IDC_SIZENS
    (32646, SYS_CURSOR_SIZEALL),    # IDC_SIZEALL
    (32648, SYS_CURSOR_NO),         # IDC_NO
    (32649, SYS_CURSOR_HAND),       # IDC_HAND
)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenPos", _POINT),
    ]


class _ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", ctypes.c_int),
        ("xHotspot", ctypes.c_uint),
        ("yHotspot", ctypes.c_uint),
        ("hbmMask", ctypes.c_void_p),
        ("hbmColor", ctypes.c_void_p),
    ]


class _BITMAP(ctypes.Structure):
    _fields_ = [
        ("bmType", ctypes.c_long),
        ("bmWidth", ctypes.c_long),
        ("bmHeight", ctypes.c_long),
        ("bmWidthBytes", ctypes.c_long),
        ("bmPlanes", ctypes.c_ushort),
        ("bmBitsPixel", ctypes.c_ushort),
        ("bmBits", ctypes.c_void_p),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_ushort),
        ("biBitCount", ctypes.c_ushort),
        ("biCompression", ctypes.c_uint),
        ("biSizeImage", ctypes.c_uint),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_uint),
        ("biClrImportant", ctypes.c_uint),
    ]


@dataclass
class CursorShapePayload:
    """Serialized payload (without 3-byte PV+0x94 header) ready for UDP transmission."""
    key: tuple[int, int]   # (visible_flag, hCursor_int)
    body: bytes            # kind=0 hidden | kind=1 sys_id | kind=2 custom zlib BGRA


class WindowsCursorTracker:
    """Polls active Windows cursor handle (<0.02ms) and produces compact UDP cursor shape updates."""

    def __init__(self) -> None:
        self._ok = os.name == "nt"
        self._std_map: dict[int, int] = {}
        self._cache: dict[int, bytes] = {}
        self._last_key: tuple[int, int] | None = None
        self._last_payload: CursorShapePayload | None = None

        if self._ok:
            try:
                u = ctypes.windll.user32
                g = ctypes.windll.gdi32
                u.LoadCursorW.restype = ctypes.c_void_p
                u.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                u.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
                u.GetIconInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ICONINFO)]
                u.DrawIconEx.argtypes = [
                    ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                    ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
                ]
                g.CreateCompatibleDC.restype = ctypes.c_void_p
                g.CreateDIBSection.restype = ctypes.c_void_p
                g.SelectObject.restype = ctypes.c_void_p
                g.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                g.DeleteObject.argtypes = [ctypes.c_void_p]
                g.DeleteDC.argtypes = [ctypes.c_void_p]
                g.GetObjectW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

                for idc, sys_id in _WIN_IDC_TO_SYS:
                    h = u.LoadCursorW(None, idc)
                    if h:
                        self._std_map[int(h)] = sys_id
            except Exception:
                self._ok = False

    def _extract_custom_cursor_body(self, hcursor: int) -> bytes:
        cached = self._cache.get(hcursor)
        if cached is not None:
            return cached

        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        ii = _ICONINFO()
        if not u.GetIconInfo(ctypes.c_void_p(hcursor), ctypes.byref(ii)):
            return struct.pack(">BB", 1, SYS_CURSOR_ARROW)

        w, h = 32, 32
        hot_x, hot_y = int(ii.xHotspot), int(ii.yHotspot)
        has_color = bool(ii.hbmColor)
        try:
            bm = _BITMAP()
            if ii.hbmColor:
                if g.GetObjectW(ctypes.c_void_p(ii.hbmColor), ctypes.sizeof(bm), ctypes.byref(bm)):
                    w, h = int(bm.bmWidth), int(bm.bmHeight)
            elif ii.hbmMask:
                if g.GetObjectW(ctypes.c_void_p(ii.hbmMask), ctypes.sizeof(bm), ctypes.byref(bm)):
                    w, h = int(bm.bmWidth), max(1, int(bm.bmHeight) // 2)
        finally:
            if ii.hbmColor:
                g.DeleteObject(ctypes.c_void_p(ii.hbmColor))
            if ii.hbmMask:
                g.DeleteObject(ctypes.c_void_p(ii.hbmMask))

        if w <= 0 or h <= 0 or w > 128 or h > 128:
            return struct.pack(">BB", 1, SYS_CURSOR_ARROW)

        # Keep custom cursor compact (<= 48x48) so compressed BGRA fits easily in 1 UDP packet
        draw_w, draw_h = w, h
        if draw_w > 48 or draw_h > 48:
            scale = min(48.0 / draw_w, 48.0 / draw_h)
            draw_w = max(16, int(round(draw_w * scale)))
            draw_h = max(16, int(round(draw_h * scale)))
            hot_x = int(round(hot_x * scale))
            hot_y = int(round(hot_y * scale))
        hot_x = max(0, min(draw_w - 1, hot_x))
        hot_y = max(0, min(draw_h - 1, hot_y))

        hdc = g.CreateCompatibleDC(None)
        if not hdc:
            return struct.pack(">BB", 1, SYS_CURSOR_ARROW)
        dib = None
        old = None
        try:
            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(bmi)
            bmi.biWidth = draw_w
            bmi.biHeight = -draw_h  # top-down BGRA
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0
            bits = ctypes.c_void_p()
            dib = g.CreateDIBSection(ctypes.c_void_p(hdc), ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
            if not dib or not bits.value:
                return struct.pack(">BB", 1, SYS_CURSOR_ARROW)
            old = g.SelectObject(ctypes.c_void_p(hdc), ctypes.c_void_p(dib))
            ctypes.memset(bits.value, 0, draw_w * draw_h * 4)
            u.DrawIconEx(ctypes.c_void_p(hdc), 0, 0, ctypes.c_void_p(hcursor), draw_w, draw_h, 0, None, 3)
            raw = ctypes.string_at(bits.value, draw_w * draw_h * 4)
        finally:
            if old:
                g.SelectObject(ctypes.c_void_p(hdc), ctypes.c_void_p(old))
            if dib:
                g.DeleteObject(ctypes.c_void_p(dib))
            g.DeleteDC(ctypes.c_void_p(hdc))

        # Check if any visible alpha pixels exist (monochrome XOR cursors without color bitmap may draw alpha=0)
        has_alpha = any(raw[i] != 0 for i in range(3, len(raw), 4))
        if not has_alpha:
            if not has_color:
                # Monochrome cursor (commonly I-Beam in apps that clone IDC_IBEAM): use crisp native I-Beam or Arrow
                body = struct.pack(">BB", 1, SYS_CURSOR_IBEAM if hot_x > 2 else SYS_CURSOR_ARROW)
            else:
                body = struct.pack(">BB", 1, SYS_CURSOR_ARROW)
        else:
            comp = zlib.compress(raw, level=6)
            if len(comp) <= 1100:
                body = struct.pack(">BHHHH", 2, draw_w, draw_h, hot_x, hot_y) + comp
            else:
                body = struct.pack(">BB", 1, SYS_CURSOR_ARROW)

        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[hcursor] = body
        return body

    def poll(self, force: bool = False) -> CursorShapePayload | None:
        """Return CursorShapePayload if cursor changed (or force=True), else None."""
        if not self._ok:
            return None
        ci = _CURSORINFO()
        ci.cbSize = ctypes.sizeof(ci)
        if not ctypes.windll.user32.GetCursorInfo(ctypes.byref(ci)):
            return None

        visible = 1 if (ci.flags & 0x00000001) else 0  # CURSOR_SHOWING = 1
        h = int(ci.hCursor or 0)
        key = (visible, h)
        if not force and key == self._last_key:
            return None

        if not visible or not h:
            body = b"\x00"
        elif h in self._std_map:
            body = struct.pack(">BB", 1, self._std_map[h])
        else:
            body = self._extract_custom_cursor_body(h)

        payload = CursorShapePayload(key=key, body=body)
        self._last_key = key
        self._last_payload = payload
        return payload


def _monitor_cursor(monitor, x: int, y: int, visible: bool, composite: bool):
    """Invert WindowsInputController.move_abs, including negative monitor origins."""
    if monitor is None or monitor.width < 2 or monitor.height < 2:
        return None
    nx = (x - monitor.x) / (monitor.width - 1)
    ny = (y - monitor.y) / (monitor.height - 1)
    inside = 0 <= nx <= 1 and 0 <= ny <= 1
    # Do not reveal coordinates on another display. Keep a marker at the edge
    # when the pointer is off the captured screen or hidden by Windows.
    return (round(max(0., min(1., nx)), 6), round(max(0., min(1., ny)), 6),
            bool(composite and visible and inside))


def mobile_cursor(monitor, composite: bool):
    """Read the current pointer without inspecting or transferring cursor bitmaps."""
    if os.name != "nt" or monitor is None:
        return None
    info = _CURSORINFO()
    info.cbSize = ctypes.sizeof(info)
    try:
        if not ctypes.windll.user32.GetCursorInfo(ctypes.byref(info)):
            return None
    except (OSError, AttributeError):
        return None
    return _monitor_cursor(monitor, info.ptScreenPos.x, info.ptScreenPos.y, info.flags == 1, composite)
