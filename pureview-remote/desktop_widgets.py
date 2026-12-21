"""Small, DPI-aware Tk controls and locally drawn artwork for the launcher."""

from __future__ import annotations

from functools import lru_cache
import math
import tkinter as tk
from tkinter import font

from PIL import Image, ImageDraw, ImageTk
from appearance import color as themed

BG = "#0b101c"
CARD = "#131c2d"
SOFT = "#1e2a41"
LINE = "#293751"
FIELD = "#0d1525"
INK = "#f1f5ff"
SECONDARY = "#9daec8"
BLUE = "#96b7ff"
PRIMARY = "#5363e8"
ACTIVE = "#2a3856"
HERO = "#20346a"


def scale(widget):
    return max(1.0, widget.winfo_fpixels("1i") / 96)


def _rounded(size, radius, fill, edge, outside):
    """Draw just one antialiased corner and reflect it. No full-size supersampling."""
    width, height = size
    r = max(0, min(radius, width // 2, height // 2))
    im = Image.new("RGB", size, fill)
    if edge:
        ImageDraw.Draw(im).rectangle((0, 0, width - 1, height - 1), outline=edge)
    if r:
        tile = Image.new("RGB", (r * 3, r * 3), outside)
        ImageDraw.Draw(tile).ellipse((0, 0, 6 * r - 1, 6 * r - 1), fill, edge, 3)
        tile = tile.resize((r, r), Image.Resampling.LANCZOS)
        im.paste(tile)
        im.paste(tile.transpose(Image.Transpose.FLIP_LEFT_RIGHT), (width - r, 0))
        im.paste(tile.transpose(Image.Transpose.FLIP_TOP_BOTTOM), (0, height - r))
        im.paste(tile.transpose(Image.Transpose.ROTATE_180), (width - r, height - r))
    return im


@lru_cache(maxsize=3)
def _art(width, height):
    """A satellite display with orbital paths, drawn entirely from local primitives."""
    s = 3
    w, h = width * s, height * s
    im = Image.new("RGB", (w, h), HERO)
    d = ImageDraw.Draw(im)

    def xy(x, y):
        return round(x * w / 200), round(y * h / 140)

    def box(a, b, c, e):
        return (*xy(a, b), *xy(c, e))

    for i in range(115, 0, -1):
        t = (1 - i / 115) ** 1.5
        d.ellipse(
            box(139 - i, 57 - i, 139 + i, 57 + i),
            fill=(32 + round(56 * t), 52 + round(53 * t), 106 + round(127 * t)),
        )
    for i in (60, 82, 102):
        d.ellipse(box(130 - i, 62 - i, 130 + i, 62 + i), outline="#3f5596", width=s)
    for y in (109, 117):
        d.ellipse(box(49, y - 13, 187, y + 12), outline="#546ec4", width=s)
    d.ellipse(box(75, 98, 160, 118), fill="#182d65")
    for x, y, r in ((59, 36, 3), (177, 32, 2), (49, 95, 2), (158, 122, 2), (35, 64, 1)):
        d.ellipse(box(x - r, y - r, x + r, y + r), fill="#84defa")

    def poly(points, color):
        d.polygon([xy(*p) for p in points], fill=color)

    poly([(98, 104), (131, 99), (147, 106), (110, 112)], "#829ae9")
    poly([(112, 83), (128, 81), (128, 105), (112, 107)], "#5672c4")
    poly([(118, 87), (128, 86), (128, 105), (118, 106)], "#c5daff")
    poly([(72, 33), (163, 19), (170, 24), (170, 84), (77, 99), (71, 94)], "#9fbaff")
    poly([(77, 38), (170, 24), (170, 84), (77, 99)], "#394e98")
    poly([(80, 40), (167, 27), (167, 80), (80, 94)], "#152b67")
    for k in range(22):
        points = [
            xy(x, 60 - (x - 80) * 0.15 + 10 * math.sin(x / 14 + k / 20) + k * 0.77) for x in range(81, 167)
        ]
        d.line(points, fill=(87 + k * 5, 230 - k * 6, 253), width=max(1, s // 2))
    poly([(136, 65), (158, 73), (149, 78), (154, 89), (148, 91), (143, 81), (137, 88)], "#f0fbff")
    # Feather the right edge of the painted halo into the device card.
    for i in range(24 * s):
        alpha = (24 * s - i) / (24 * s)
        tint = ImageDraw.Draw(im, "RGBA")
        tint.line((w - 1 - i, 0, w - 1 - i, h), fill=(32, 52, 106, int(alpha * 255)))
    return im.resize((width, height), Image.Resampling.LANCZOS)


class Surface(tk.Canvas):
    """A backdrop whose regular Tk children still participate in geometry management."""

    def __init__(self, parent, fill=CARD, *, radius=14, edge=LINE, hero=False, **kw):
        super().__init__(parent, bg=fill, width=1, height=1, bd=0, highlightthickness=0, **kw)
        self._outside = parent.cget("bg")
        self._radius = round(radius * scale(self))
        self._edge, self._hero = edge, hero
        self.bind("<Configure>", self._draw)

    def _theme_changed(self):
        self._draw()

    def destroy(self):
        # Tcl images must be released on the UI thread, even if a callback
        # still holds this widget when a background worker runs cyclic GC.
        self._photo = None
        super().destroy()

    def _draw(self, event=None):
        w, h = self.winfo_width(), self.winfo_height()
        if w < 2 or h < 2:
            return
        im = _rounded((w, h), self._radius, self["bg"], themed(self, self._edge), themed(self, self._outside))
        if self._hero:
            # Keep the entire illustration to the right of the device code
            # when the launcher shares its width with the sidebar.
            occupied = max((child.winfo_reqwidth() for child in self.winfo_children()), default=0)
            aw = min(round(h * 1.44), int(w * 0.47), w - occupied - 2 * self._radius)
            if aw > 40:
                ah = min(h - 4, aw)
                im.paste(_art(aw, ah), (w - aw - self._radius, (h - ah) // 2))
        self._photo = ImageTk.PhotoImage(im, master=self)
        self.delete("panel")
        self.create_image(0, 0, image=self._photo, anchor="nw", tags="panel")


@lru_cache(maxsize=90)
def _symbol(name, size, color):
    """Consistent stroke icons, independent of the installed emoji fonts."""
    im = Image.new("RGBA", (96, 96))
    d = ImageDraw.Draw(im)

    def line(*p):
        d.line([round(x * 4) for x in p], fill=color, width=7, joint="curve")

    def rect(x, y, w, h):
        d.rounded_rectangle((4 * x, 4 * y, 4 * w, 4 * h), 8, outline=color, width=7)

    if name == "screen":
        rect(2, 3, 22, 17)
        line(12, 16, 12, 21)
        line(7, 21, 17, 21)
    elif name == "cloud":
        d.arc((4, 32, 50, 79), 88, 267, fill=color, width=7)
        d.arc((21, 15, 78, 72), 188, 348, fill=color, width=7)
        d.arc((51, 37, 93, 79), 265, 452, fill=color, width=7)
        line(6, 19, 18, 19)
    elif name == "link":
        line(3, 8, 20, 8, 15, 3)
        line(21, 16, 4, 16, 9, 21)
    elif name == "arrow":
        line(3, 12, 21, 12)
        line(14, 5, 21, 12, 14, 19)
    elif name == "copy":
        rect(8, 8, 21, 22)
        line(5, 16, 3, 16, 3, 3, 16, 3, 16, 5)
    elif name == "qr":
        for x, y in ((2, 2), (2, 14), (14, 2)):
            rect(x, y, x + 8, y + 8)
        line(15, 14, 15, 18, 20, 18, 20, 22)
        line(21, 14, 23, 14)
        line(14, 22, 16, 22)
    elif name == "tune":
        for y, x in ((5, 8), (12, 16), (19, 10)):
            line(2, y, x - 3, y)
            line(x + 3, y, 22, y)
            d.ellipse((4 * x - 10, 4 * y - 10, 4 * x + 10, 4 * y + 10), outline=color, width=6)
    elif name == "speed":
        d.arc((6, 11, 90, 95), 146, 394, fill=color, width=7)
        line(4, 19, 20, 19)
        line(11, 15, 17, 9)
        d.ellipse((36, 51, 52, 67), fill=color)
    elif name == "history":
        d.arc((9, 10, 87, 88), 218, 535, fill=color, width=7)
        line(2, 3, 2, 10, 8, 10)
        line(12, 6, 12, 12, 16, 15)
    elif name == "trash":
        line(3, 6, 21, 6)
        line(9, 3, 15, 3)
        line(5, 6, 6, 21, 18, 21, 19, 6)
        line(10, 10, 10, 17)
        line(14, 10, 14, 17)
    elif name == "shield":
        line(12, 2, 21, 6, 20, 15, 16, 20, 12, 22, 8, 20, 4, 15, 3, 6, 12, 2)
        line(8, 11, 11, 14, 16, 9)
    elif name == "paste":
        rect(4, 4, 20, 22)
        d.rounded_rectangle((32, 4, 64, 26), 6, fill=color)
        line(8, 11, 16, 11)
        line(8, 16, 14, 16)
    elif name == "stop":
        rect(4, 4, 20, 20)
    elif name == "sun":
        d.ellipse((27, 27, 69, 69), outline=color, width=7)
        for i in range(8):
            c, s = math.cos(i * math.pi / 4), math.sin(i * math.pi / 4)
            line(12 + 8 * c, 12 + 8 * s, 12 + 11 * c, 12 + 11 * s)
    elif name == "moon":
        d.arc((7, 7, 89, 89), 19, 252, fill=color, width=7)
        d.arc((32, -13, 110, 65), 62, 201, fill=color, width=7)
    return im.resize((size, size), Image.Resampling.LANCZOS)


class _Icon(tk.Label):
    def __init__(self, parent, name, color, size):
        super().__init__(parent, bg=parent["bg"], bd=0, padx=0, pady=0)
        self._symbol, self._color, self._pixels = name, color, round(size * scale(parent))
        self._theme_changed()

    def _theme_changed(self):
        self.image = ImageTk.PhotoImage(
            _symbol(self._symbol, self._pixels, themed(self, self._color)), master=self
        )
        self.configure(image=self.image)

    def destroy(self):
        self.image = None
        super().destroy()


def icon(parent, name, color=BLUE, size=18):
    return _Icon(parent, name, color, size)


class Action(tk.Canvas):
    """Keyboard and mouse button with a drawn background and optional line icon."""

    def __init__(
        self,
        parent,
        text,
        command,
        *,
        family,
        fill=SOFT,
        hover=ACTIVE,
        fg=INK,
        symbol="",
        pixels=32,
        size=9,
        bold=False,
        padx=12,
        radius=8,
    ):
        self._scale = scale(parent)
        self._font = font.Font(root=parent, family=family, size=size, weight="bold" if bold else "normal")
        self._command, self._over, self._down, self._enabled = command, False, False, True
        self._text, self._fill, self._hover, self._fg, self._symbol = text, fill, hover, fg, symbol
        self._pad, self._radius = round(padx * self._scale), round(radius * self._scale)
        super().__init__(
            parent,
            height=round(pixels * self._scale),
            width=self._content_width() + 2 * self._pad,
            bg=parent["bg"],
            highlightthickness=0,
            bd=0,
            takefocus=1,
            cursor="hand2",
        )
        self.bind("<Configure>", self._paint)
        self.bind("<Enter>", lambda e: self._pointer(True))
        self.bind("<Leave>", lambda e: self._pointer(False))
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", self._paint)
        self.bind("<FocusOut>", self._paint)
        for key in ("<Return>", "<space>"):
            self.bind(key, lambda e: self.invoke())

    def destroy(self):
        self._enabled = False
        self._img = self._bg = self._font = self._command = None
        super().destroy()

    def _content_width(self):
        return max(self._font.measure(line) for line in self._text.split("\n")) + (
            round((23 if self._text else 16) * self._scale) if self._symbol else 0
        )

    def style(self, *, text=None, fill=None, hover=None, fg=None, symbol=None, enabled=None):
        if text is not None:
            self._text = text
        if fill is not None:
            self._fill = fill
        if hover is not None:
            self._hover = hover
        if fg is not None:
            self._fg = fg
        if symbol is not None:
            self._symbol = symbol
        if enabled is not None:
            self._enabled = enabled
            self.configure(takefocus=int(enabled), cursor="hand2" if enabled else "arrow")
        self.configure(width=self._content_width() + 2 * self._pad)
        self._paint()

    def _pointer(self, over):
        self._over = over
        self._paint()

    def _press(self, event):
        self._down = self._enabled
        self._paint()

    def _release(self, event):
        click = self._down and 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        self._down = False
        self._paint()
        if click:
            self.invoke()

    def invoke(self):
        if self._enabled:
            return self._command()

    def _paint(self, event=None):
        w, h = self.winfo_width(), self.winfo_height()
        if w < 2 or h < 2:
            return
        self.delete("all")
        color = themed(self, self._fg if self._enabled else "#667595")
        fill = themed(self, self._hover if self._over and self._enabled else self._fill)
        border = themed(self, BLUE) if self.focus_get() is self else None
        self._bg = ImageTk.PhotoImage(_rounded((w, h), self._radius, fill, border, self["bg"]), master=self)
        self.create_image(0, 0, anchor="nw", image=self._bg)
        x, y = w // 2, h // 2 + int(self._down and self._over)
        if self._symbol:
            n = round(16 * self._scale)
            self._img = ImageTk.PhotoImage(_symbol(self._symbol, n, color), master=self)
            self.create_image((w - self._content_width() + n) // 2, y, image=self._img)
            x += round(11.5 * self._scale)
        if self._text:
            self.create_text(x, y, text=self._text, fill=color, justify="center", font=self._font)

    _theme_changed = _paint
