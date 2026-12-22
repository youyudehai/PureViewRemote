"""Local folder controls and the separate Windows controller transfer window."""
from __future__ import annotations

import os
import time
from collections import deque
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox

from appearance import read_theme, apply_theme
from transfer_files import INBOX, OUTBOX, PARTIAL, FileIssue, folder

BG, CARD, SOFT, BORDER = "#0b101c", "#131c2d", "#1e2a41", "#293751"
TEXT, MUTED, BLUE, PRIMARY = "#f1f5ff", "#9daec8", "#96b7ff", "#315be9"
FONT = "Microsoft YaHei UI"


def _button(parent, text, command, primary=False):
    return tk.Button(parent, text=text, command=command, bg=PRIMARY if primary else SOFT,
                     fg="white" if primary else TEXT, font=(FONT, 10, "bold" if primary else "normal"),
                     activebackground="#224ccc", activeforeground="white", cursor="hand2",
                     disabledforeground="#c9d6ea" if primary else "#8291ac", highlightthickness=0, relief="flat", bd=0, padx=14, pady=8)


def _label(parent, text, size=10, color=MUTED, bold=False, **kw):
    return tk.Label(parent, text=text, font=(FONT, size, "bold" if bold else "normal"),
                    bg=parent["bg"], fg=color, anchor="w", justify="left", **kw)


def _open(parent, which):
    try:
        os.startfile(str(folder(which)))
    except (FileIssue, OSError):
        messagebox.showerror("文件收发", "无法打开收发文件夹，请检查本机目录和权限。", parent=parent)


def _code(pin):
    return " ".join(pin[i:i + 4] for i in range(0, 16, 4))


def host_folders(app):
    win = tk.Toplevel(app.root, bg=BG)
    win.transient(app.root)
    win.title("PureView · 本机文件收发")
    win.resizable(False, False)
    body = tk.Frame(win, bg=BG, padx=24, pady=22)
    body.pack(fill="both", expand=True)
    _label(body, "本机文件收发", 15, TEXT, True).pack(anchor="w")
    _label(body, "在远控窗口顶部点击「文件传输」，或按 Ctrl+Shift+F。").pack(anchor="w", pady=(3, 16))
    for label, detail in ((OUTBOX, "放在这里的文件可由已连接的控制端下载"),
                          (INBOX, "接收来自控制端的文件，重名时自动编号"),
                          (PARTIAL, "续传缓存，删除 .part 文件会清除相应进度")):
        row = tk.Frame(body, bg=CARD, padx=12, pady=12)
        row.pack(fill="x", pady=3)
        _button(row, "打开" + label + "文件夹", lambda which=label: _open(win, which)).pack(side="right", padx=(18, 0))
        _label(row, label, 11, TEXT, True).pack(anchor="w")
        _label(row, detail, 9).pack(anchor="w")
    enabled = tk.BooleanVar(win, value=app.config.file_transfer_enabled)

    def toggle():
        if enabled.get() and app.host.server and app.host.server._has_any_client():
            enabled.set(False)
            messagebox.showinfo("文件收发", "请先断开远程连接，再在本机开启文件收发。", parent=win)
            return
        app.config.file_transfer_enabled = enabled.get()
        app.host.save_settings()

    tk.Checkbutton(body, variable=enabled, command=toggle, text="允许已验证的设备收发文件",
                   font=(FONT, 10), bg=BG, fg=TEXT, selectcolor=SOFT, activebackground=BG,
                   activeforeground=BLUE, highlightthickness=0, cursor="hand2").pack(anchor="w", pady=(15, 6))
    pin = app.config.cert_spki_pin
    if pin:
        _label(body, "局域网证书校验码   " + _code(pin), 9, BLUE).pack(anchor="w")
    apply_theme(win, read_theme())
    win.bind("<Escape>", lambda event: win.destroy())


def _size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


