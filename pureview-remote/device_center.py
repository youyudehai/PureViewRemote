"""Optional, non-blocking OneDrive device directory for the Windows launcher."""
from __future__ import annotations

from functools import partial
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog
import webbrowser

from appearance import apply_theme, color
from cloud_directory import new_key
from cloud_errors import UserSyncError
from cloud_sync import Snapshot, SyncService, retry_delay
from desktop_widgets import BG, BLUE, CARD, FIELD, INK, LINE, PRIMARY, SECONDARY, SOFT, Surface, icon
from pairing import format_device_id
from version_info import PRODUCT_NAME, VERSION

_HELP = "https://github.com/youyudehai/PureViewRemote/blob/main/pureview-remote/ONEDRIVE.md"
_RELEASES = "https://github.com/youyudehai/PureViewRemote/releases/latest"
_WARN = "#eab963"
_OK = "#59dcb1"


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
        self.state = Snapshot()
        self.window = self.timer = self.poll = None
        self.busy = self.stopped = self.started = False
        self.error = self.progress = ""
        self.failures = self.page = 0
        self.roots = None
        self.mode, self.create = "folder", True
        self.location = tk.StringVar(self.root)
        self.app_id = tk.StringVar(self.root)
        self.label = tk.StringVar(self.root, value=(os.environ.get("COMPUTERNAME") or "我的电脑")[:32])
        self.secret = tk.StringVar(self.root)
        self.search = tk.StringVar(self.root)

    def start(self):
        if not self.started:
            self.started = True
            self._run("load", self.service.load, "正在读取本机列表…")

    def stop(self):
        self.stopped = True
        for timer in (self.poll, self.timer):
            if timer:
                self.root.after_cancel(timer)
        self.close()

    def _run(self, job, operation, progress):
        if self.stopped or self.busy:
            return
        if self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None
        self.busy, self.progress, self.error = True, progress, ""
        self._status()
        result = queue.SimpleQueue()
        threading.Thread(target=_perform, args=(result, operation), name="OneDrive-" + job, daemon=True).start()

        def finish():
            self.poll = None
            if self.stopped:
                return
            try:
                value, error = result.get_nowait()
            except queue.Empty:
                self.poll = self.root.after(90, finish)
                return
            self.busy = False
            previous = self.state
            self.state = self.service.state
            if previous.items != self.state.items:
                self.app._refresh_recent_list()
            self.progress, self.error = "", str(error) if error else ""
            if job == "roots":
                self.roots = value or []
                self.location.set(self.roots[0] if self.roots else "")
            if job in ("setup", "unlink") and (self.state.mode or not error):
                self.secret.set("")
                self.search.set("")
                self.page = 0
                self.create = job == "setup"
                self.roots = None
            if job == "refresh" and self.window and self.state.mode and previous == self.state:
                self._status()
            else:
                self._render()
            if job == "load" and self.state.mode:
                self.refresh()
            elif self.state.mode:
                delay = retry_delay(self.failures, error)
                self.failures = self.failures + 1 if error else 0
                if delay:
                    self.timer = self.root.after(min(delay, 86400) * 1000, self.refresh)
            elif self.window and not self.state.recovery and self.roots is None and self.mode == "folder":
                self._discover()

        self.poll = self.root.after(40, finish)

    def refresh(self, sign_in=False):
        self._run("refresh", partial(self.service.refresh, sign_in=sign_in),
                  "请在浏览器中登录原 Microsoft 账户…" if sign_in else "正在检查设备列表…")

    def _discover(self):
        self._run("roots", self.service.roots, "正在查找此电脑上的 OneDrive 文件夹…")

    def _status(self):
        active = bool(self.state.mode)
        status = ("检查中" if self.busy else "需处理" if self.error else
                  "本机文件夹" if self.state.mode == "folder" else "已同步" if active else "未启用")
        fg = _WARN if self.error else BLUE if self.busy else _OK if active else SECONDARY
        self.app.btn_sync.style(text="OneDrive  ·  " + status, fg=fg)
        self.app.btn_devices.style(text=f"我的设备  {len(self.state.items)}" if active else "我的设备")
        if not self.window:
            return
        note = self.progress or self.error
        if not note:
            if not active:
                note = "只同步设备码和名称。连接密码、授权码和私钥保留在本机。"
            elif self.state.mode == "folder":
                note = "上传和下载进度请查看 Windows 托盘中的 OneDrive。"
            else:
                note = "仅访问应用文件夹。列表不代表设备实时在线。"
        self.note.configure(text=note, fg=color(self.root, _WARN if self.error else SECONDARY))
        for button in self.controls:
            button.style(enabled=not self.busy)
        for widget in self.edits:
            widget.configure(state="disabled" if self.busy else "normal")

    def close(self):
        if self.window:
            self.window.destroy()
            self.window = None
        self.secret.set("")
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
        self.caption(header, "OneDrive", fg=BLUE, size=11).pack(side="left", padx=p(12), pady=(p(4), 0))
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
        elif not self.state.mode and not self.state.recovery and self.mode == "folder":
            self._discover()

    def _render(self):
        if not self.window:
            self._status()
            return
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

    def _mode(self, value):
        self.mode = value
        self.error = ""
        self._render()
        if value == "folder":
            self._discover()

    def _switch(self, create):
        self.create, self.error = create, ""
        self._render()

    def _setup(self):
        p = self.p
        first = self._panel()
        self.app._section(first, "cloud", "选择同步方式")
        self._tabs(first, (("folder", "OneDrive 文件夹  ·  推荐"), ("graph", "应用内登录  ·  高级")),
                   self.mode, self._mode)
        if self.mode == "folder":
            row = tk.Frame(first, bg=CARD)
            row.pack(fill="x")
            self._button(row, "重新检测", self._discover, fg=BLUE, fill=CARD, symbol="history").pack(side="right")
            if self.roots:
                if len(self.roots) > 1:
                    menu = tk.OptionMenu(row, self.location, *self.roots)
                    menu.configure(bg=SOFT, fg=INK, activebackground=SOFT, highlightthickness=0, bd=0, anchor="w")
                    menu["menu"].configure(bg=CARD, fg=INK)
                    menu.pack(fill="x", expand=True, side="left")
                    self.edits.append(menu)
                else:
                    self.caption(row, self.location.get(), fg=INK, anchor="w", wraplength=p(415),
                                 justify="left").pack(side="left", fill="x", expand=True)
                self.caption(first, "两台电脑登录同一 OneDrive。文件由 Windows 客户端同步。").pack(anchor="w")
            else:
                msg = "请先在 Windows 登录 OneDrive，再点「重新检测」。" if self.roots == [] else "正在检测文件夹…"
                self.caption(row, msg, fg=_WARN).pack(side="left")
        else:
            line = tk.Frame(first, bg=CARD)
            line.pack(fill="x")
            self.caption(line, "个人 Microsoft 账户  ·  请输入应用程序（客户端）ID").pack(side="left")
            self.action(line, "如何注册", lambda: webbrowser.open(_HELP + "#client-id"),
                        pixels=26, fg=BLUE, fill=CARD).pack(side="right")
            self._input(first, self.app_id)
            self.caption(first, "两端须用同一应用 ID。与文件夹模式的列表分开存放。").pack(anchor="w", pady=(p(5), 0))

        second = self._panel()
        self.app._section(second, "shield", "加密设备列表")
        self._tabs(second, ((True, "创建新列表"), (False, "加入已有列表")), self.create, self._switch)
        self.caption(second, "本机名称  ·  其他设备将看到这个名称").pack(anchor="w", pady=(0, p(5)))
        self._input(second, self.label)
        if self.create:
            self.caption(second, "只在第一台电脑创建。随后用同步密钥添加其他电脑。").pack(anchor="w", pady=(p(9), 0))
        else:
            self.caption(second, "同步密钥  ·  在第一台电脑的「我的设备」中查看").pack(anchor="w", pady=(p(9), p(5)))
            self._input(second, self.secret, secret=True)
        text = ("创建列表并添加本机" if self.create else "加入列表并添加本机")
        if self.mode == "graph":
            text = "登录 Microsoft 并" + text
        self.submit = self._button(second, text, self._submit, fill=PRIMARY, hover="#6579ff", fg="#fefeff",
                                   pixels=42, bold=True, size=10, symbol="arrow")
        self.submit.pack(fill="x", pady=(p(14), 0))

    def _submit(self):
        folder = self.mode == "folder"
        dest = self.location.get() if folder else self.app_id.get().strip()
        if not dest:
            self.error = "请先在 Windows 登录 OneDrive 并重新检测。" if folder else "请先填写公开的应用程序（客户端）ID。"
            self._status()
            return
        key = new_key() if self.create else self.secret.get()
        self._run("setup", partial(self.service.setup, self.mode, dest, key, self.label.get().strip(), self.create),
                  "正在读取 OneDrive 文件夹…" if folder else "请在系统浏览器中登录个人 Microsoft 账户…")

    def _list(self):
        p, state = self.p, self.state
        top = self._panel()
        title = self.app._section(top, "shield", "加密设备列表")
        self._button(title, "刷新", self.refresh, symbol="history", fg=BLUE).pack(side="right")
        if state.mode == "graph":
            self._button(title, "重新登录", lambda: self.refresh(True), fg=BLUE, fill=CARD).pack(side="right", padx=p(7))
        checked = time.strftime("%m-%d %H:%M", time.localtime(state.checked)) if state.checked else "尚未完成"
        folder = state.mode == "folder"
        what = "本机文件夹检查" if folder else "云端检查"
        self.caption(top, f"{what}  {checked}    ·    {state.account}", justify="left",
                     wraplength=p(512)).pack(anchor="w", pady=(p(5), p(12)))
        actions = tk.Frame(top, bg=CARD)
        actions.pack(fill="x")
        self._button(actions, "查看同步密钥", self._show_key, symbol="shield", fg=BLUE).pack(side="left")
        if self.did not in state.items:
            self._button(actions, "添加本机", lambda: self._rename(self.did), fill=PRIMARY, hover="#6579ff",
                         fg="#fefeff").pack(side="left", padx=p(8))
        self._button(actions, "断开同步", self._unlink, fill=CARD, fg=SECONDARY).pack(side="right")
        if list(state.items) == [self.did]:
            self.caption(top, "下一步，在另一台电脑选择「加入已有列表」，输入这台电脑的同步密钥。",
                         fg=BLUE, wraplength=p(500), justify="left").pack(anchor="w", pady=(p(12), 0))

        head = tk.Frame(self.body, bg=BG)
        head.pack(fill="x", padx=p(6), pady=(p(4), p(10)))
        self.caption(head, f"全部设备  {len(state.items)}", size=11, bold=True, fg=INK).pack(side="left")
        self.caption(head, "列表不代表实时在线", size=8).pack(side="left", padx=p(12))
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
            row = Surface(self.rows, radius=10)
            row.pack(fill="x", pady=(0, p(7)))
            icon(row, "screen", size=22).pack(side="left", padx=(p(17), p(13)))
            remove = self._button(row, "", partial(self._remove, did), symbol="trash", padx=8,
                                  fill=CARD, fg=SECONDARY)
            remove.pack(side="right", padx=(0, p(10)))
            rename = self._button(row, "重命名", partial(self._rename, did), padx=9, fill=CARD, fg=SECONDARY)
            rename.pack(side="right", padx=p(3))
            self.row_buttons.extend([remove, rename])
            local = did == self.did
            if local:
                self.caption(row, "本机", fg=_OK, bold=True).pack(side="right", padx=p(24))
            else:
                self.action(row, "连接", partial(self._connect, did), symbol="arrow", fill="#283b70",
                            fg=BLUE, bold=True).pack(side="right", padx=p(3))
            labels = tk.Frame(row, bg=CARD)
            labels.pack(side="left", expand=True, fill="x", pady=p(9))
            self.caption(labels, name, size=11, bold=True, fg=INK, anchor="w").pack(fill="x")
            saved = self._recent(did).get("protected_credential")
            hint = "" if local else "   ·   本机已保存凭据" if saved else "   ·   连接时验证"
            self.caption(labels, format_device_id(did) + hint, anchor="w").pack(fill="x", pady=(p(3), 0))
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

    def _connect(self, did):
        if did == self.did or did not in self.state.items:
            return
        if self.app.client_tunnel is not None:
            messagebox.showinfo("正在连接", "请先断开当前连接。", parent=self.window)
            return
        self.close()
        self.app._on_recent_select(self._recent(did), connect=True)

    def _rename(self, did):
        old = self.state.items.get(did)
        name = simpledialog.askstring("重命名" if old else "添加本机", "设备名称（1 至 32 个字符）",
                                      parent=self.window, initialvalue=old or self.label.get())
        if name is not None and name.strip() != old:
            self._run("edit", partial(self.service.refresh, target=did, label=name.strip()), "正在保存设备名称…")

    def _remove(self, did):
        if messagebox.askyesno("从列表移除", f"要从所有同步列表移除「{self.state.items[did]}」吗？\n"
                              "此操作会保留远控权限和最近连接记录。", parent=self.window):
            self._run("edit", partial(self.service.refresh, target=did, label=None), "正在移除设备…")

    def _unlink(self):
        if messagebox.askyesno("断开本机同步", "请先备份同步密钥。断开后将清除本机的密钥、登录缓存和离线列表。\n"
                              "OneDrive 文件和远程访问权限会保留。", parent=self.window):
            self._run("unlink", self.service.unlink, "正在清除本机同步资料…")

    def _show_key(self):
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
        p = self.p
        box = tk.Toplevel(self.root, bg=BG)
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
        for line in ("远程窗口按 F8 调整画质、HDR 和连接线路。",
                     "主窗口点 × 可收至托盘。关闭远程画面会结束当前连接。",
                     "设备列表可选用 OneDrive 同步。首次连接仍需独立验证。"):
            self.caption(body, line).pack(anchor="w", pady=(p(11), 0))
        tk.Frame(body, height=1, bg=LINE).pack(fill="x", pady=p(18))
        self.action(body, "同步指南", lambda: webbrowser.open(_HELP), symbol="cloud").pack(side="left")
        self.action(body, "查看新版", lambda: webbrowser.open(_RELEASES), symbol="arrow").pack(side="left", padx=p(9))
        self.action(body, "关闭", box.destroy, fill=CARD, fg=BLUE).pack(side="right")
        box.bind("<Escape>", lambda _: box.destroy())
        apply_theme(box, self.app._theme)
