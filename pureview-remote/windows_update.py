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
import webbrowser

from paths import DATA_DIR
from version_info import FILE_VERSION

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


class WindowsUpdates:
    """Tk-thread state. Automatic prompts stay inline and never steal focus."""

    def __init__(self, app, footer):
        self.app, self.footer = app, footer
        self.offer = self.later = None
        self.current = None
        self.busy = self.failed = False
        self.next_check = 0
        self.row = None

    def about(self, body):
        import tkinter as tk
        from desktop_widgets import BLUE
        app = self.app
        self.row = tk.Frame(body, bg=body["bg"])
        self.row.pack(fill="x", pady=(app._px(14), 0))
        self.status = app._caption(self.row, "", anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        self.button = app._action(self.row, "检查更新", self.manual, fg=BLUE)
        self.button.pack(side="right")
        self.get = app._action(self.row, "下载 EXE", self.download, fill="#283b70", fg=BLUE)
        self._render()

    def _render(self):
        update = self.current
        if self.row is not None and self.row.winfo_exists():
            self.button.style(text="检查中…" if self.busy else "检查更新", enabled=not self.busy)
            self.get.pack_forget()
            text = "Windows 版本更新"
            if self.busy:
                text = "正在查询 GitHub…"
            elif self.failed:
                text = "暂时无法检查，请稍后重试"
            elif update and update.available:
                text = f"发现新版 {update.tag}"
                self.get.pack(side="right", padx=self.app._px(8))
            elif update:
                text = "已是最新 Windows 版"
            self.status.configure(text=text)

        if not update or not update.available or update.later or self.failed or self.busy:
            if self.offer is not None:
                self.later.pack_forget()
                self.offer.pack_forget()
        elif self._idle():
            if self.offer is None:
                from desktop_widgets import BLUE, SECONDARY
                self.offer = self.app._action(self.footer, "", self.download, fill="#283b70", fg=BLUE,
                                              symbol="arrow", pixels=28, padx=9)
                self.later = self.app._action(self.footer, "稍后", self.defer, fg=SECONDARY,
                                              fill=self.footer["bg"], pixels=28, padx=6)
            self.offer.style(text=f"下载新版 {update.tag}")
            self.later.pack(side="right", padx=self.app._px(5))
            self.offer.pack(side="right", padx=(self.app._px(8), 0))

    def _idle(self):
        app = self.app
        if (app._exiting or app.client_tunnel is not None or app._approval_window is not None
                or app._devices().connecting or app.root.state() not in ("normal", "zoomed")):
            return False
        server = app.host.server
        return server is None or not server._has_any_client()

    def tick(self):
        if self.busy or not self._idle():
            return
        now = int(time.time())
        if not 0 < self.next_check - now <= _DAY:
            self._start(False)
        elif (self.current and self.current.available and not self.current.later
              and (self.offer is None or not self.offer.winfo_manager())):
            self._render()

    def manual(self):
        if not self.app._exiting and not self.busy:
            self._start(True)

    def _start(self, manual):
        self.busy = True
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
        if self.current and self.current.available:
            self.current = replace(self.current, later=True)
            self._render()
            threading.Thread(target=self.current.save, name="Windows-update-save", daemon=True).start()

    def download(self):
        if self.current and self.current.available:
            try:
                if webbrowser.open(download_url(self.current.tag)):
                    return
            except (OSError, webbrowser.Error):
                pass
            self.app._log_from_thread("无法打开浏览器，请在 GitHub Releases 下载 Windows 版。")
