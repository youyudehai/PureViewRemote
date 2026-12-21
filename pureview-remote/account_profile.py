"""Local PureView profile and a separate in-memory OneDrive profile for the active account."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from functools import lru_cache, partial
from io import BytesIO
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, font
import unicodedata

from PIL import Image, ImageDraw, ImageOps, ImageTk

from appearance import apply_theme, color
from cloud_errors import UserSyncError
from desktop_widgets import BG, BLUE, CARD, FIELD, INK, LINE, PRIMARY, SECONDARY, SOFT, Surface
from profile_cloud import ProfileCloud, ProfileConflict, ProfileRecord

_EDGE = 384
_INPUT_LIMIT = 16 * 1024 * 1024
_PROFILE_LIMIT = 600_000
_FAMILY = "Microsoft YaHei UI"
_WARN = "#eab963"


@dataclass(frozen=True)
class Profile:
    nickname: str = "PureView 用户"
    photo: Image.Image | None = None


def _path() -> Path:
    # Never write personal images alongside source, a portable executable or OneDrive files.
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    directory = local / "PureViewRemote" if local.is_absolute() else Path.home() / ".pureviewremote"
    return directory / "profile-v1.json"


def nickname(value: str) -> str:
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError
    name = value.strip(" \u3000\u00a0")
    if not 1 <= len(name) <= 20 or not any(unicodedata.category(c)[0] in "LNPS" for c in name):
        raise ValueError
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") and c not in "\u200c\u200d"
           for c in name):
        raise ValueError
    return name


def _read(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError
    return data


def thumbnail(path: Path) -> Image.Image:
    data = _read(path, _INPUT_LIMIT)
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
        w, h = source.size
        if max(w, h) > 16_384 or w * h > 50_000_000 or getattr(source, "is_animated", False):
            raise ValueError
        # Downsample large camera JPEGs before allocating a full decoded raster.
        source.draft("RGB", (1024, 1024))
        if source.width * source.height > 25_000_000:
            raise ValueError
        source.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
        image = ImageOps.fit(ImageOps.exif_transpose(source).convert("RGBA"),
                             (_EDGE, _EDGE), method=Image.Resampling.LANCZOS)
        clean = Image.new("RGB", image.size, "#e7edff")
        clean.paste(image, mask=image.getchannel("A"))
        return clean


def load_profile() -> Profile:
    try:
        raw = _read(_path(), _PROFILE_LIMIT)
    except FileNotFoundError:
        return Profile()
    record = json.loads(raw.decode("utf-8"))
    name = nickname(record["nickname"])
    pixels = base64.b64decode(record["rgb"], validate=True)
    if not pixels:
        return Profile(name)
    if len(pixels) != _EDGE * _EDGE * 3:
        raise ValueError
    return Profile(name, Image.frombytes("RGB", (_EDGE, _EDGE), pixels))


def save_profile(value: Profile) -> Profile:
    name = nickname(value.nickname)
    photo = value.photo
    if photo is not None and (photo.mode != "RGB" or photo.size != (_EDGE, _EDGE)):
        raise ValueError
    # Only the square's pixels survive. No EXIF, location, file names or account identifiers.
    rgb = base64.b64encode(photo.tobytes()).decode("ascii") if photo is not None else ""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".pv-profile-", delete=False)
    stage = Path(output.name)
    try:
        with output:
            json.dump({"nickname": name, "rgb": rgb}, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)
    return Profile(name, photo)


def _jpeg(photo):
    if photo is None:
        return b""
    small = photo.resize((192, 192), Image.Resampling.LANCZOS).convert("RGB")
    small.info.clear()
    for quality in (91, 83, 72):
        output = BytesIO()
        small.save(output, "JPEG", quality=quality)
        if output.tell() <= 45000:
            return output.getvalue()
    raise UserSyncError("头像过大，请换一张照片。")


def _decode(record):
    if record is None:
        return None
    image = None
    if record.avatar:
        with Image.open(BytesIO(record.avatar), formats=("JPEG",)) as photo:
            if photo.size != (192, 192) or photo.getexif():
                raise ValueError
            image = photo.convert("RGB")
            image.info.clear()
    return Profile(nickname(record.nickname), image)


def _exchange(result, cloud, value, previous, same_photo):
    """Perform codec and Graph work off Tk. A failed or conflicting write is never retried."""
    try:
        if value is None:
            record = cloud.profile()
        else:
            avatar = previous.avatar if same_photo and previous else _jpeg(value.photo)
            record = cloud.publish_profile(ProfileRecord(value.nickname, avatar), previous.etag if previous else None)
        result.put((record, _decode(record), ""))
    except ProfileConflict:
        result.put((None, None, "其他设备已修改资料。请重新读取后再编辑。"))
    except UserSyncError as error:
        result.put((None, None, str(error)))
    except Exception:
        result.put((None, None, "无法同步个人资料，请检查网络或重新读取。"))


@lru_cache(maxsize=1)
def _default_avatar():
    # Same silhouette, mint horizon and glint as the Android profile.
    image = Image.new("RGB", (384, 384))
    draw = ImageDraw.Draw(image)
    for y in range(384):
        t = y / 383
        draw.line((0, y, 383, y), fill=(round(151 - 100*t), round(166 - 101*t), round(255 - 89*t)))
    draw.ellipse((120, 204, 569, 503), fill="#88edde")
    draw.ellipse((-89, 227, 394, 543), fill="#3049b3")
    draw.ellipse((132, 80, 251, 199), fill="white")
    draw.ellipse((68, 227, 315, 513), fill="#f0f5ff")
    draw.polygon([(288, 70), (295, 99), (319, 108), (295, 117), (288, 144), (281, 117),
                  (256, 108), (281, 99)], fill="#e0fffa")
    return image


def _portrait(master, photo, edge):
    size = (edge, edge)
    result = (photo or _default_avatar()).resize(size, Image.Resampling.LANCZOS)
    mask = Image.new("L", (edge * 3, edge * 3))
    ImageDraw.Draw(mask).ellipse((0, 0, edge * 3 - 1, edge * 3 - 1), fill=255)
    result.putalpha(mask.resize(size, Image.Resampling.LANCZOS))
    return ImageTk.PhotoImage(result, master=master)


def _status(app):
    center = getattr(app, "_device_center", None)
    mode = center.state.mode if center else ""
    if mode == "account_graph":
        return ("微软账号 · 需处理", _WARN) if getattr(center, "error", "") else ("微软账号 · 已登录", "#59dcb1")
    if mode == "account_folder":
        return "OneDrive 目录", BLUE
    if mode in ("graph", "folder", "shared"):
        return "密钥同步", BLUE
    return "未登录 · 账号管理", SECONDARY


def _work(task, pending):
    # A worker receives immutable arguments only, never Tk widgets or callbacks.
    try:
        pending.put(task())
    except Exception:
        pending.put(None)


class _ProfileCard(tk.Frame):
    def __init__(self, app, parent):
        super().__init__(parent, bg=CARD)
        self.app = app
        self.p = app._px
        self.local = self.value = Profile()
        self.cloud = self.login = self.record = self.remote = self.cloud_timer = None
        self.sync_error = ""
        self.status = _status(app)
        self.dialog = self.timer = None
        self.loaded = self.load_error = self.hovered = self.edit_when_ready = False
        bar = self.bar = tk.Canvas(self, height=self.p(68), width=1, highlightthickness=0,
                                   bd=0, bg=CARD, cursor="hand2", takefocus=1)
        bar.pack(fill="x")
        self.title = font.Font(root=self, family=_FAMILY, size=11, weight="bold")
        self.subtitle = font.Font(root=self, family=_FAMILY, size=9)
        self.portrait = _portrait(self, None, self.p(44))
        bar.bind("<Map>", self._load)
        bar.bind("<Configure>", self._draw)
        bar.bind("<FocusIn>", self._draw)
        bar.bind("<FocusOut>", self._draw)
        bar.bind("<Enter>", lambda event: self._hover(True))
        bar.bind("<Leave>", lambda event: self._hover(False))
        for key in ("<Button-1>", "<Return>", "<space>"):
            bar.bind(key, lambda event: self.edit())

    def _run(self, task, finish):
        pending = SimpleQueue()

        def poll():
            try:
                result = pending.get_nowait()
            except Empty:
                self.timer = self.after(35, poll)
                return
            self.timer = None
            finish(result)

        threading.Thread(target=_work, args=(task, pending), daemon=True, name="profile-io").start()
        self.timer = self.after(20, poll)

    def _load(self, event):
        if not self.loaded and self.timer is None:
            self._run(load_profile, self._update)

    def _update(self, value):
        self.loaded, self.load_error = True, value is None
        self.local = value or Profile()
        self._display()
        if self.edit_when_ready:
            self.edit_when_ready = False
            self.edit()

    def _display(self):
        self.value = self.remote or self.local
        self.portrait = _portrait(self, self.value.photo, self.p(44))
        self._draw()

    def session(self, service=None, *, refresh=False):
        """Called by DeviceCenter on the Tk thread. Never reuse data across login generations."""
        login = service.graph_login if service else None
        if login != self.login:
            if self.dialog:
                self.dialog.destroy()
            if self.cloud and self.timer is not None and self.loaded:
                self.after_cancel(self.timer)
                self.timer = None
            if self.cloud_timer is not None:
                self.after_cancel(self.cloud_timer)
            self.login = login
            self.cloud_timer = self.record = self.remote = None
            self.sync_error = ""
            self.cloud = ProfileCloud(service) if login else None
            self._display()
            refresh = True
        if refresh and self.cloud and self.cloud_timer is None and not self.dialog:
            self.exchange()

    def exchange(self, value=None):
        cloud = self.cloud
        if cloud is None or self.cloud_timer is not None:
            return
        pending = SimpleQueue()
        same = value is not None and self.remote is not None and value.photo is self.remote.photo
        threading.Thread(target=_exchange, args=(pending, cloud, value, self.record, same),
                         daemon=True, name="profile-sync").start()

        def poll():
            if cloud is not self.cloud:
                return
            try:
                record, remote, error = pending.get_nowait()
            except Empty:
                self.cloud_timer = self.after(65, poll)
                return
            self.cloud_timer = None
            self.sync_error = error
            if not error:
                self.record, self.remote = record, remote
            self._display()
            if self.dialog:
                self.dialog.synced(value is not None)

        self.cloud_timer = self.after(30, poll)

    def refresh(self):
        status = _status(self.app)
        if status != self.status:
            self.status = status
            self._draw()

    def _hover(self, hovered):
        self.hovered = hovered
        self._draw()

    def _draw(self, event=None):
        bar, p = self.bar, self.p
        w, h = bar.winfo_width(), bar.winfo_height()
        if w < 2:
            return
        bar.delete("all")
        focused = bar.focus_get() is bar
        bar.configure(bg=color(self, SOFT if focused or self.hovered else CARD))
        bar.create_image(p(31), h // 2, image=self.portrait)
        status, indicator = ("资料同步异常", _WARN) if self.sync_error else self.status
        # Anti-aliased status ring and disclosure arrow remain crisp at fractional display scales.
        side = p(15)
        ring = Image.new("RGBA", (60, 60))
        ImageDraw.Draw(ring).ellipse((0, 0, 59, 59), fill=color(self, indicator), outline=bar["bg"], width=8)
        self.dot = ImageTk.PhotoImage(ring.resize((side, side), Image.Resampling.LANCZOS), master=self)
        bar.create_image(p(48), p(51), image=self.dot)
        arrow = Image.new("RGBA", (60, 60))
        ImageDraw.Draw(arrow).line((21, 10, 39, 30, 21, 50), fill=color(self, BLUE if focused else SECONDARY),
                                   width=8, joint="curve")
        self.arrow = ImageTk.PhotoImage(arrow.resize((side, side), Image.Resampling.LANCZOS), master=self)
        y = h // 2
        bar.create_image(w - p(15), y, image=self.arrow)
        for text, face, ink, offset in ((self.value.nickname, self.title, INK, -11),
                                        (status, self.subtitle, SECONDARY, 11)):
            length = len(text)
            while length and face.measure(text) > w - p(88):
                length -= 1
                text = text[:length] + "…"
            bar.create_text(p(64), y + p(offset), anchor="w", text=text, font=face, fill=color(self, ink))

    _theme_changed = _draw

    def edit(self):
        if self.dialog:
            self.dialog.lift()
            self.dialog.focus_set()
        elif not self.loaded:
            self.edit_when_ready = True
        elif self.timer is None:
            self.dialog = _Editor(self)

    def destroy(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
        if self.cloud_timer is not None:
            self.after_cancel(self.cloud_timer)
        if self.dialog:
            self.dialog.destroy()
        self.portrait = self.dot = self.arrow = self.title = self.subtitle = None
        super().destroy()


class _Editor(tk.Toplevel):
    def __init__(self, card):
        app, p = card.app, card.p
        super().__init__(card, bg=BG)
        # A private local photo never becomes a cloud draft implicitly.
        draft = (card.remote or Profile()) if card.cloud else card.local
        self.card, self.photo, self.saving = card, draft.photo, False
        self.local_btn = self.retry = None
        self.withdraw()
        self.title("个人资料  ·  PureView Remote")
        self.transient(app.root)
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda event: self.cancel())
        pad = p(22)
        app._caption(self, "个人资料", size=15, bold=True, fg=INK).pack(anchor="w", padx=pad, pady=(p(16), p(4)))
        subtitle = ("保存后同步到 OneDrive，不修改微软账号资料。\n请勿共享应用目录，有权限的人也能查看昵称和头像。"
                    if card.cloud else "只保存在这台电脑上，不会修改微软账号。")
        app._caption(self, subtitle, justify="left").pack(anchor="w", padx=pad)
        if card.cloud:
            tools = tk.Frame(self, bg=BG)
            tools.pack(fill="x", padx=pad, pady=(p(10), 0))
            self.local_btn = app._action(tools, "使用本机资料", self.use_local, pixels=29, fg=BLUE)
            self.local_btn.pack(side="left")
            self.retry = app._action(tools, "重新读取", self.retry_cloud, pixels=29, symbol="history")
            self.retry.pack(side="right")
        panel = Surface(self)
        panel.pack(fill="x", padx=pad, pady=(p(16), 0))
        row = tk.Frame(panel, bg=CARD)
        row.pack(fill="x", padx=p(16), pady=p(16))
        self.avatar = tk.Label(row, bg=CARD, bd=0, cursor="hand2")
        self.avatar.pack(side="left")
        self.avatar.bind("<Button-1>", lambda event: self.choose())
        self.choose_btn = app._action(row, "选择照片", self.choose, fg=BLUE, bold=True)
        self.choose_btn.pack(side="left", padx=(p(16), p(4)))
        self.reset_btn = app._action(row, "恢复默认头像", self.reset, fill=CARD, fg=SECONDARY)
        self.reset_btn.pack(side="left")
        self._preview()
        labels = tk.Frame(panel, bg=CARD)
        labels.pack(fill="x", padx=p(18))
        app._caption(labels, "昵称", bold=True, fg=INK).pack(side="left")
        self.reset_name = app._action(labels, "恢复默认昵称", self.default_name, pixels=24, size=8,
                                      padx=4, fg=SECONDARY, fill=CARD)
        self.reset_name.pack(side="right")
        self.entry = tk.Entry(panel, font=(_FAMILY, 11), width=26, bg=FIELD, fg=INK, insertbackground=INK,
                              relief="flat", highlightthickness=1, highlightbackground=LINE, highlightcolor=BLUE)
        self.entry.pack(fill="x", padx=p(18), pady=(p(6), p(16)), ipady=p(7))
        self.entry.insert(0, draft.nickname)
        self.entry.bind("<Return>", lambda event: self.save())
        self.note = app._caption(self, "", justify="left", wraplength=p(364))
        self.note.pack(anchor="w", padx=pad, pady=p(11))
        self.notice("无法读取旧资料，保存会替换本机资料。" if card.load_error else "", card.load_error)
        footer = tk.Frame(self, bg=BG)
        footer.pack(fill="x", padx=pad, pady=(0, p(20)))
        self.account = app._action(footer, "账号管理", self.manage, symbol="cloud", fg=BLUE, pixels=36)
        self.account.pack(side="left")
        self.save_btn = app._action(footer, "保存并同步" if card.cloud else "保存", self.save,
                                    fill=PRIMARY, hover="#6579ff", fg="#fefeff",
                                    bold=True, pixels=36, padx=24)
        self.save_btn.pack(side="right")
        self.cancel_btn = app._action(footer, "取消", self.cancel, pixels=36, padx=18)
        self.cancel_btn.pack(side="right", padx=p(8))
        if card.cloud:
            self.note.configure(height=2, anchor="w")
            self.synced(False)
        apply_theme(self, getattr(app.root, "_appearance", "dark"))
        self.update_idletasks()
        w, h = max(p(412), self.winfo_reqwidth()), self.winfo_reqheight()
        x = app.root.winfo_rootx() + (app.root.winfo_width() - w) // 2
        y = app.root.winfo_rooty() + (app.root.winfo_height() - h) // 2
        x = max(0, min(x, self.winfo_screenwidth() - w))
        y = max(0, min(y, self.winfo_screenheight() - h - p(56)))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.deiconify()
        self.entry.focus_set()

    def notice(self, message="", error=False):
        self.note.configure(text=message or "昵称最多 20 个字符，静态照片不超过 16 MB。",
                            fg=color(self, _WARN if error else SECONDARY))

    def _preview(self):
        self.preview = _portrait(self, self.photo, self.card.p(72))
        self.avatar.configure(image=self.preview)
        self.reset_btn.style(enabled=self.photo is not None)

    def _busy(self, busy):
        self.choose_btn.style(enabled=not busy)
        self.reset_btn.style(enabled=not busy and self.photo is not None)
        self.save_btn.style(enabled=not busy)
        self.account.style(enabled=not busy)
        self.cancel_btn.style(enabled=not self.saving)
        self.reset_name.style(enabled=not self.saving)
        self.entry.configure(state="disabled" if self.saving else "normal")
        if self.retry:
            self.retry.style(enabled=not busy)
            self.local_btn.style(enabled=not busy and not self.card.load_error)

    def _populate(self, value):
        self.entry.delete(0, "end")
        self.entry.insert(0, value.nickname)
        self.photo = value.photo
        self._preview()

    def use_local(self):
        self._populate(self.card.local)
        self.notice("已载入本机昵称和头像。点「保存并同步」后才会上传。")

    def retry_cloud(self):
        self.card.exchange()
        self.synced(False)

    def synced(self, saved):
        self.saving = False
        reading = self.card.cloud_timer is not None
        self._busy(reading)
        if reading or self.card.sync_error:
            self.entry.configure(state="disabled")
            self.choose_btn.style(enabled=False)
            self.reset_btn.style(enabled=False)
            self.reset_name.style(enabled=False)
            self.local_btn.style(enabled=False)
            self.save_btn.style(enabled=False)
            self.notice("正在读取云端资料…" if reading else self.card.sync_error, not reading)
        elif saved:
            self.destroy()
        else:
            self._populate(self.card.remote or Profile())
            if not self.card.remote and self.card.local != Profile():
                self.notice("云端还没有资料。可点「使用本机资料」载入昵称和头像。")
            else:
                self.notice()

    def choose(self):
        if self.card.timer is not None or self.card.cloud_timer is not None or self.card.sync_error:
            return
        name = filedialog.askopenfilename(parent=self, title="选择头像",
                                          filetypes=[("照片", "*.jpg *.jpeg *.png *.webp")])
        if not name or not self.winfo_exists():
            return
        self._busy(True)
        self.notice("正在处理照片…")
        self.card._run(partial(thumbnail, Path(name)), self._chosen)

    def _chosen(self, photo):
        if self.card.dialog is not self:
            return
        self._busy(False)
        if photo is None:
            self.notice("请换用较小的 JPG、PNG 或静态 WebP 图片。", True)
            return
        self.photo = photo
        self._preview()
        self.notice("照片已预览，保存后生效。")

    def reset(self):
        self.photo = None
        self._preview()
        self.notice("保存后将恢复默认头像。")

    def default_name(self):
        self.entry.delete(0, "end")
        self.entry.insert(0, Profile().nickname)
        self.entry.focus_set()

    def save(self):
        if self.card.timer is not None or self.card.cloud_timer is not None or self.card.sync_error:
            return
        try:
            value = Profile(nickname(self.entry.get()), self.photo)
        except ValueError:
            self.notice("请输入 1 到 20 个可见字符。", True)
            self.entry.focus_set()
            return
        self.saving = True
        self._busy(True)
        self.notice("正在保存…")
        if self.card.cloud:
            self.card.exchange(value)
        else:
            self.card._run(partial(save_profile, value), self._saved)

    def _saved(self, value):
        self.saving = False
        if self.card.dialog is not self:
            if value is not None:
                self.card._update(value)
            return
        if value is None:
            self._busy(False)
            self.notice("保存失败，请检查本机可用空间与文件权限。", True)
            return
        self.card._update(value)
        self.destroy()

    def manage(self):
        if self.card.timer is None:
            self.cancel()
            self.card.app._devices().show()

    def cancel(self):
        if not self.saving:
            self.destroy()

    def destroy(self):
        self.card.dialog = self.preview = None
        super().destroy()


def build_profile(app, parent) -> tk.Frame:
    return _ProfileCard(app, parent)
