"""Local folder controls and the separate Windows controller transfer window."""
from __future__ import annotations

import os
from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox

from appearance import read_theme, apply_theme
from transfer_files import INBOX, OUTBOX, FileIssue, folder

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
    _label(body, "控制其他电脑时，可在远控窗口按 Ctrl+Shift+F。").pack(anchor="w", pady=(3, 16))
    for label, detail in ((OUTBOX, "放在这里的文件可由已连接的控制端下载"),
                          (INBOX, "接收来自控制端的文件，重名时自动编号")):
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

    tk.Checkbutton(body, variable=enabled, command=toggle, text="允许已验证的远控会话收发文件",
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
        self.events = Queue()
        self.job = None
        self.closing = False
        self.confirmed = False
        self.rows = []
        win.title("PureView · 文件收发")
        win.configure(bg=BG)
        win.resizable(True, True)
        win.attributes("-topmost", True)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda event: self.close())
        outer = tk.Frame(win, bg=BG, padx=22, pady=20)
        outer.pack(fill="both", expand=True)
        top = tk.Frame(outer, bg=BG)
        top.pack(fill="x", pady=(0, 15))
        _label(top, "文件收发", 16, TEXT, True).pack(side="left")
        self.upload = _button(top, "发送本机文件", self.pick, True)
        self.upload.pack(side="right")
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
        self.cancel = _button(footer, "取消传输", self.stop)
        self.cancel.pack(side="right", padx=(8, 0))
        self.note = _label(footer, "", 9, BLUE, wraplength=390)
        self.note.pack(side="left", fill="x", expand=True)
        apply_theme(win, read_theme())
        self.update_buttons()
        win.after(80, self.tick)
        win.after(100, self.ready)

    def ready(self):
        if not self.options:
            self.note.configure(text="文件收发不可用。请升级双方版本，在被控电脑开启 HTTPS 和文件收发后重新连接。")
            return
        if self.options["lan"]:
            check = _code(self.options["pin"])
            if not messagebox.askokcancel("核对局域网电脑", "请核对被控电脑「文件收发」中的证书校验码。"
                                         f"\n\n{check}\n\n仅在两端一致时继续。", parent=self.win):
                self.close()
                return
        self.confirmed = True
        self.start("list")

    def pick(self):
        if self.job:
            return
        path = filedialog.askopenfilename(parent=self.win, title="发送到对方的接收文件夹")
        if path and not self.closing:
            self.start("put", path)

    def get(self):
        selected = self.list.curselection()
        if not self.job and selected and selected[0] < len(self.rows):
            self.start("get", self.rows[selected[0]])

    def update_buttons(self):
        free = self.confirmed and self.job is None
        self.upload.configure(state="normal" if free else "disabled")
        self.refresh.configure(state="normal" if free else "disabled")
        self.download.configure(state="normal" if free and self.list.curselection() else "disabled")
        self.cancel.configure(state="normal" if self.job else "disabled")

    def start(self, op, item=None):
        if self.job or self.closing or not self.confirmed:
            return
        from file_client import Operation
        self.job = job = Operation(self.options, lambda count, size: self.events.put(("progress", (count, size))))
        self.update_buttons()
        self.bar.coords(self.fill, 0, 0, 0, 6)
        self.note.configure(text={"get": "正在接收…", "put": "正在发送…", "list": "正在读取文件列表…"}[op])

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
            self.note.configure(text="正在取消…")

    def close(self):
        self.closing = True
        self.stop()
        if not self.job:
            self.win.destroy()

    def tick(self):
        try:
            if not self.closing and self.pipe.poll():
                # The launcher closes the private pipe on session shutdown.
                self.close()
                if not self.job:
                    return
        except (EOFError, OSError):
            self.close()
            if not self.job:
                return
        try:
            while True:
                event, data = self.events.get_nowait()
                if event == "progress":
                    done, total = data
                    ratio = done / total
                    self.bar.coords(self.fill, 0, 0, self.bar.winfo_width() * ratio, 6)
                    self.note.configure(text=f"{ratio:.0%}   {_size(done)} / {_size(total)}")
                    continue
                job, self.job = self.job, None
                if self.closing:
                    self.win.destroy()
                    return
                if event == "list":
                    self.rows, more = data
                    self.list.delete(0, "end")
                    for name, size in self.rows:
                        self.list.insert("end", f"  {name}     ·     {_size(size)}")
                    label = ("仅显示前 200 个文件" if more else f"{len(self.rows)} 个可接收文件"
                             if self.rows else "暂无文件，请在被控电脑将文件放入「发送」文件夹")
                elif event == "error":
                    label = "已取消传输" if job.cancelled.is_set() else data
                else:
                    self.bar.coords(self.fill, 0, 0, self.bar.winfo_width(), 6)
                    label = ("已发送 · " if event == "put" else "已接收 · ") + str(data)[:100]
                self.note.configure(text=label)
                self.update_buttons()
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
        send(pipe, {"op": "ready"})
        win.mainloop()
    return 0
