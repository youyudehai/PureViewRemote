"""Opt-in downloads of the Windows EXE from the official public GitHub repository."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import queue
import re
from tempfile import NamedTemporaryFile
import threading
import time
import urllib.request

from app_upgrade import apply_update, discard_update, download_update, edition
from paths import DATA_DIR
from version_info import FILE_VERSION, VERSION

_REPO = "youyudehai/PureViewRemote"
_EXE = "PureViewRemote.exe"
_CACHE = DATA_DIR / ".pv-config-windows-update.json"
_DAY = 24 * 60 * 60
_MAX_BYTES = 2 * 1024 * 1024
_TAG = re.compile(r"v(0|[1-9][0-9]{0,4})\.(0|[1-9][0-9]{0,4})(?:\.(0|[1-9][0-9]{0,4}))?")


def _version(tag):
    match = _TAG.fullmatch(tag) if isinstance(tag, str) else None
    if match:
        parts = tuple(map(int, match.groups("0"))) + (0,)
        if max(parts) <= 65535:
            return parts
    return ()


def download_url(tag: str) -> str:
    # Never open an arbitrary URL supplied by a release, redirect or local cache.
    if not _version(tag):
        raise ValueError("Invalid Windows version")
    return f"https://github.com/{_REPO}/releases/download/{tag}/{_EXE}"


def _windows_tag(item):
    if not isinstance(item, dict) or item.get("draft") is not False or item.get("prerelease") is not False:
        return ""
    tag = item.get("tag_name")
    assets = item.get("assets")
    if not _version(tag) or not isinstance(assets, list):
        return ""
    for asset in assets:
        if (isinstance(asset, dict) and asset.get("name") == _EXE and asset.get("state") == "uploaded"
                and type(asset.get("size")) is int and asset["size"] > 0
                and asset.get("browser_download_url") == download_url(tag)):
            return tag
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _page(page: int) -> list:
    request = urllib.request.Request(
        f"https://api.github.com/repos/{_REPO}/releases?per_page=20&page={page}",
        headers={"User-Agent": "PureViewRemote-Windows", "Accept": "application/vnd.github+json"},
    )
    # Only this HTTPS endpoint. No account tokens, device IDs or web cookies.
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=5) as response:
        if response.status != 200 or response.geturl() != request.full_url:
            raise ValueError("Unexpected GitHub response")
        data = response.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Release list too large")
    items = json.loads(data)
    if not isinstance(items, list):
        raise ValueError("Invalid release list")
    return items


def latest_windows() -> str:
    # Android-only releases may appear before the latest Windows package.
    for page in range(1, 4):
        items = _page(page)
        latest = max((_windows_tag(item) for item in items), key=_version, default="")
        if latest:
            return latest
        if len(items) < 20:
            break
    raise ValueError("No verified Windows release")


@dataclass(frozen=True)
class Update:
    tag: str
    checked: int
    later: bool = False

    @property
    def available(self):
        return _version(self.tag) > FILE_VERSION

    def save(self):
        try:
            with NamedTemporaryFile(dir=_CACHE.parent, prefix=".pv-config-", delete=False) as temp:
                try:
                    temp.write(json.dumps(asdict(self)).encode("ascii"))
                    temp.close()
                    Path(temp.name).replace(_CACHE)
                finally:
                    Path(temp.name).unlink(missing_ok=True)
        except OSError:
            pass  # A read-only profile must not disable the actual check.


def check(manual=False):
    now = int(time.time())
    if not manual:
        try:
            with _CACHE.open("rb") as file:
                cached = Update(**json.loads(file.read(512)))
            if (_version(cached.tag) and type(cached.later) is bool and type(cached.checked) is int
                    and 0 <= now - cached.checked < _DAY):
                return cached
        except (ValueError, TypeError, OSError):
            pass
    current = Update(latest_windows(), now)
    current.save()
    return current


def _worker(out, manual):
    try:
        out.put(check(manual))
    except Exception:
        # Keep errors on the public network separate from all remote sessions.
        out.put(None)


class _Download:
    """One worker, no Tk references. Cancellation also covers a late completion."""

    def __init__(self, tag):
        self.tag = tag
        self.progress = (0, 0)
        self.cancel = threading.Event()
        self.done = threading.Event()
        self._lock = threading.Lock()
        self.path = None
        self.error = ""

    def _progress(self, received, size):
        self.progress = received, size

    def run(self):
        try:
            path = download_update(self.tag, self._progress, self.cancel)
            with self._lock:
                if not self.cancel.is_set():
                    self.path = path
                    return
            discard_update(path)
        except Exception as exc:
            # Don't show network errors containing request URLs or filesystem paths.
            if isinstance(exc, RuntimeError) and str(exc).startswith("请"):
                self.error = str(exc)
            elif isinstance(exc, PermissionError):
                self.error = "程序目录不可写，请检查文件权限后重试。"
            else:
                self.error = "下载或校验失败，已保留当前版本。"
        finally:
            self.done.set()

    def close(self):
        with self._lock:
            self.cancel.set()
            path, self.path = self.path, None
        if path is not None:
            discard_update(path)


class WindowsUpdates:
    """Tk owns the update state. Background checks never steal focus."""

    def __init__(self, app, footer):
        self.app, self.footer = app, footer
        self.offer = self.later = self.box = None
        self.current = None
        self.busy = self.failed = False
        self.next_check = 0
        self.transfer = self.staged = self.timer = None
        self.confirm = False
        self._last_poll = None
        self.message = ""

    def about(self, body):
        import tkinter as tk
        from desktop_widgets import BLUE
        app = self.app
        row = tk.Frame(body, bg=body["bg"])
        row.pack(fill="x", pady=(app._px(14), 0))
        app._caption(row, f"Windows  ·  {edition()}").pack(side="left")
        app._action(row, "检查更新", self.show, fg=BLUE).pack(side="right")

    def show(self):
        import tkinter as tk
        from appearance import apply_theme
        from desktop_widgets import BG, BLUE, CARD, PRIMARY, SOFT, Surface

        if self.box is not None and self.box.winfo_exists():
            self.box.deiconify()
            self.box.lift()
            return
        app, p = self.app, self.app._px
        box = self.box = tk.Toplevel(app.root, bg=BG)
        box.title("检查更新")
        box.transient(app.root)
        box.resizable(False, False)
        pad = Surface(box)
        pad.pack(padx=p(16), pady=p(16))
        body = tk.Frame(pad, bg=CARD)
        body.pack(padx=p(24), pady=p(22))
        app._section(body, "cloud", "检查更新")
        app._caption(body, f"PureView Remote  ·  Windows {edition()}  ·  v{VERSION}").pack(
            anchor="w", pady=(p(8), p(20)))
        self.status = app._caption(body, "", size=11, bold=True, fg=BLUE)
        self.status.pack(anchor="w")
        track = tk.Frame(body, bg=SOFT, width=p(374), height=p(5))
        track.pack(fill="x", pady=p(12))
        self.bar = tk.Frame(track, bg=PRIMARY)
        self.note = app._caption(body, "", anchor="w", justify="left", height=2)
        self.note.pack(fill="x", pady=(0, p(18)))
        self.button = app._action(body, "检查更新", self._secondary, fg=BLUE)
        self.button.pack(side="left")
        self.get = app._action(body, "", self._primary, fill=PRIMARY, fg="white", bold=True)

        def dismiss():
            # Keep the download in the background, never restart unexpectedly.
            self.require_confirmation()
            box.destroy()

        box.bind("<Escape>", lambda _: dismiss())
        box.protocol("WM_DELETE_WINDOW", dismiss)
        apply_theme(box, app._theme)
        if not self.current or self.current.later or not self.current.available:
            self.manual()
        self._render()

    def _secondary(self):
        if self.transfer:
            self.transfer.cancel.set()
            self._render()
        elif self.staged:
            self.close()
            self.message = "已取消更新"
            self._render()
        else:
            self.manual()

    def _primary(self):
        if self.staged:
            self._install(self.app.update_gate.epoch)
        else:
            self.download()

    def _render(self):
        update = self.current
        available = update and update.available
        active = self.transfer or self.staged
        idle = self._idle()
        badge = ""
        fraction = 0
        secondary = "检查更新"
        primary = ""
        note = "仅检查 Windows 版本。\n有新版本时，可在这里下载更新。"
        if self.transfer:
            count, size = self.transfer.progress
            fraction = count / size if size else 0
            secondary = "取消下载"
            badge = f"更新进度 {fraction:.0%}"
            text = f"正在下载 {update.tag}  ·  {fraction:.0%}"
            if self.transfer.cancel.is_set():
                text = "正在取消下载…"
            elif size and size == count:
                text = "正在校验更新文件…"
            elif size:
                text += f"  ·  {count / 2**20:.1f} / {size / 2**20:.1f} MB"
        elif self.staged:
            fraction = 1
            badge = "更新待确认"
            text = f"{update.tag} 已就绪"
            secondary = "取消更新"
            primary = "确认重启" if idle else "等待会话结束"
        elif self.busy:
            text = "正在检查 Windows 更新…"
        elif self.failed:
            text = "暂时无法检查，请稍后重试"
        elif available:
            text = self.message or f"发现新版 {update.tag}"
            if edition() == "源码版":
                note = "源码版仅支持检查更新，请通过源码更新。"
            else:
                primary = "重新下载" if self.message else "下载并重启"
            if not update.later and idle:
                badge = f"新版 {update.tag}"
        else:
            text = "已是最新 Windows 版" if update else "Windows 版本更新"
        if active or primary:
            if not idle:
                note = "远控和文件传输不会中断。\n会话结束后，请在此确认重启。"
            elif active and self.confirm:
                note = "更新后将保留账号和设置。\n请在此确认重启 PureView。"
            else:
                note = "下载完成后，空闲时自动重启 PureView 并保留设置。\n如有远控或文件传输，会话结束后需确认重启。"

        if self.box is not None and self.box.winfo_exists():
            self.status.configure(text=text)
            if fraction:
                self.bar.place(x=0, y=0, relwidth=fraction, relheight=1)
            else:
                self.bar.place_forget()
            self.note.configure(text=note)
            cancelling = self.transfer and self.transfer.cancel.is_set()
            self.button.style(text=secondary, enabled=not self.busy and not cancelling)
            if primary:
                from desktop_widgets import PRIMARY, SOFT
                enabled = not self.staged or idle
                self.get.style(text=primary, enabled=enabled, fill=PRIMARY if enabled else SOFT)
                self.get.pack(side="right")
            else:
                self.get.pack_forget()

        if not badge:
            if self.offer is not None:
                self.later.pack_forget()
                self.offer.pack_forget()
            return
        if self.offer is None:
            from desktop_widgets import BLUE, SECONDARY
            self.offer = self.app._action(self.footer, "", self.show, fill="#283b70", fg=BLUE,
                                          symbol="arrow", pixels=28, padx=9)
            self.later = self.app._action(self.footer, "稍后", self.defer, fg=SECONDARY,
                                          fill=self.footer["bg"], pixels=28, padx=6)
        self.offer.style(text=badge)
        if active:
            self.later.pack_forget()
        else:
            self.later.pack(side="right", padx=self.app._px(5))
        self.offer.pack(side="right", padx=(self.app._px(8), 0))

    def _idle(self):
        app = self.app
        if (app._exiting or app.client_tunnel is not None or app._approval_window is not None
                or app._changing_access or app.update_gate.active or app._devices().connecting
                or app.root.state() not in ("normal", "zoomed")):
            return False
        server = app.host.server
        return server is None or not server._has_any_client()

    def tick(self):
        if self.busy or self.transfer or self.staged or not self._idle():
            return
        now = int(time.time())
        if not 0 < self.next_check - now <= _DAY:
            self._start(False)
        elif (self.current and self.current.available and not self.current.later
              and (self.offer is None or not self.offer.winfo_manager())):
            self._render()

    def manual(self):
        if not (self.app._exiting or self.busy or self.transfer or self.staged):
            self._start(True)

    def _start(self, manual):
        self.busy = True
        self.message = ""
        self._render()
        result = queue.SimpleQueue()
        threading.Thread(target=_worker, args=(result, manual), name="Windows-update", daemon=True).start()

        def finish():
            if self.app._exiting:
                return
            try:
                self.current = result.get_nowait()
            except queue.Empty:
                self.app.root.after(150, finish)
                return
            self.busy = False
            self.failed = self.current is None
            self.next_check = self.current.checked + _DAY if self.current else int(time.time()) + 3600
            self._render()

        self.app.root.after(100, finish)

    def defer(self):
        if self.current and self.current.available and not self.transfer and not self.staged:
            self.current = replace(self.current, later=True)
            self._render()
            threading.Thread(target=self.current.save, name="Windows-update-save", daemon=True).start()

    def require_confirmation(self):
        if self.transfer:
            self.confirm = True

    def download(self):
        if (self.app._exiting or self.busy or self.transfer or self.staged or not self.current
                or not self.current.available or edition() == "源码版"):
            return
        self.epoch = self.app.update_gate.epoch
        self.confirm = not self._idle()
        self.message = ""
        self._last_poll = None
        self.transfer = _Download(self.current.tag)
        threading.Thread(target=self.transfer.run, name="Windows-download", daemon=True).start()
        self._poll()

    def _poll(self):
        self.timer = None
        work = self.transfer
        if work:
            if not self._idle() or self.epoch != self.app.update_gate.epoch:
                self.confirm = True
            if work.done.is_set():
                self.transfer = None
                if work.cancel.is_set():
                    work.close()
                    self.message = "已取消下载"
                else:
                    self.staged = work.path
                    self.message = work.error
                    if self.staged and not self.confirm:
                        self._install(self.epoch)
                        return
        # An update can wait for hours. Repaint only when progress or availability changes.
        view = (self.transfer.progress if self.transfer else None, bool(self.staged), self.confirm, self._idle())
        if (not self.transfer and not self.staged) or view != self._last_poll:
            self._render()
        self._last_poll = view
        if self.transfer or self.staged:
            self.timer = self.app.root.after(150 if self.transfer else 500, self._poll)

    def _install(self, epoch):
        app = self.app
        if not self.staged or app._exiting:
            return
        if not self._idle() or not app.update_gate.reserve(epoch, app.host.server):
            self.confirm = True
            if self.timer is None:
                self._poll()
            return
        try:
            apply_update(self.staged)
        except Exception:
            app.update_gate.release()
            self.close()
            self.message = "无法启动更新，请重新下载。"
            self._render()
            return
        self.staged = None  # the helper now owns this file
        app._quit()

    def close(self):
        if self.timer is not None:
            self.app.root.after_cancel(self.timer)
            self.timer = None
        if self.transfer:
            self.transfer.close()
            self.transfer = None
        if self.staged:
            discard_update(self.staged)
            self.staged = None
