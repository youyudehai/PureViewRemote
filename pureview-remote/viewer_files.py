"""Local SDL file-transfer controls. No filesystem I/O on the input thread."""
from __future__ import annotations

import ctypes
import os
from pathlib import PureWindowsPath

from PIL import Image, ImageDraw, ImageFont
import sdl2

from settings_bridge import MAX_DROP_FILES


def _take_drop(event):
    # PySDL2 declares .file as c_char_p. Accessing that field produces a Python
    # bytes copy, so recover the original SDL allocation before freeing it.
    ptr = ctypes.c_void_p.from_address(
        ctypes.addressof(event.drop) + sdl2.SDL_DropEvent.file.offset).value
    if not ptr:
        return None
    try:
        if event.type == sdl2.SDL_DROPFILE:
            path = ctypes.string_at(ptr).decode("utf-8")
            # Only ordinary absolute drive paths from Explorer. Do not touch
            # UNC shares, device namespaces or alternate streams on this thread.
            target = PureWindowsPath(path)
            if (len(path) <= 32767 and target.is_absolute() and len(target.drive) == 2
                    and target.name and not target.is_reserved()
                    and ":" not in path[2:] and ".." not in target.parts):
                return path
    except UnicodeDecodeError:
        pass
    finally:
        sdl2.SDL_free(ptr)
    return None


class FileDrops:
    """Coalesce one Explorer selection. Discard sessions begun before auth."""

    def __init__(self):
        self.paths = None
        self.accept = False
        self.invalid = False

    def receive(self, event, authenticated):
        if event.type == sdl2.SDL_DROPBEGIN:
            self.paths = []
            self.accept = authenticated
            self.invalid = False
        elif event.type == sdl2.SDL_DROPCOMPLETE:
            paths, self.paths = self.paths, None
            if authenticated and self.accept:
                if self.invalid:
                    raise ValueError("Invalid file drop")
                return paths
        else:
            path = _take_drop(event)
            if event.type == sdl2.SDL_DROPFILE and authenticated:
                if self.paths is None:  # SDL backends without BEGIN/COMPLETE
                    return [path] if path else None
                if self.accept:
                    if not path or len(self.paths) >= MAX_DROP_FILES:
                        self.invalid = True
                    else:
                        self.paths.append(path)
        return None


def _button_texture(renderer, hover):
    # Two static, supersampled states. Subsequent video frames cost one blit.
    width, height = 116 * 2, 32 * 2
    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, width - 1, height - 1), 24,
                           "#315be9" if hover else "#101c36e8",
                           "#bcd7ff" if hover else "#6889c4", 2)
    icon = "#ffffff" if hover else "#84d9ff"
    for start, end, y in ((23, 53, 25), (53, 23, 40)):
        tip = end - 8 if start < end else end + 8
        draw.line((start, y, end, y), icon, 4)
        draw.line((tip, y - 8, end, y, tip, y + 8), icon, 4, joint="curve")
    for face in ("C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/msyh.ttc",
                 "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        try:
            font = ImageFont.truetype(face, 28)
            break
        except OSError:
            continue
    else:
        font = ImageFont.load_default(28)
    draw.text((124, 32), "文件传输", "#ffffff", font=font, anchor="mm")
    for x in (201, 210):
        for y in (23, 32, 41):
            draw.ellipse((x - 2, y - 2, x + 2, y + 2), "#bdd0f4")
    texture = sdl2.SDL_CreateTexture(renderer, sdl2.SDL_PIXELFORMAT_ARGB8888,
                                     sdl2.SDL_TEXTUREACCESS_STATIC, width, height)
    if texture:
        sdl2.SDL_SetTextureBlendMode(texture, sdl2.SDL_BLENDMODE_BLEND)
        if sdl2.SDL_UpdateTexture(texture, None, ctypes.c_char_p(image.tobytes("raw", "BGRA")), width * 4):
            sdl2.SDL_DestroyTexture(texture)
            return None
    return texture


class FilesButton:
    """A draggable top-edge button with hit testing in logical window units."""

    def __init__(self):
        self._textures = {}
        self.rect = None
        self.hover = False
        self.press = None
        self._moved = False
        self._anchor = 0.5
        self._travel = 0
        self.scale = 1.0

    def update_dpi(self, hwnd):
        if hwnd and os.name == "nt":
            try:
                dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd))
                self.scale = max(1, min(dpi / 96, 5))
            except (AttributeError, OSError):
                pass

    def render(self, renderer, width, height, out_w, out_h, hdr):
        self.rect = None
        if min(width, height, out_w, out_h) <= 0:
            return
        scale = min(self.scale, width / 128, height / 48)
        w, h = round(116 * scale), round(32 * scale)
        gap = round(5 * scale)
        self._travel = width - w - 2 * gap
        x = gap + round(self._travel * self._anchor)
        y = gap if hdr is None else hdr.y + hdr.h + gap
        if y + h > height or min(w, h) <= 0:
            return
        active = self.hover or self.press is not None
        if active not in self._textures:
            self._textures[active] = _button_texture(renderer, active)
        texture = self._textures[active]
        sx, sy = out_w / width, out_h / height
        dest = sdl2.SDL_Rect(round(x * sx), round(y * sy), round(w * sx), round(h * sy))
        if texture and sdl2.SDL_RenderCopy(renderer, texture, None, ctypes.byref(dest)) == 0:
            self.rect = sdl2.SDL_Rect(x, y, w, h)

    def hit(self, x, y):
        r = self.rect
        return r is not None and r.x <= x < r.x + r.w and r.y <= y < r.y + r.h

    def motion(self, x, y, buttons):
        self.hover = self.hit(x, y) and not buttons
        if self.press is not None:
            start, anchor = self.press
            delta = x - start
            if self._moved or abs(delta) >= 5 * self.scale:
                self._moved = True
                self._anchor = min(1, max(0, anchor + delta / max(1, self._travel)))
            return True
        return self.hover

    def left(self, x, y, down, activate):
        if down and self.hit(x, y):
            self.press = (x, self._anchor)
            self._moved = False
            return True
        if not down and self.press is not None:
            self.press = None
            self.hover = self.hit(x, y)
            if self.hover and not self._moved:
                activate()
            return True
        return False

    def reset(self):
        self.press = None
        self.hover = False

    def close(self):
        for texture in self._textures.values():
            if texture:
                sdl2.SDL_DestroyTexture(texture)
        self._textures.clear()
