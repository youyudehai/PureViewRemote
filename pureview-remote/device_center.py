"""Independent account and shared-key device lists for the Windows launcher."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog
import webbrowser

import account_host
import account_quick
from appearance import apply_theme, color
from cloud_directory import new_key
from cloud_errors import UserSyncError
from cloud_sync import ACCOUNT_MODES, KEY_MODES, Snapshot, SyncService, retry_delay
from desktop_widgets import BG, BLUE, CARD, FIELD, INK, LINE, PRIMARY, SECONDARY, SOFT, Surface, device_icon, icon
from device_presence import Presence
from pairing import format_device_id
from version_info import MICROSOFT_CLIENT_ID, PRODUCT_NAME, VERSION

_HELP = "https://github.com/youyudehai/PureViewRemote/blob/main/pureview-remote/ONEDRIVE.md"
_WARN = "#eab963"
_OK = "#59dcb1"
_PRESENCE = {"online": ("●  在线", _OK), "offline": ("○  离线", SECONDARY),
             "unknown": ("○  未知", SECONDARY)}
_ACCOUNT_NOTICE = ("被控服务运行时，登录同一微软账号的其他设备可直接控制本机。\n"
                   "首次验证后自动信任，可在「长期授权」撤销。暂停服务或退出账号即可停止。")
_CONNECT_STAGES = {
    "quick": "正在连接信任设备",
    "previous": "等待上次请求结束",
    "directory": "1/5  核对设备与账号",
    "verify": "2/5  核验许可文件",
    "send": "3/5  发送连接请求",
    "wait": "4/5  等待被控端响应",
    "confirm": "5/5  确认被控端响应",
}


def _account_request(gate, service, did, cancel, progress, *, verify=False):
    if cancel.is_set():
        return None
    login = service.graph_login
    if login and not verify:
        cached = account_quick.resume(service, login, did)
        if cached:
            progress("quick")
            return cached
    # A cancelled worker may still be finishing an HTTP PUT. Serialize
    # retries without blocking Tk or queueing already-cancelled attempts.
    if not gate.acquire(blocking=False):
        progress("previous")
        while not gate.acquire(timeout=0.1):
            if cancel.is_set():
                return None
    try:
        if not cancel.is_set():
            connection = account_host.connect(service, did, cancel, progress=progress)
            if not cancel.is_set():
                return account_quick.prepare(service, login, connection)
    finally:
        gate.release()


def _perform(result, operation):
    # Worker never touches Tk, never returns tracebacks or raw provider messages.
    try:
        result.put((operation(), None))
    except UserSyncError as error:
        result.put((None, UserSyncError(str(error), retryable=error.retryable, retry_after=error.retry_after)))
    except Exception:
        result.put((None, UserSyncError("无法完成同步，请检查 OneDrive 和本机存储后重试。", retryable=True)))


class DeviceCenter:
    def __init__(self, app):
        self.app, self.root, self.p = app, app.root, app._px
        self.action, self.caption = app._action, app._caption
        self.did = app.config.device_id
        self.service = SyncService(self.did)
        self.monitor = account_host.Monitor(app)
        self._presence = Presence()
        self._presence_timer = None
        self._presence_labels = {}
        self._statuses = {}
        self._last_server = None
        self._monitor_warning = ""
        self.connecting = None
        self._account_gate = threading.Lock()
        self._refreshing = False
        self.state = Snapshot()
        self.window = self.timer = self.poll = None
        self.busy = self.stopped = self.started = False
        self.error = self.progress = ""
        self.failures = self.page = 0
        self.roots = None
        self.mode, self.create = "account_graph", True
        self.location = tk.StringVar(self.root)
        self.shared_dir = tk.StringVar(self.root)
        self.app_id = tk.StringVar(self.root, value=MICROSOFT_CLIENT_ID)
        self.legacy_id = tk.StringVar(self.root)
        self.advanced = False
        self.label = tk.StringVar(self.root, value=(os.environ.get("COMPUTERNAME") or "我的电脑")[:32])
        self.secret = tk.StringVar(self.root)
        self.search = tk.StringVar(self.root)

    def start(self):
        if not self.started:
            self.started = True
            self._run("load", self.service.load, "正在读取本机列表…")

    def stop(self):
        self.stopped = True
        self._profile(clear=True)
        self.monitor.update()
        self._presence.update()
        if self.connecting:
            self.connecting[1].set()
            self.connecting = None
        for timer in (self.poll, self.timer, self._presence_timer):
            if timer:
                self.root.after_cancel(timer)
        self.close()

    def device_status(self, did):
        return self._presence.status(did)

    def update_presence(self, *, refresh=False):
        if self.stopped:
            return
        running = self.app.host.running and self.app.host.server is not None
        if self.busy:
            self._presence.host_changed(running)
            self._refresh_presence()
            return
        enabled = self._presence.update(self.service, running, refresh=refresh)
        if not enabled and self._presence_timer:
            self.root.after_cancel(self._presence_timer)
            self._presence_timer = None
        self._refresh_presence()
        if getattr(self.app, "_preconnect", None):
            self.app._preconnect.update()
        if enabled and not self._presence_timer:
            self._presence_timer = self.root.after(2000, self._tick_presence)

    def _tick_presence(self):
        self._presence_timer = None
        if not self.stopped and self.state.uses_account:
            self._refresh_presence()
            if getattr(self.app, "_preconnect", None):
                self.app._preconnect.update()
            self._presence_timer = self.root.after(2000, self._tick_presence)

    def _refresh_presence(self):
        states = {did: self.device_status(did) for did in self.state.items} if self.state.uses_account else {}
        if states == self._statuses:
            return
        self._statuses = states
        for did, label in self._presence_labels.items():
            text, fg = _PRESENCE[states.get(did, "unknown")]
            label.configure(text=text, fg=color(self.root, fg))
        self.app._refresh_device_status()

    def host_changed(self):
        """Tk also receives periodic network reports for a running server."""
        if self.stopped:
            return
        server = self.app.host.server if self.app.host.running else None
        if server is None or server is not self._last_server:
            self._last_server = server
            if server is None:
                self.monitor.update()
            elif not self.busy:
                # Pending profile operations refresh the monitor on completion.
                # Never restart account access while signing out.
                self.monitor.update(self.service)
        if self._monitor_warning != self.monitor.warning:
            self._status()

    def _run(self, job, operation, progress, *, stages=None):
        if self.stopped or self.busy:
            return
        if job in ("switch", "unlink"):
            self._profile(clear=True)
        if job in ("switch", "unlink", "setup", "edit") and getattr(self.app, "_preconnect", None):
            self.app._preconnect.clear()
        if self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None
        self._refreshing = job == "refresh"
        self.busy, self.progress, self.error = True, progress, ""
        attempt = self.connecting if stages is not None else None
        stage, since = "directory", time.monotonic()
        if attempt is not None:
            self.app._account_progress(progress)
        self._status()
        result = queue.SimpleQueue()
        origin = self.window
        threading.Thread(target=_perform, args=(result, operation), name="Directory-" + job, daemon=True).start()

        def finish():
            nonlocal stage, since
            # An old worker may finish after cancellation and a retry to the
            # very same device. Do not even clear the newer attempt's timer.
            if self.stopped or (attempt is not None and self.connecting is not attempt):
                return
            self.poll = None
            try:
                value, error = result.get_nowait()
            except queue.Empty:
                if attempt is not None:
                    now = time.monotonic()
                    while True:
                        try:
                            event = stages.get_nowait()
                        except queue.Empty:
                            break
                        # Only fixed phase identifiers cross the UI boundary.
                        if type(event) is str and event in _CONNECT_STAGES and event != stage:
                            stage, since = event, now
                    message = f"{_CONNECT_STAGES[stage]} · {int(now - since)} 秒"
                    if self.progress != message:
                        self.progress = message
                        self.app._account_progress(message)
                        if self.window:
                            self.note.configure(text=message)
                self.poll = self.root.after(90, finish)
                return
            self.busy = self._refreshing = False
            previous = self.state
            self.state = self.service.state
            active = getattr(self.app, "_account_session", None)
            if active and (active[0] != self.service.graph_login or active[1] not in self.state.items):
                self.app._disconnect_client()
            self._profile(refresh=job in ("setup", "refresh", "migrate", "transfer"))
            self.monitor.update(self.service)
            self.update_presence()
            if previous.items != self.state.items or previous.mode != self.state.mode:
                self.app._refresh_recent_list()
            self.progress, self.error = "", str(error) if error else ""
            if attempt is not None and self.connecting is attempt:
                self._complete_connection(value, error)
            if job == "preview_transfer" and not error:
                if origin and origin is self.window and self._confirm_transfer(value):
                    self._run("transfer", partial(self.service.transfer_folder, value), "正在合并设备列表…")
                    return
                self.progress = "未迁移，仍使用本机 OneDrive 目录。"
            if job == "transfer" and not error:
                self.progress = "已切换到应用专属目录。需要配对文件时，请在对应电脑上点「同步手机配对」。"
            if job == "mobile" and not error:
                self.progress = ("手机配对文件已写入，请等待 Windows OneDrive 上传完成。"
                                 if self.state.mode == "account_folder" else "手机配对信息已同步到 OneDrive 应用文件夹。")
            if job == "roots":
                self.roots = value or []
                self.location.set(self.roots[0] if self.roots else "")
            if job in ("setup", "unlink", "switch", "migrate", "transfer") and (self.state.mode or not error):
                self.secret.set("")
                self.search.set("")
                self.page = 0
                self.roots = None
                if not self.state.mode:
                    self.shared_dir.set("")
                    self.location.set("")
                    self._reset_client()
                    self.mode = "shared" if job == "switch" and previous.uses_account else "account_graph"
                    self.create = True
            if (job == "refresh" and self.window and self.state.mode
                    and replace(previous, checked=self.state.checked) == self.state):
                self._checked_label.configure(text=self._checked_text())
                self._status()
            else:
                self._render()
            if job == "load" and self.state.mode:
                self.refresh(automatic=True)
            elif self.state.mode:
                delay = retry_delay(self.failures, error)
                if job in ("mobile", "preview_transfer", "transfer", "account_connect") and not delay:
                    delay = 180  # Only refresh the directory. Never retry a manual publication.
                self.failures = self.failures + 1 if error else 0
                if delay:
                    self.timer = self.root.after(min(delay, 86400) * 1000, partial(self.refresh, automatic=True))
            elif self.window and not self.state.recovery and self.roots is None and self.mode == "account_folder":
                self._discover()

        self.poll = self.root.after(40, finish)

    def _profile(self, *, clear=False, refresh=False):
        profile = getattr(self.app, "profile", None)
        if profile is not None:
            session = self.service if not clear and self.state.mode == "account_graph" else None
            profile.session(session, refresh=refresh)

    def refresh(self, sign_in=False, *, automatic=False):
        if not automatic:
            self.update_presence(refresh=True)
        self._run("refresh", partial(self.service.refresh, sign_in=sign_in),
                  "请在浏览器中登录原 Microsoft 账户…" if sign_in else "正在检查设备列表…")

    def _mobile(self):
        if self.busy or not self.state.uses_account or self.did not in self.state.items:
            return
        confirmed = self.state
        if not messagebox.askyesno(
            "同步手机配对",
            "将本机设备码、虚拟地址、端口和 TLS 公钥指纹写入当前 OneDrive 账号目录。\n"
            "配对文件不含连接密码、授权码、配对令牌或组网密钥。\n\n"
            "有目录读取权限的人可以查看这些信息，有写入权限的人可以替换文件。"
            "请勿共享此目录。断开同步不会删除配对文件。\n\n"
            "现在写入或更新本机配对文件吗？",
            parent=self.window, default="no",
        ):
            return
        if self.busy or self.state != confirmed:
            messagebox.showinfo("请重新核对", "账号列表已刷新，请核对后重新确认。", parent=self.window)
            return

        def publish():
            from mobile_pairing import MobileRecord

            host = self.app.host
            server = host.server
            if server is None or not host.running:
                raise UserSyncError("请先启动本机被控服务。")
            running = server.easytier.get_status().running
            if host.server is not server or not host.running:
                raise UserSyncError("被控服务正在重启，请稍后重试。")
            self.service.publish_mobile(MobileRecord.from_host(self.app.config, running=running))

        self._run("mobile", publish, "正在核对本机组网和账号列表…")

    def _discover(self):
        self._run("roots", self.service.roots, "正在查找此电脑上的 OneDrive 文件夹…")

    def _confirm_transfer(self, preview):
        window = self.window
        approved = messagebox.askyesno(
            "确认目标微软账号",
            f"原目录  {preview.source.account}\n目标账号  {preview.account}\n\n"
            f"将当前列表中的 {len(preview.additions)} 台电脑的设备码和名称补充到应用专属目录，"
            "保留目标中已有的名称和删除记录。请确认这是你自己的账号。\n\n"
            "不会上传连接密码、授权码或手机配对文件。原目录保留，本机此后使用新目录。\n\n"
            f"{_ACCOUNT_NOTICE}继续吗？",
            parent=window, default="no",
        )
        return approved and self.window is window and not self.busy and not self.stopped

    def _status(self):
        profile = getattr(self.app, "profile", None)
        if profile is not None:
            profile.refresh()
        active = bool(self.state.mode)
        source = ("账号同步" if self.state.uses_account else "密钥同步" if active else "设备同步")
        self._monitor_warning = self.monitor.warning
        warning = self.error or self._monitor_warning
        status = ("检查中" if self.busy else "需处理" if warning else
                  "目录已读取" if self.state.mode in ("folder", "account_folder", "shared")
                  else "已同步" if active else "未启用")
        fg = _WARN if warning else BLUE if self.busy else _OK if active else SECONDARY
        self.app.btn_sync.style(text=source + "  ·  " + status, fg=fg)
        self.app.btn_devices.style(text=f"我的设备  {len(self.state.items)}" if active else "我的设备")
        if not self.window:
            return
        note = self.progress or warning
        if not note:
            if not active and self.mode == "account_graph":
                note = "同账号连接会在 OneDrive 写入临时验证请求。连接密码和授权码不上传。"
            elif not active:
                note = "设备列表仅含设备码和名称。连接密码和授权码保留在本机。"
            elif self.state.mode == "shared":
                note = "密钥保护设备列表。文件传输由所选的共享文件夹或同步工具负责。"
            elif self.state.mode in ("folder", "account_folder"):
                note = "上传和下载进度请查看 Windows 托盘中的 OneDrive。"
            else:
                note = "在线状态来自最近的服务心跳。旧版或暂时无法读取时显示未知。"
        self.note.configure(text=note, fg=color(self.root, _WARN if warning else SECONDARY))
        for button in self.controls:
            button.style(enabled=not self.busy)
        for widget in self.edits:
            widget.configure(state="disabled" if self.busy else "normal")

    def close(self):
        self._presence_labels.clear()
        self._checked_label = None
        if self.window:
            self.window.destroy()
            self.window = None
        self.secret.set("")
        self._reset_client()
        self.search.set("")
        self.page = 0

    def show(self):
        if self.window:
            self.window.deiconify()
            self.window.lift()
            return
        p = self.p
        win = self.window = tk.Toplevel(self.root, bg=BG)
        win.title("我的设备  ·  PureView Remote")
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda e: self.close())
        w, h = min(p(684), win.winfo_screenwidth() - 32), min(p(684), win.winfo_screenheight() - 82)
        x = max(0, min(self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2, win.winfo_screenwidth() - w))
        y = max(0, min(self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2, win.winfo_screenheight() - h - 70))
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.minsize(min(p(576), w), min(p(425), h))
        header = tk.Frame(win, bg=BG)
        header.pack(fill="x", padx=p(24), pady=(p(19), p(14)))
        icon(header, "cloud", size=28).pack(side="left", padx=(0, p(10)))
        self.caption(header, "我的设备", size=16, bold=True, fg=INK).pack(side="left")
        self.action(header, "使用指南", lambda: webbrowser.open(_HELP), fg=BLUE).pack(side="right")
        footer = tk.Frame(win, bg=BG)
        footer.pack(side="bottom", fill="x", padx=p(23), pady=p(12))
        self.action(footer, "返回主窗口", self.close, pixels=34).pack(side="right")
        self.note = self.caption(footer, "", justify="left", anchor="w", wraplength=max(p(250), w - p(175)))
        self.note.pack(side="left", fill="x", expand=True, padx=(0, p(9)))
        # Keep actions reachable even when display scaling leaves little vertical space.
        view = tk.Canvas(win, bd=0, highlightthickness=0, bg=BG)
        view.pack(fill="both", expand=True, padx=p(20))
        bar = tk.Scrollbar(win, command=view.yview, width=p(10), bd=0, highlightthickness=0)
        view.configure(yscrollcommand=bar.set)
        self.body = tk.Frame(view, bg=BG)
        content = view.create_window(0, 0, window=self.body, anchor="nw")

        def layout(event=None):
            view.itemconfigure(content, width=view.winfo_width())
            bh = self.body.winfo_reqheight()
            view.configure(scrollregion=(0, 0, view.winfo_width(), bh))
            if bh > view.winfo_height():
                bar.place(in_=view, relx=1, x=p(3), y=0, relheight=1)
            else:
                bar.place_forget()
                view.yview_moveto(0)

        self.body.bind("<Configure>", layout)
        view.bind("<Configure>", layout)
        win.bind("<MouseWheel>", lambda e: view.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self._render()
        if not self.started:
            self.start()
        elif not self.state.mode and not self.state.recovery and self.mode == "account_folder":
            self._discover()

    def _render(self):
        if not self.window:
            self._status()
            return
        self._presence_labels.clear()
        for child in self.body.winfo_children():
            child.destroy()
        self.controls, self.edits = [], []
        if self.state.recovery:
            pane = self._panel()
            self.app._section(pane, "shield", "无法解锁本机资料")
            self._button(pane, "断开本机同步", self._unlink).pack(anchor="w", pady=self.p(16))
        elif self.state.mode:
            self._list()
        else:
            self._setup()
        self._status()
        apply_theme(self.window, self.app._theme)

    def _button(self, parent, text, fn, **kw):
        button = self.action(parent, text, fn, **kw)
        self.controls.append(button)
        return button

    def _panel(self):
        s = Surface(self.body)
        s.pack(fill="x", padx=self.p(2), pady=(0, self.p(10)))
        pad = tk.Frame(s, bg=CARD)
        pad.pack(fill="x", padx=self.p(21), pady=self.p(18))
        return pad

    def _input(self, parent, var, *, secret=False):
        field = self.app._entry(parent, var, secret=secret)
        field.configure(font=("Microsoft YaHei UI", 10))
        self.edits.append(field)
        return field

    def _tabs(self, parent, options, selected, fn):
        row = Surface(parent, fill=FIELD, edge=None, radius=9)
        row.pack(fill="x", pady=(self.p(11), self.p(9)))
        for value, label in options:
            active = value == selected
            self._button(row, label, partial(fn, value), pixels=33, fill="#2a3e65" if active else FIELD,
                         fg=BLUE if active else SECONDARY, bold=active).pack(
                             side="left", fill="x", expand=True, padx=self.p(3), pady=self.p(3))

    def _reset_client(self):
        self.app_id.set(MICROSOFT_CLIENT_ID)
        self.legacy_id.set("")
        self.advanced = False

    def _toggle_client(self):
        if self.advanced:
            self._reset_client()
        else:
            self.advanced = True
        self.error = ""
        self._render()

    def _mode(self, value):
        if self.mode != value:
            self.secret.set("")
        self.mode = value
        self.error = ""
        self._render()
        if value == "account_folder":
            self._discover()

    def _switch(self, create):
        self.create, self.error = create, ""
        self.secret.set("")
        self._render()

    def _select_directory(self):
        dest = filedialog.askdirectory(parent=self.window, title="选择双方能读写的共享或同步目录", mustexist=True)
        if dest:
            self.shared_dir.set(os.path.normpath(dest))
            self.error = ""
            self._render()

    def _setup(self):
        p = self.p
        account = self.mode in ACCOUNT_MODES
        shared = self.mode == "shared"
        first = self._panel()
        self.app._section(first, "cloud", "选择同步方式")
        self._tabs(first, ((self.mode if account else "account_graph", "账号同步  ·  免密钥"),
                           ("shared", "密钥同步  ·  免登录")), self.mode, self._mode)
        if account:
            sources = tk.Frame(first, bg=CARD)
            sources.pack(fill="x", pady=(0, p(6)))
            sources.columnconfigure((0, 1), weight=1, uniform="source")
            for index, (value, title, symbol) in enumerate((
                ("account_graph", "登录微软账号", "cloud"), ("account_folder", "本机 OneDrive 目录", "screen"),
            )):
                selected = self.mode == value
                self._button(sources, title, partial(self._mode, value), symbol=symbol, pixels=36, bold=True,
                             fg=BLUE if selected else INK, fill="#283b70" if selected else SOFT).grid(
                                 row=0, column=index, sticky="ew", padx=p(3))
            self.caption(first, "两个入口使用独立目录。各设备请选择相同入口，并使用同一个账号。",
                         justify="left", wraplength=p(480)).pack(anchor="w", pady=(p(1), p(5)))
        row = tk.Frame(first, bg=CARD)
        row.pack(fill="x")
        if self.mode == "account_folder":
            self.caption(row, "使用 Windows 已登录的 OneDrive，无需客户端 ID。",
                         fg=INK).pack(side="left")
            self._button(row, "重新检测", self._discover, fg=BLUE, fill=CARD, pixels=28,
                         symbol="history").pack(side="right")
            if self.roots:
                if len(self.roots) > 1:
                    menu = tk.OptionMenu(first, self.location, *self.roots)
                    menu.configure(bg=SOFT, fg=INK, activebackground=SOFT, highlightthickness=0, bd=0, anchor="w")
                    menu["menu"].configure(bg=CARD, fg=INK)
                    menu.pack(fill="x", pady=p(4))
                    self.edits.append(menu)
                else:
                    self.caption(first, self.location.get(), fg=BLUE, wraplength=p(507),
                                 justify="left").pack(anchor="w", pady=p(5))
            else:
                hint = "请先在 Windows 登录 OneDrive，再点「重新检测」。" if self.roots == [] else "正在检测文件夹…"
                self.caption(first, hint, fg=_WARN, wraplength=p(480),
                             justify="left").pack(anchor="w", pady=(p(2), 0))
        elif shared:
            self.caption(row, "共享文件夹或同步目录", size=10, fg=INK, bold=True).pack(side="left")
            self._button(row, "选择目录", self._select_directory, fg=BLUE, pixels=30).pack(side="right")
            self.caption(first, self.shared_dir.get() or "尚未选择目录", fg=BLUE, justify="left",
                         wraplength=p(507)).pack(anchor="w", pady=p(6))
            self.caption(first, "两端须能读写同一份目录。无需 OneDrive，密钥仅用于加密和解密。", justify="left",
                         wraplength=p(507)).pack(anchor="w")
        elif account:
            self.caption(row, "个人微软账号  ·  应用专属目录", fg=INK, bold=True, size=10).pack(side="left")
            self._button(row, "恢复默认配置" if self.advanced else "高级设置", self._toggle_client,
                         pixels=28, fg=BLUE, fill=CARD).pack(side="right")
            if self.advanced:
                self.caption(first, "自定义公开客户端 ID  ·  请勿填写密码或密钥").pack(anchor="w", pady=p(5))
                self._input(first, self.app_id)
                self._button(first, "恢复 v1.6 应用内列表", lambda: self._mode("graph"), fg=BLUE,
                             pixels=26, fill=CARD).pack(anchor="w", pady=(p(4), 0))
            else:
                self.caption(first, "在浏览器中完成微软验证。手机登录同一账号后选择「应用专属目录」。",
                             wraplength=p(480), justify="left").pack(anchor="w", pady=(p(4), 0))
        else:
            self.caption(row, "恢复 v1.6 应用内列表", fg=INK, bold=True, size=10).pack(side="left")
            self._button(row, "返回微软登录", lambda: self._mode("account_graph"),
                         fg=BLUE, pixels=28, fill=CARD).pack(side="right")
            self.caption(first, "请填写原应用程序（客户端）ID", justify="left").pack(anchor="w", pady=p(5))
            self._input(first, self.legacy_id)
            self.action(first, "如何注册", lambda: webbrowser.open(_HELP + "#client-id"),
                        pixels=26, fg=BLUE, fill=CARD).pack(anchor="w")

        second = self._panel()
        self.app._section(second, "screen" if account else "shield", "添加这台电脑" if account else "加密设备列表")
        if shared:
            self._tabs(second, ((True, "创建新列表"), (False, "加入已有列表")), self.create, self._switch)
        self.caption(second, "本机名称  ·  其他设备将看到这个名称").pack(anchor="w", pady=(p(9), p(5)))
        self._input(second, self.label)
        if account:
            self.caption(second, "设备码和名称以明文保存在 OneDrive，由账号和目录权限保护。请勿共享该目录。",
                         wraplength=p(505), justify="left").pack(anchor="w", pady=(p(10), 0))
            hint = (_ACCOUNT_NOTICE if self.mode == "account_graph"
                    else "本机 OneDrive 目录仅同步设备列表，连接时请使用连接密码或授权码。")
            self.caption(second, hint, fg=BLUE, wraplength=p(510), justify="left").pack(anchor="w", pady=(p(8), 0))
            text = "启用账号同步" if self.mode == "account_folder" else "登录微软账号并同步"
        elif shared and self.create:
            self.caption(second, "第一台电脑创建列表后，请保存同步密钥。").pack(anchor="w", pady=(p(10), 0))
            text = "创建列表并添加本机"
        else:
            self.caption(second, "同步密钥  ·  请输入已有加密列表的密钥").pack(anchor="w", pady=(p(9), p(5)))
            self._input(second, self.secret, secret=True)
            text = "加入列表并添加本机" if shared else "登录原账号并恢复旧列表"
        self.submit = self._button(second, text, self._submit, fill=PRIMARY, hover="#6579ff", fg="#fefeff",
                                   pixels=42, bold=True, size=10, symbol="arrow")
        self.submit.pack(fill="x", pady=(p(14), 0))

    def _submit(self):
        if self.mode == "account_folder":
            dest = self.location.get()
            missing, progress = "请先在 Windows 登录 OneDrive 并重新检测。", "正在读取 OneDrive 文件夹…"
        elif self.mode == "shared":
            dest = self.shared_dir.get()
            missing, progress = "请选择双方都能读写的目录。", "正在检查共享目录…"
        else:
            dest = (self.app_id if self.mode == "account_graph" else self.legacy_id).get().strip()
            missing, progress = "请先填写公开的应用程序（客户端）ID。", "请在系统浏览器中登录个人 Microsoft 账号…"
        if not dest:
            self.error = missing
            self._status()
            return
        label = self.label.get().strip()
        if self.mode in ACCOUNT_MODES:
            operation = partial(self.service.setup_account, self.mode, dest, label)
        else:
            create = self.mode == "shared" and self.create
            operation = partial(self.service.setup, self.mode, dest, new_key() if create else self.secret.get(),
                                label, create)
        self._run("setup", operation, progress)

    def _checked_text(self):
        state = self.state
        checked = time.strftime("%m-%d %H:%M", time.localtime(state.checked)) if state.checked else "尚未完成"
        what = "应用内 OneDrive" if state.mode in ("graph", "account_graph") else (
            "共享目录" if state.mode == "shared" else "Windows OneDrive")
        return f"{what}    ·    {state.account}    ·    检查于 {checked}"

    def _list(self):
        p, state = self.p, self.state
        top = self._panel()
        heading = "账号同步" if state.uses_account else "密钥同步" + ("  ·  v1.6" if state.legacy else "")
        title = self.app._section(top, "cloud" if state.uses_account else "shield", heading)
        self._button(title, "刷新", self.refresh, symbol="history", fg=BLUE).pack(side="right")
        if state.mode in ("graph", "account_graph"):
            self._button(title, "重新登录", lambda: self.refresh(True), fg=BLUE, fill=CARD).pack(side="right", padx=p(7))
        if state.uses_account and self.did in state.items:
            self._button(title, "同步手机配对", self._mobile, symbol="qr", fg=BLUE,
                         fill="#283b70").pack(side="right", padx=p(7))
        self._checked_label = self.caption(top, self._checked_text(), wraplength=p(512), justify="left")
        self._checked_label.pack(anchor="w", pady=(p(5), p(12)))
        actions = tk.Frame(top, bg=CARD)
        actions.pack(fill="x")
        if state.uses_account:
            if self.app.config.password_active:
                self.caption(actions, "本机已设置连接密码", fg=_OK).pack(side="left", pady=p(6))
            else:
                self.action(actions, "设置连接密码", self._password, symbol="shield", fg=BLUE).pack(side="left")
        else:
            self._button(actions, "查看同步密钥", self._show_key, symbol="shield", fg=BLUE).pack(side="left")
        if state.mode == "account_graph":
            notice = (_ACCOUNT_NOTICE if self.did in state.items else
                      "本机未加入列表。添加后，服务运行时同一微软账号的其他设备可直接控制本机。")
            self.caption(top, notice, size=9, fg=BLUE, wraplength=p(505),
                         justify="left").pack(anchor="w", pady=(p(8), 0))
        unlink = "退出账号" if state.mode == "account_graph" else "断开同步"
        self._button(actions, unlink, self._unlink, fill=CARD, fg=SECONDARY).pack(side="right")
        self._button(actions, "切换同步方式", lambda: self._unlink(switch=True),
                     fill=CARD, fg=BLUE).pack(side="right")
        if state.mode == "account_folder":
            self._button(top, "迁移到微软登录", lambda: self._run(
                "preview_transfer", self.service.preview_folder_transfer, "请在浏览器中选择目标个人微软账号…"
            ), symbol="cloud", fg=BLUE, fill=SOFT).pack(anchor="w", pady=(p(8), 0))
        if state.legacy:
            self._button(actions, "转为账号同步", self._migrate, fg=BLUE).pack(side="left", padx=p(7))
        if self.did not in state.items:
            self._button(top, "添加本机", lambda: self._rename(self.did), fill=PRIMARY, hover="#6579ff",
                         fg="#fefeff").pack(anchor="w", pady=(p(9), 0))
        elif list(state.items) == [self.did]:
            hint = ("其他电脑选择同一 OneDrive 账号和入口，启用账号同步即可看到本机。"
                    if state.uses_account else "其他电脑选择相同的同步目录和「加入已有列表」，输入本机的同步密钥。")
            self.caption(top, hint, fg=BLUE, wraplength=p(500), justify="left").pack(anchor="w", pady=(p(12), 0))

        head = tk.Frame(self.body, bg=BG)
        head.pack(fill="x", padx=p(6), pady=(p(4), p(10)))
        self.caption(head, f"全部设备  {len(state.items)}", size=11, bold=True, fg=INK).pack(side="left")
        hint = "约每分钟刷新在线状态" if state.uses_account else "列表不代表实时在线"
        self.caption(head, hint, size=8).pack(side="left", padx=p(12))
        entry = tk.Entry(head, textvariable=self.search, width=16, font=("Microsoft YaHei UI", 10),
                         bg=FIELD, bd=0, relief="flat", highlightthickness=1, fg=INK, insertbackground=BLUE,
                         highlightcolor=BLUE, highlightbackground=LINE)
        entry.pack(side="right", ipady=p(6), ipadx=p(7))
        entry.bind("<KeyRelease>", lambda e: self._rows(0))
        entry.bind("<<Paste>>", lambda e: self.window.after_idle(self._filter))
        self.caption(head, "搜索").pack(side="right", padx=p(8))
        self.rows = tk.Frame(self.body, bg=BG)
        self.rows.pack(fill="x", padx=p(2))
        self.row_buttons = []
        self._rows(self.page)

    def _filter(self):
        if self.window and self.state.mode:
            self._rows(0)

    def _rows(self, page):
        self._presence_labels.clear()
        for widget in self.rows.winfo_children():
            widget.destroy()
        for button in self.row_buttons:
            self.controls.remove(button)
        self.row_buttons = []
        query = self.search.get().strip().casefold()
        items = [(d, n) for d, n in self.state.items.items() if query in n.casefold() or
                 query.replace(" ", "") in d.casefold()]
        items.sort(key=lambda pair: (pair[0] != self.did, pair[1].casefold(), pair[0]))
        p = self.p
        self.page = min(max(page, 0), max(0, (len(items) - 1) // 4))
        if not items:
            msg = "没有匹配的设备" if query else "列表为空。点击「添加本机」即可在其他电脑上看到这台设备。"
            self.caption(self.rows, msg).pack(pady=p(38))
        for did, name in items[self.page * 4:self.page * 4 + 4]:
            row = Surface(self.rows, radius=13)
            row.pack(fill="x", pady=(0, p(7)))
            device_icon(row, did, size=34).pack(side="left", padx=(p(13), p(10)))
            remove = self._button(row, "", partial(self._remove, did), symbol="trash", padx=8,
                                  fill=CARD, fg=SECONDARY)
            remove.pack(side="right", padx=(0, p(10)))
            rename = self._button(row, "重命名", partial(self._rename, did), padx=9, fill=CARD, fg=SECONDARY)
            rename.pack(side="right", padx=p(3))
            self.row_buttons.extend([remove, rename])
            local = did == self.did
            if local:
                self.caption(row, "本机", fg=_OK, bold=True).pack(side="right", padx=p(24))
            elif self.state.mode == "account_graph":
                self.connection_buttons(row, did)
            else:
                self.action(row, "连接", partial(self._connect, did), symbol="arrow", fill="#283b70",
                            fg=BLUE, bold=True).pack(side="right", padx=p(3))
            labels = tk.Frame(row, bg=CARD)
            labels.pack(side="left", expand=True, fill="x", pady=p(9))
            self.caption(labels, name, size=11, bold=True, fg=INK, anchor="w", width=1).pack(fill="x")
            hint = ""
            if not local and self.state.mode != "account_graph":
                saved = self._recent(did).get("protected_credential")
                hint = "   ·   本机已保存凭据" if saved else "   ·   连接时验证"
            line = tk.Frame(labels, bg=CARD)
            line.pack(fill="x", pady=(p(3), 0))
            if self.state.uses_account:
                text, fg = _PRESENCE[self.device_status(did)]
                badge = self.caption(line, text, size=9, fg=fg)
                badge.pack(side="left", padx=(0, p(9)))
                self._presence_labels[did] = badge
            self.caption(line, format_device_id(did) + hint, anchor="w").pack(side="left")
        if len(items) > 4:
            nav = tk.Frame(self.rows, bg=BG)
            nav.pack(fill="x")
            back = self.action(nav, "上一页", lambda: self._rows(self.page - 1), pixels=28)
            back.pack(side="left")
            back.style(enabled=self.page > 0)
            forward = self.action(nav, "下一页", lambda: self._rows(self.page + 1), pixels=28)
            forward.pack(side="right")
            forward.style(enabled=self.page < (len(items) - 1) // 4)
            self.caption(nav, f"{self.page + 1} / {(len(items) + 3) // 4}").pack(pady=p(4))
        for button in self.row_buttons:
            button.style(enabled=not self.busy)
        apply_theme(self.rows, self.app._theme)

    def _recent(self, did):
        return next((row for row in self.app.config.recent_devices if row["device_id"] == did),
                    {"device_id": did, "method": "password"})

    def connection_buttons(self, row, did):
        """Same actions on the home tab and in the full Microsoft device list."""
        self.action(row, "同账号", partial(self.select_graph_method, did, "account"), symbol="arrow", fill="#283b70",
                    fg=BLUE, pixels=29, padx=8, bold=True).pack(side="right", padx=self.p(6))
        for mode, label in (("password", "连接密码"), ("code", "授权码")):
            self.action(row, label, partial(self.select_graph_method, did, mode), fill=row["bg"], fg=BLUE,
                        pixels=29, padx=6).pack(side="right")

    def select_graph_method(self, did, mode):
        if self.state.mode != "account_graph" or did == self.did or did not in self.state.items:
            return
        if mode == "account":
            self._connect(did)
            return
        if self.app.client_tunnel is not None:
            messagebox.showinfo("正在连接", "请先断开当前连接。", parent=self.window)
            return
        self.close()
        self.app._select_device_method(did, mode)

    def cancel_connection(self):
        if self.connecting:
            self.connecting[1].set()
            self.connecting = None
            # An in-flight Graph request may take seconds to unwind. Detach
            # this attempt now so a retry needn't wait for it.
            if self.poll and not self._refreshing:
                self.root.after_cancel(self.poll)
                self.poll = None
                self.busy = False
                self.progress = ""
                # Host startup or a presence refresh may have been deferred
                # while the directory was busy. The detached worker won't do it.
                self.monitor.update(self.service)
                self.update_presence()
                self._status()
                if self.state.mode and not self.stopped:
                    self.timer = self.root.after(180_000, partial(self.refresh, automatic=True))
            self.app._reset_client()
            self.app._account_status("已取消同账号连接。")

    def _connect(self, did, *, verify=False):
        if self.stopped or did == self.did or did not in self.state.items:
            return
        if self.app.client_tunnel is not None:
            messagebox.showinfo("正在连接", "请先断开当前连接。", parent=self.window)
            return
        if self.state.mode == "account_graph":
            if self.connecting:
                return
            if self.busy:
                # The periodic refresh can take several seconds at launch.
                # A local, already paired target need not wait for Graph.
                if self._refreshing and not verify and self.service.graph_login:
                    self._during_refresh(did)
                else:
                    self.app._account_status("正在刷新账号列表，请稍后点击连接。")
                return
            self.close()
            cancel = threading.Event()
            self.app._prepare_account(did)
            self.connecting = (did, cancel)
            stages = queue.SimpleQueue()
            self._run("account_connect", partial(_account_request, self._account_gate, self.service,
                                                  did, cancel, stages.put, verify=verify),
                      "正在核对设备与本机信任记录…" if not verify else "正在重新验证账号…", stages=stages)
            return
        self.close()
        self.app._on_recent_select(self._recent(did), connect=True)

    def retry_quick(self, attempt, message, *, rejected):
        if self.stopped or attempt.login != self.service.graph_login:
            return
        if rejected:
            def forget():
                try:
                    attempt.forget(self.service)
                except UserSyncError:
                    self.app._log_from_thread("未能清理已失效的快连记录。")
            threading.Thread(target=forget, name="Forget-Account", daemon=True).start()
        if (messagebox.askyesno("重新验证同账号", message + "\n\n要现在通过 OneDrive 重新验证吗？",
                                parent=self.root, default="no")
                and not self.stopped and self.service.graph_login == attempt.login):
            self._connect(attempt.connection.did, verify=True)

    def _during_refresh(self, did):
        self.close()
        self.app._prepare_account(did)
        attempt = self.connecting = (did, threading.Event())
        result = queue.SimpleQueue()
        lookup = partial(account_quick.resume, self.service, self.service.graph_login, did)
        threading.Thread(target=_perform, args=(result, lookup), name="Quick-Connect", daemon=True).start()

        def finish():
            if self.stopped or self.connecting is not attempt:
                return
            try:
                value, error = result.get_nowait()
            except queue.Empty:
                self.root.after(20, finish)
                return
            if not value and not error:
                if self._refreshing:
                    result.put((None, None))
                    self.root.after(100, finish)
                    return
                self.connecting = None
                self.app._reset_client()
                self._connect(did)
                return
            self._complete_connection(value, error)

        self.root.after(15, finish)

    def _complete_connection(self, result, error):
        did, cancel = self.connecting
        self.connecting = None
        self.app._reset_client()
        attempt = result if isinstance(result, account_quick.Attempt) else None
        if attempt:
            result = attempt.connection
        if cancel.is_set():
            self.app._account_status("已取消同账号连接。")
        elif error:
            self.app._account_status(f"{error} 可改选连接密码或授权码。")
        elif (self.state.mode != "account_graph" or did not in self.state.items
              or attempt and self.service.graph_login != attempt.login):
            self.app._account_status("账号或设备列表已更改，请重试。")
        elif result is None:
            self.app._account_status("请确认对方已更新、登录同一账号并运行被控服务。可改选连接密码或授权码。")
        elif result.did == did:
            self.app._start_tunnel(did, "", False, account=result, attempt=attempt)
            self.app._account_progress("正在验证信任设备…" if attempt and attempt.resume
                                       else "账号验证完成，正在建立连接…")
        else:
            self.app._account_status("设备码不匹配，请刷新同步设备后重试。")

    def _rename(self, did):
        old = self.state.items.get(did)
        name = simpledialog.askstring("重命名" if old else "添加本机", "设备名称（1 至 32 个字符）",
                                      parent=self.window, initialvalue=old or self.label.get())
        if name is not None and name.strip() != old:
            self._run("edit", partial(self.service.refresh, target=did, label=name.strip()), "正在保存设备名称…")

    def _remove(self, did):
        warning = "移除后无法再通过同账号连接这台设备。" if self.state.mode == "account_graph" else ""
        if messagebox.askyesno("从列表移除", f"要从所有同步列表移除「{self.state.items[did]}」吗？\n"
                              f"{warning}其他授权和最近记录保留。", parent=self.window):
            self._run("edit", partial(self.service.refresh, target=did, label=None), "正在移除设备…")

    def _password(self):
        self.close()
        self.app._set_password()

    def _migrate(self):
        if not self.state.legacy:
            return
        confirmed = self.state
        notice = _ACCOUNT_NOTICE + "\n\n" if confirmed.mode == "graph" else ""
        if messagebox.askyesno("转为账号同步",
                              f"将当前可见的 {len(self.state.items)} 台设备转入原 OneDrive 账号吗？\n"
                              f"{self.state.account}\n\n"
                              "设备名称和设备码将以明文保存在账号目录中，请确认目录未共享。不会转移连接密码或授权码。\n\n"
                              f"{notice}"
                              "已有的账号记录和移除标记会保留。原加密文件不变，请先备份原密钥。"
                              "切换后，本机将不再保存该密钥。", parent=self.window):
            if self.busy or self.state != confirmed:
                messagebox.showinfo("请重新核对", "设备列表刚刚刷新，请核对后重新确认。", parent=self.window)
                return
            self._run("migrate", self.service.migrate_account, "正在核对原列表并转入账号同步…")

    def _unlink(self, *, switch=False):
        graph = self.state.mode == "account_graph"
        title = "切换同步方式" if switch else "退出账号" if graph else "断开本机同步"
        warning = "" if self.state.uses_account else "若使用密钥，请先备份同步密钥。"
        impact = "本机同账号连接将断开，已保存的同账号信任将清除。" if graph else ""
        extra = "之后可重新选择同步方式。两份列表独立保存。" if switch else ""
        if messagebox.askyesno(title, warning + "确认清除本机同步资料、登录缓存和离线列表吗？\n"
                              f"{impact}原目录文件和其他授权保留。" + extra, parent=self.window):
            self.monitor.update()
            self._presence.update()
            self._refresh_presence()
            if getattr(self.app, "_account_session", None):
                self.app._disconnect_client()

            self._run("switch" if switch else "unlink", self.service.unlink, "正在清除本机同步资料…")

    def _show_key(self):
        if self.state.mode not in KEY_MODES:
            return
        p = self.p
        dialog = tk.Toplevel(self.window, bg=CARD)
        dialog.title("同步密钥")
        dialog.transient(self.window)
        dialog.resizable(False, False)
        self.caption(dialog, "在另一台电脑选择「加入已有列表」", size=12, fg=INK, bold=True).pack(
            anchor="w", padx=p(24), pady=(p(24), p(7)))
        self.caption(dialog, "密钥可解密设备列表，请私下传递并妥善保管。").pack(anchor="w", padx=p(24))
        view = tk.Entry(dialog, width=41, readonlybackground=FIELD, bg=FIELD, fg=BLUE,
                        font=("Consolas", 13, "bold"), relief="flat", bd=0, justify="center", exportselection=False)
        view.insert(0, self.service.key())
        view.configure(state="readonly")
        view.pack(padx=p(24), pady=p(18), ipady=p(10))
        self.caption(dialog, "如使用复制，请注意系统剪贴板历史及跨设备同步。").pack(anchor="w", padx=p(24))
        def copy():
            try:
                dialog.clipboard_clear()
                dialog.clipboard_append(view.get())
                copy_button.style(text="已复制")
            except tk.TclError:
                copy_button.style(text="请手动复制")

        copy_button = self.action(dialog, "复制密钥", copy, symbol="copy", fg=BLUE)
        copy_button.pack(side="left", padx=p(24), pady=p(18))
        self.action(dialog, "关闭", dialog.destroy).pack(side="right", padx=p(24), pady=p(18))
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        apply_theme(dialog, self.app._theme)
        view.configure(readonlybackground=color(dialog, FIELD))
        dialog.grab_set()
        timer = self.root.after(60000, dialog.destroy)
        dialog.bind("<Destroy>", lambda e: self.root.after_cancel(timer) if e.widget == dialog else None)

    def about(self):
        if getattr(self, "_about", None) is not None and self._about.winfo_exists():
            self._about.deiconify()
            self._about.lift()
            return
        p = self.p
        box = self._about = tk.Toplevel(self.root, bg=BG)
        box.title("关于与帮助")
        box.transient(self.root)
        box.resizable(False, False)
        pad = Surface(box)
        pad.pack(padx=p(18), pady=p(18))
        body = tk.Frame(pad, bg=CARD)
        body.pack(padx=p(24), pady=p(22))
        self.app._section(body, "screen", f"{PRODUCT_NAME}   v{VERSION}")
        if self.app._hardware:
            self.caption(body, self.app._hardware[0], fg=BLUE, wraplength=p(400), justify="left").pack(
                anchor="w", pady=(p(11), 0))
        self.app._updates.about(body)
        close_action = "收至托盘" if self.app.tray.available else "最小化"
        for line in ("远程窗口按 F8 调整画质、HDR 和连接线路。",
                     f"主窗口点 × 可{close_action}。关闭远程画面会结束当前连接。",
                     "同一微软账号可直接连接，也可使用连接密码或授权码。"):
            self.caption(body, line).pack(anchor="w", pady=(p(11), 0))
        tk.Frame(body, height=1, bg=LINE).pack(fill="x", pady=p(18))
        self.action(body, "同步指南", lambda: webbrowser.open(_HELP), symbol="cloud").pack(side="left")
        self.action(body, "关闭", box.destroy, fill=CARD, fg=BLUE).pack(side="right")
        self.action(body, "退出程序", self.app._quit, fill=CARD, fg=SECONDARY).pack(side="right", padx=p(6))
        box.bind("<Escape>", lambda _: box.destroy())
        apply_theme(box, self.app._theme)