class Files:
    def __init__(self, win, options, pipe):
        self.win, self.options, self.pipe = win, options, pipe
        from file_rate import ViewerHealth
        self.feedback = ViewerHealth()
        self.standalone = options.get("files_only", False)
        self.shutdown = threading.Event()
        self.queue = deque()
        self.retry = None
        self.current = None
        self.events = Queue()
        self.job = None
        self.closing = False
        self.confirmed = False
        self.rows = []
        win.title("PureView · 文件传输")
        win.configure(bg=BG)
        win.resizable(True, True)
        win.attributes("-topmost", True)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda event: self.close())
        outer = tk.Frame(win, bg=BG, padx=22, pady=20)
        outer.pack(fill="both", expand=True)
        top = tk.Frame(outer, bg=BG)
        top.pack(fill="x", pady=(0, 15))
        _label(top, "文件传输", 16, TEXT, True).pack(side="left")
        self.identity = _label(top, options.get("device", ""), 10, BLUE)
        self.identity.pack(side="left", padx=12)
        self.upload = _button(top, "发送本机文件", self.pick, True)
        self.upload.pack(side="right")
        from file_drop import install
        hint = _label(outer, "拖入本机文件即可发送  ·  重新选择原文件自动续传" if options.get("v") == 2 or self.standalone
                   else "拖入本机文件即可发送", 9)
        hint.pack(anchor="w", pady=(0, 10))
        box = tk.Frame(outer, bg=CARD, padx=14, pady=12)
        box.pack(fill="both", expand=True)
        tools = tk.Frame(box, bg=CARD)
        tools.pack(fill="x", pady=(0, 8))
        _label(tools, "对方的发送文件夹", 11, TEXT, True).pack(side="left")
        self.refresh = _button(tools, "刷新", lambda: self.start("list"))
        self.refresh.pack(side="right")
        bottom = tk.Frame(box, bg=CARD)
        bottom.pack(side="bottom", fill="x", pady=(10, 0))
        self.download = _button(bottom, "接收选中文件", self.get, True)
        self.download.pack(side="right")
        _button(bottom, "打开本机接收文件夹", lambda: _open(win, INBOX)).pack(side="left")
        scroll = tk.Scrollbar(box)
        scroll.pack(side="right", fill="y")
        self.list = tk.Listbox(box, bg=CARD, fg=TEXT, font=(FONT, 11), bd=0, width=52, height=9,
                               relief="flat", highlightthickness=0, selectbackground=PRIMARY,
                               selectforeground="white", activestyle="none", exportselection=False,
                               yscrollcommand=scroll.set)
        scroll.configure(command=self.list.yview)
        self.list.pack(fill="both", expand=True)
        self.list.bind("<Double-Button-1>", lambda event: self.get())
        self.list.bind("<<ListboxSelect>>", lambda event: self.update_buttons())
        self.bar = tk.Canvas(outer, bg=BORDER, highlightthickness=0, height=5)
        self.bar.pack(fill="x", pady=(16, 11))
        self.fill = self.bar.create_rectangle(0, 0, 0, 6, width=0, fill=PRIMARY)
        footer = tk.Frame(outer, bg=BG)
        footer.pack(fill="x")
        self.cancel = _button(footer, "暂停", self.stop)
        self.cancel.pack(side="right", padx=(8, 0))
        self.note = _label(footer, "", 9, BLUE, wraplength=390)
        self.note.pack(side="left", fill="x", expand=True)
        apply_theme(win, read_theme())
        if not install(win, self.drop):
            hint.pack_forget()
        self.update_buttons()
        win.after(80, self.tick)
        win.after(100, self.ready)

    def confirm(self, pin):
        return messagebox.askokcancel("核对局域网电脑", "请核对被控电脑「文件收发」中的证书校验码。"
                                      f"\n\n{_code(pin)}\n\n仅在两端一致时继续。", parent=self.win)

    def ready(self):
        if self.closing:
            return
        if not self.options:
            self.note.configure(text="请升级双方版本，在被控电脑开启 HTTPS 和文件收发后重新连接。")
            return
        if self.standalone:
            self.note.configure(text="正在验证文件传输权限…")
            threading.Thread(target=self.login, args=(self.options.pop("login"),),
                             name="Files-login", daemon=True).start()
            return
        if self.options["lan"] and not self.confirm(self.options["pin"]):
            self.close()
            return
        self.confirmed = True
        self.start("list")

    def login(self, credentials):
        from file_client import file_session

        def confirm(pin):
            answer = Queue()
            self.events.put(("confirm", (pin, answer)))
            while not self.shutdown.is_set():
                try:
                    return answer.get(timeout=0.25)
                except Empty:
                    continue
            return False

        def pending():
            self.events.put(("pending", None))

        message = "文件传输已断开，请重新连接"
        try:
            with file_session(self.options, credentials, confirm, pending) as (ws, cfg):
                self.events.put(("connected", cfg))
                while not self.shutdown.is_set():
                    try:
                        ws.recv(timeout=.25)
                        break
                    except TimeoutError:
                        continue
        except FileIssue as exc:
            message = str(exc)
        except Exception:
            message = "连接已断开，请确认被控端已升级并开启 HTTPS 和文件收发"
        finally:
            credentials.clear()
            self.events.put(("disconnected", message))

    def pick(self):
        if self.job:
            return
        paths = filedialog.askopenfilenames(parent=self.win, title="发送到对方的接收文件夹")
        if paths:
            self.drop(paths)

    def drop(self, paths):
        from file_client import local_path
        from settings_bridge import MAX_DROP_FILES
        if self.closing or not self.options:
            return
        try:
            if not paths or len(self.queue) + len(paths) > MAX_DROP_FILES:
                raise FileIssue(f"每次最多可排队 {MAX_DROP_FILES} 个文件")
            items = [local_path(path) for path in paths]
        except (TypeError, FileIssue) as exc:
            self.note.configure(text=str(exc) if isinstance(exc, FileIssue) else "请选择本机普通文件")
            return
        self.queue.extend(items)
        self.next_item()

    def next_item(self):
        if self.queue and self.confirmed and not self.job and not self.retry:
            self.start("put", self.queue.popleft())

    def get(self):
        selected = self.list.curselection()
        if not self.job and selected and selected[0] < len(self.rows):
            self.start("get", self.rows[selected[0]])

    def update_buttons(self):
        free = self.confirmed and self.job is None
        self.upload.configure(state="normal" if free else "disabled")
        self.refresh.configure(state="normal" if free else "disabled")
        self.download.configure(state="normal" if free and self.list.curselection() else "disabled")
        modern = self.options.get("v") == 2
        transferring = self.job and self.current[0] != "list"
        self.cancel.configure(text=("暂停" if modern else "取消") if transferring or not self.retry else "继续",
                              state="normal" if transferring or (free and self.retry) else "disabled")

    def start(self, op, item=None):
        if self.job or self.closing or not self.confirmed:
            return
        from file_client import Operation
        self.current = (op, item)
        if op != "list":
            self.retry = None
        self.last_sample = None
        self.speed = 0
        next_update = 0

        def progress(count, size):
            nonlocal next_update
            now = time.monotonic()
            if now >= next_update or count == size:
                self.events.put(("progress", (count, size)))
                next_update = now + .08

        self.job = job = Operation(self.options, progress, (lambda: "good") if self.standalone else self.feedback.read)
        self.update_buttons()
        self.bar.coords(self.fill, 0, 0, 0, 6)
        self.note.configure(text={"get": "正在准备接收…", "put": "正在准备发送…", "list": "正在读取文件列表…"}[op])

        def worker():
            try:
                self.events.put((op, job.run(op, item)))
            except FileIssue as exc:
                self.events.put(("error", str(exc)))
            except Exception:
                self.events.put(("error", "传输中断，请检查网络、文件权限和磁盘空间"))

        threading.Thread(target=worker, name="File-transfer", daemon=True).start()

    def stop(self):
        if self.job:
            self.job.cancel()
            self.note.configure(text="正在停止…")
        elif self.retry:
            self.start(*self.retry)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.shutdown.set()
        if self.job:
            self.job.cancel()
        else:
            self.win.destroy()

    def messages(self):
        from settings_bridge import read
        for _ in range(8):
            if not self.pipe or not self.pipe.poll():
                return
            if self.standalone:
                self.close()
                return
            data = read(self.pipe)
            op = data.get("op")
            if op == "status":
                self.feedback.update(data)
            elif op in ("drop", "focus"):
                self.win.deiconify()
                self.win.lift()
                if op == "drop":
                    self.drop(data.get("paths"))

    def progress(self, done, total):
        now = time.monotonic()
        if self.last_sample is None:
            self.last_sample = (now, done)
        start, previous = self.last_sample
        if now - start >= .4:
            self.speed = (done - previous) / (now - start)
            self.last_sample = (now, done)
        ratio = done / total if total else 1.0
        self.bar.coords(self.fill, 0, 0, self.bar.winfo_width() * ratio, 6)
        suffix = f"  ·  {_size(self.speed)}/s" if self.speed else ""
        label = self.current[1].name if self.current[0] == "put" else self.current[1][0]
        if self.queue:
            suffix += f"  ·  排队 {len(self.queue)}"
        self.note.configure(text=f"{label[:30]}\n{ratio:.0%}   {_size(done)} / {_size(total)}{suffix}")

    def tick(self):
        try:
            if not self.closing:
                self.messages()
        except (EOFError, OSError, ValueError):
            self.close()
        if self.closing and not self.job:
            return
        try:
            while True:
                event, data = self.events.get_nowait()
                if event == "confirm":
                    pin, answer = data
                    answer.put(not self.closing and self.confirm(pin))
                    continue
                if event == "pending":
                    self.note.configure(text="正在等待被控电脑允许本次文件传输…")
                    continue
                if event == "connected":
                    self.options = data
                    self.identity.configure(text=data["device"])
                    try:
                        self.pipe.send_bytes(b"A")
                    except (EOFError, OSError):
                        self.close()
                        return
                    self.confirmed = True
                    self.start("list")
                    continue
                if event == "disconnected":
                    self.confirmed = False
                    if self.job:
                        self.job.cancel()
                    self.update_buttons()
                    self.note.configure(text=data)
                    continue
                if event == "progress":
                    self.progress(*data)
                    continue
                job, self.job = self.job, None
                if self.closing:
                    self.win.destroy()
                    return
                if not self.confirmed:
                    continue
                if event == "list":
                    self.rows, more = data
                    self.list.delete(0, "end")
                    for name, size in self.rows:
                        self.list.insert("end", f"  {name}     ·     {_size(size)}")
                    label = ("仅显示前 200 个文件" if more else f"{len(self.rows)} 个可接收文件"
                             if self.rows else "暂无文件，请在被控电脑将文件放入「发送」文件夹")
                elif event == "error":
                    label = data
                    if self.options.get("v") == 2 and self.current[0] != "list" and job.cancelled.is_set():
                        self.retry = self.current
                        label = "已暂停，点击「继续」或重连后再选原文件"
                    else:
                        if job.cancelled.is_set():
                            label = "已取消传输"
                        self.queue.clear()
                else:
                    self.bar.coords(self.fill, 0, 0, self.bar.winfo_width(), 6)
                    label = ("已发送 · " if event == "put" else "已接收 · ") + str(data)[:100]
                self.note.configure(text=label)
                self.update_buttons()
                self.next_item()
        except Empty:
            self.win.after(80, self.tick)


def run_panel(handle):
    from monitors import enable_dpi_awareness
    from settings_bridge import open_child, read, send
    enable_dpi_awareness()
    with open_child(handle) as pipe:
        options = read(pipe)
        win = tk.Tk()
        Files(win, options, pipe)
        if not options.get("files_only"):
            send(pipe, {"op": "ready"})
        win.mainloop()
    return 0
