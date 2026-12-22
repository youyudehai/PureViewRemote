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
PRIMARY = "#315be9"
ACTIVE = "#2a3856"
HERO = "#17388e"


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


# Sky, horizon, distant range, shaded ridge, foreground, water, moonlight.
_LANDSCAPES = (
    ("#133785", "#7cddff", "#479ede", "#2672c6", "#12316d", "#327adc", "#e0ffff"),
    ("#0b405c", "#83f5df", "#32bfb0", "#138094", "#0a415a", "#238d95", "#e1fff8"),
    (HERO, "#8bbfff", "#7295fa", "#3964d4", "#102761", "#507df1", "#e3fdff"),
    ("#432c86", "#ffc5bd", "#be88dd", "#7c57ce", "#372373", "#9366d9", "#fff2de"),
)


@lru_cache(maxsize=8)
def _art(width, height, scene=2):
    """Local vector landscape. A fixed aspect keeps the moon round on resize."""
    sky, mist, far, ridge, shore, water, light = _LANDSCAPES[scene]
    w, h = 540, 300
    horizon = 207
    im = Image.new("RGB", (w, h), sky)
    ramp = Image.linear_gradient("L")
    for y, end, a, b in ((0, horizon, sky, mist), (horizon, h, mist, water)):
        size = (w, end - y)
        im.paste(Image.composite(Image.new("RGB", size, b), Image.new("RGB", size, a),
                                 ramp.resize(size)), (0, y))
    d = ImageDraw.Draw(im, "RGBA")
    cx, cy = (341, 74) if scene != 3 else (370, 85)
    for radius, opacity in ((103, 8), (81, 14), (61, 23), (47, 42), (36, 255)):
        d.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=light + f"{opacity:02x}")
    for i in range(43):
        x, y = (23 + i * 149) % w, (31 + i * i * 13) % 115
        r = 2 if i % 5 == 0 else 1
        d.ellipse((x-r, y-r, x+r, y+r), fill=light + "bb")
    for x, y in ((272, 58), (473, 33)):
        d.polygon([(x, y - 8), (x+2, y-2), (x+7, y), (x+2, y+2), (x, y+8),
                   (x-2, y+2), (x-7, y), (x-2, y-2)], fill=light)
    for x, y, length in ((154, 76, 61), (350, 95, 71), (443, 70, 42)):
        d.line((x, y, x+length, y-3), fill=light + "75", width=2)

    def range_layer(points, color):
        d.polygon([(0, horizon), *points, (w, horizon)], fill=color)

    range_layer([(0, 100), (116, 139), (205, 94), (262, 133), (287, 122), (350, 151),
                 (410, 117), (433, 119), (490, 77), (540, 120)], far)
    d.polygon([(457, 102), (490, 77), (520, 103), (494, 92), (489, 98), (481, 95)], fill=light+"b0")
    range_layer([(0, 123), (135, 87), (233, 153), (253, 151), (367, 203),
                 (429, 160), (454, 155), (540, 103)], ridge)
    range_layer([(0, 140), (90, 123), (164, 170), (213, 178), (307, 207),
                 (376, 207), (429, 190), (465, 187), (540, 141)], shore)
    for i in range(21):
        y = horizon + 3 + i*4
        x = cx + round(14 * math.sin(i * 2))
        r = 7 + (i * 13) % 40
        d.line((x - r, y, x + r, y), fill=light+"bf", width=2)
        x = (i * 179) % w
        d.line((x, y, x+54, y), fill=water+"9c", width=2)
    d.polygon([(w, 202), (493, 235), (457, 244), (401, 278), (287, 300), (w, h)], fill=shore)
    for x, y, height_px in ((482, 243, 83), (517, 246, 136), (442, 268, 49), (465, 257, 58)):
        for i in range(3):
            base = y - (2-i)*height_px//4
            r = height_px * (i+3)//24
            d.polygon([(x-r, base), (x, base-height_px//2), (x+r, base)], fill=shore)
    return im.resize((width, height), Image.Resampling.LANCZOS)


def device_icon(parent, did, size=40):
    # Match DeviceArt.forDevice on Android using the Java hash of the ASCII ID.
    key = 0
    for digit in did:
        key = (31 * key + ord(digit)) & 0xffffffff
    return icon(parent, "device" + str((key ^ (key >> 16)) & 3), size=size)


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
            # Tk text occupies an opaque rectangle. Feather the scenery to
            # the right of that block without distorting it at narrow widths.
            occupied = max((child.winfo_reqwidth() for child in self.winfo_children()), default=0)
            aw = min(round(h * 1.8), w - occupied - self._radius - 3)
            if aw > 40:
                scene = _art(round(h * 1.8), h)
                left = round((scene.width - aw) * 0.63)
                mask = _rounded((w, h), self._radius, "white", None, "black").convert("L")
                alpha = Image.linear_gradient("L").transpose(Image.Transpose.ROTATE_90)
                fade = max(1, aw // 2)
                mask.paste(alpha.resize((fade, h)), (w-aw, 0))
                im.paste(scene.crop((left, 0, left+aw, h)), (w - aw, 0), mask.crop((w-aw, 0, w, h)))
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

    if name in ("device0", "device1", "device2", "device3"):
        scene = int(name[-1])
        d.rounded_rectangle((0, 0, 95, 95), 24, fill=_LANDSCAPES[scene][0])
        im.paste(_art(74, 48, scene), (11, 19))
        d.rounded_rectangle((8, 16, 88, 70), 7, outline="#f4faff", width=5)
        d.line((36, 80, 60, 80), fill="#f4faff", width=5)
    elif name == "lock":
        d.arc((24, 7, 72, 60), 180, 360, fill=color, width=7)
        line(6, 8, 6, 11)
        line(18, 8, 18, 11)
        rect(3, 10, 21, 22)
        line(12, 14, 12, 18)
    elif name == "screen":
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
    elif name == "game":
        line(3, 9, 6, 6, 18, 6, 21, 9, 23, 18, 20, 20, 15, 15, 9, 15, 4, 20, 1, 18, 3, 9)
        line(8, 9, 8, 14)
        line(5, 11, 11, 11)
        d.ellipse((57, 42, 66, 51), fill=color)
        d.ellipse((68, 33, 77, 42), fill=color)
    elif name == "ultra":
        line(3, 9, 7, 4, 17, 4, 22, 9, 12, 21, 2, 9, 22, 9)
        line(8, 9, 12, 4, 16, 9, 12, 20, 8, 9)
    elif name == "wan":
        line(3, 20, 3, 16, 6, 16, 6, 20, 3, 20)
        line(10, 20, 10, 10, 13, 10, 13, 20, 10, 20)
        line(17, 20, 17, 4, 20, 4, 20, 20, 17, 20)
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


class Switch(tk.Checkbutton):
    """Keep Tk's checkbutton state, keyboard handling and native invoke semantics."""

    def __init__(self, parent, **kw):
        super().__init__(parent, indicatoron=False, compound="left", relief="flat", offrelief="flat",
                         overrelief="flat", padx=3, pady=0, takefocus=True, **kw)
        self._theme_changed()

    def _theme_changed(self):
        def track(on):
            image = Image.new("RGBA", (116, 60))
            pen = ImageDraw.Draw(image)
            pen.rounded_rectangle((1, 2, 94, 57), 28, fill=PRIMARY if on else themed(self, "#667595"))
            left = 48 if on else 8
            pen.ellipse((left, 9, left+40, 50), fill="white")
            size = scale(self)
            return ImageTk.PhotoImage(image.resize((round(33*size), round(17*size)), Image.Resampling.LANCZOS),
                                      master=self)
        self._off, self._on = track(False), track(True)
        self.configure(image=self._off, selectimage=self._on, selectcolor=self["bg"])

    def destroy(self):
        self._off = self._on = None
        super().destroy()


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
        stacked=False,
    ):
        self._scale = scale(parent)
        self._stacked = stacked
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
            round((23 if self._text else 16) * self._scale) if self._symbol and not self._stacked else 0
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
        background = _rounded((w, h), self._radius, fill, border, self["bg"])
        if fill == PRIMARY and w >= h * 2:
            # Keep the focus ring visible around large primary actions.
            mask = _rounded((w, h), self._radius, "white", "black" if border else None, "black")
            ramp = Image.linear_gradient("L").transpose(Image.Transpose.ROTATE_90).resize((w, h))
            tint = Image.composite(Image.new("RGB", (w, h), "#5342dc"),
                                   Image.new("RGB", (w, h), "#225dea"), ramp)
            background.paste(tint, mask=mask.convert("L"))
        self._bg = ImageTk.PhotoImage(background, master=self)
        self.create_image(0, 0, anchor="nw", image=self._bg)
        x, y = w // 2, h // 2 + int(self._down and self._over)
        if self._symbol:
            n = round(16 * self._scale)
            self._img = ImageTk.PhotoImage(_symbol(self._symbol, n, color), master=self)
            if self._stacked:
                self.create_image(x, y-round(20*self._scale), image=self._img)
                y += round(11*self._scale)
            else:
                self.create_image((w - self._content_width() + n) // 2, y, image=self._img)
                x += round(11.5 * self._scale)
        if self._text:
            self.create_text(x, y, text=self._text, fill=color, justify="center", font=self._font)

    _theme_changed = _paint
