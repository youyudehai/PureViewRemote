"""Local-only launcher and native viewer theme. No network or stream settings."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import tempfile
import tkinter as tk

from paths import DATA_DIR

PREFERENCE = DATA_DIR / "appearance.txt"

# One-to-one pairs let a live Tk tree change in either direction without
# destroying entry contents, dialogs, focus or ongoing connection callbacks.
_LIGHT = {
    "#0b101c": "#f3f6fc",
    "#131c2d": "#ffffff",
    "#1e2a41": "#eef3fc",
    "#293751": "#d9e3f2",
    "#0d1525": "#f5f8fd",
    "#f1f5ff": "#101d38",
    "#9daec8": "#526583",
    "#96b7ff": "#244fcf",
    "#2a3856": "#dce6fc",
    "#19253a": "#f2f5fb",
    "#b4c0de": "#526486",
    "#667595": "#8291ac",
    "#59dcb1": "#047961",
    "#eab963": "#996012",
    "#cbd5e1": "#354866",
    "#c5d4eb": "#314768",
    "#c9d6ea": "#334970",
    "#cedaf1": "#344669",
    "#283b70": "#e1eaff",
    "#2a3e65": "#e0eaff",
    "#24324d": "#dee7f8",
    "#64748b": "#51617e",
}
_DARK = {v: k for k, v in _LIGHT.items()}
_OPTIONS = (
    "background",
    "foreground",
    "activebackground",
    "activeforeground",
    "selectcolor",
    "selectbackground",
    "selectforeground",
    "insertbackground",
    "highlightbackground",
    "highlightcolor",
    "troughcolor",
    "disabledbackground",
    "disabledforeground",
)


def read_theme() -> str:
    try:
        with PREFERENCE.open("rb") as file:
            return "light" if file.read(16).strip() == b"light" else "dark"
    except OSError:
        return "dark"


def write_theme(mode: str) -> None:
    if mode not in ("light", "dark"):
        raise ValueError("Unknown appearance")
    PREFERENCE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=PREFERENCE.parent, prefix=".pv-config-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(mode.encode("ascii"))
            f.close()
            tmp.replace(PREFERENCE)
        finally:
            tmp.unlink(missing_ok=True)


def color(widget, value):
    mode = getattr(widget._root(), "_appearance", "dark")
    return (_LIGHT if mode == "light" else _DARK).get(value, value)


def _titlebar(win, mode):
    if os.name == "nt":
        try:
            handle = ctypes.windll.user32.GetParent(win.winfo_id())
            flag = ctypes.c_int(mode == "dark")
            ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, 20, ctypes.byref(flag), ctypes.sizeof(flag))
        except (OSError, AttributeError):
            pass


def apply_theme(root: tk.Misc, mode: str) -> None:
    """Repaint a complete window or a newly added subtree on its Tk thread."""
    root._root()._appearance = mode
    palette = _LIGHT if mode == "light" else _DARK
    todo = [root]
    while todo:
        widget = todo.pop()
        todo.extend(widget.winfo_children())
        if isinstance(widget, (tk.Tk, tk.Toplevel)):
            _titlebar(widget, mode)
        keys = widget.keys()
        changes = {}
        for option in _OPTIONS:
            if option in keys:
                value = str(widget.cget(option))
                if value in palette:
                    changes[option] = palette[value]
        if changes:
            widget.configure(**changes)
        if hasattr(widget, "_theme_changed"):
            widget._theme_changed()
