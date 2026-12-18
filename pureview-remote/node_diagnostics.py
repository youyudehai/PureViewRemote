"""Manual EasyTier relay diagnostics. All network and CLI work stays off Tk."""
from __future__ import annotations

from queue import Empty, SimpleQueue
import threading
import time
import tkinter as tk

from appearance import apply_theme
from desktop_widgets import BG, BLUE, CARD, FIELD, INK, LINE, PRIMARY, SECONDARY, SOFT
from node_metrics import connector, relay_name
from relay_probe import MAX_PROBES, probe_missing


def collect(urls, sources, stop, report):
    """Prefer the controller, then the host. Don't mix statistics from two sockets."""
    results = {}
    pending = {}
    for url in urls:
        if key := connector(url):
            pending.setdefault(key, []).append(url)
        else:
            results[url] = (None, "地址无效")
    for source, label in sources:
        if stop.is_set() or not pending:
            break
        if source is None:
            continue
        for original, metric in source.node_metrics().items():
            for url in pending.pop(connector(original), []):
                results[url] = (metric, label)

    temporary = []
    for key, originals in pending.items():
        if not key.startswith(("tcp://", "udp://")):
            reason = "需先连接"
        elif len(temporary) >= MAX_PROBES:
            reason = "超出上限"
        else:
            temporary.append(key)
            continue
        for url in originals:
            results[url] = (None, reason)
    if temporary and not stop.is_set():
        report(results.copy())
        try:
            samples = probe_missing(temporary, stop)
            reason = "暂无响应"
        except BlockingIOError:
            samples, reason = {}, "请稍后重试"
        except OSError:
            samples, reason = {}, "测速失败"
        for key in temporary:
            metric = samples.get(key)
            for url in pending[key]:
                results[url] = (metric, "临时测试" if metric else reason)
    return results


def _worker(urls, sources, stop, queue):
    try:
        results = collect(urls, sources, stop, lambda partial: queue.put((False, partial)))
    except Exception:
        # A subprocess error can include command arguments. Never surface these.
        results = {url: (None, "测速失败") for url in urls}
    queue.put((True, results))


def _latency(metric):
    if not metric or metric.latency_ms is None:
        return "—"
    if metric.latency_ms < 0.1:
        return "<0.1 ms"
    return f"{metric.latency_ms:.1f} ms"


class NodeDiagnostics:
    """A one-shot snapshot of the node settings, including unsaved edits."""
    def __init__(self, app, parent, urls):
        self.app, self.urls = app, urls
        self.page = 0
        self.timer = None
        self.worker = None
        self.window = win = tk.Toplevel(parent, bg=BG)
        win.title("节点测速")
        win.transient(parent)
        win.resizable(False, False)
        p = app._px
        self.page_size = max(2, min(6, (win.winfo_screenheight() - p(300)) // p(60)))
        body = tk.Frame(win, bg=BG)
        body.pack(padx=p(22), pady=p(20))
        head = app._section(body, "speed", "节点测速")
        self.status = app._caption(head, "", fg=BLUE)
        self.status.pack(side="right")
        app._caption(body, "本机到各入口的往返延迟和心跳丢包率。远程窗口的 RTT 包含另一端。").pack(
            anchor="w", pady=(p(7), p(15))
        )
        self.table = tk.Frame(body, bg=LINE, padx=1, pady=1)
        self.table.pack(fill="x")
        app._caption(body, f"优先读取现有连接。未连接的 TCP / UDP 入口会单独测试，最多 {MAX_PROBES} 个。\n"
                           "“—” 表示暂无有效样本。测速不会保存设置或切换线路。", justify="left").pack(
            anchor="w", pady=(p(12), p(16))
        )
        actions = tk.Frame(body, bg=BG)
        actions.pack(fill="x")
        if len(urls) > self.page_size:
            self.prev = app._action(actions, "上一页", lambda: self._page(-1))
            self.prev.pack(side="left")
            self.page_label = app._caption(actions, "")
            self.page_label.pack(side="left", padx=p(8))
            self.next = app._action(actions, "下一页", lambda: self._page(1))
            self.next.pack(side="left")
        self.again = app._action(actions, "重新测速", self._start, fill=PRIMARY, hover="#6579ff",
                                 fg="white", pixels=36, padx=20, bold=True)
        self.again.pack(side="right")
        app._action(actions, "返回设置", win.destroy, pixels=36).pack(side="right", padx=p(10))
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Destroy>", self._close)
        self._start()

    def _start(self):
        if self.worker is not None and self.worker.is_alive():
            return
        self.again.style(text="测速中…", enabled=False)
        self.status.configure(text="正在读取连接…")
        self.results = {}
        self._paint()
        self.stop = threading.Event()
        self.queue = SimpleQueue()
        server = self.app.host.server
        sources = [(self.app.client_tunnel, "远程会话"), (server.easytier if server else None, "本机服务")]
        self.worker = threading.Thread(target=_worker, args=(self.urls, sources, self.stop, self.queue),
                                       name="relay-diagnostics", daemon=False)
        self.worker.start()
        self.timer = self.window.after(90, self._update)

    def _update(self):
        self.timer = None
        if self.stop.is_set():
            return
        try:
            done, self.results = self.queue.get_nowait()
        except Empty:
            done = False
        else:
            n = sum(metric is not None for metric, _ in self.results.values())
            if done:
                self.status.configure(text=f"已测得 {n} / {len(self.urls)}  ·  {time.strftime('%H:%M:%S')}")
                self.again.style(text="重新测速", enabled=True)
            else:
                self.status.configure(text=f"已测得 {n} / {len(self.urls)}  ·  正在测试其余入口…")
            self._paint()
        if not done:
            self.timer = self.window.after(90, self._update)

    def _close(self, event):
        if event.widget is self.window:
            self.stop.set()
            if self.app._diagnostics is self:
                self.app._diagnostics = None
            if self.timer is not None:
                self.window.after_cancel(self.timer)
                self.timer = None

    def _page(self, step):
        self.page += step
        self._paint()

    def _paint(self):
        app, p, table = self.app, self.app._px, self.table
        for row in table.winfo_children():
            row.destroy()
        if len(self.urls) > self.page_size:
            count = (len(self.urls) + self.page_size - 1) // self.page_size
            self.prev.style(enabled=self.page > 0)
            self.next.style(enabled=self.page + 1 < count)
            self.page_label.configure(text=f"{self.page + 1} / {count}")
        start = self.page * self.page_size
        for i, url in enumerate([None, *self.urls[start:start + self.page_size]]):
            metric = None
            row = tk.Frame(table, bg=SOFT if not i else CARD if i % 2 else FIELD)
            row.pack(fill="x")
            for col, width in enumerate((232, 68, 98, 94, 102)):
                row.columnconfigure(col, minsize=p(width), weight=int(col == 0))
            if url is None:
                fields = ("节点地址", "协议", "延迟", "心跳丢包率", "数据来源")
                accent = SECONDARY
            else:
                protocol, _, addr = connector(url).partition("://")
                label = relay_name(addr)
                if len(addr) > 26:
                    addr = addr[:14] + "…" + addr[-11:]
                metric, source = self.results.get(url, (None, "测速中…"))
                loss = "—" if not metric or metric.loss_pct is None else f"{metric.loss_pct:g}%"
                fields = (f"{label}  {addr}" if label else addr or f"第 {start+i} 个入口",
                          protocol.upper() or "—", _latency(metric), loss, source)
                accent = BLUE if metric else SECONDARY
            for col, text in enumerate(fields):
                fg = accent if col == 4 else INK if i else SECONDARY
                if col == 3 and metric and metric.loss_pct:
                    fg = "#eab963"
                cell = app._caption(row, text, fg=fg, bold=bool(i and col == 2))
                cell.grid(row=0, column=col, padx=(p(12), 0) if not col else 0,
                          pady=p(13 if i else 9), sticky="w" if not col else "")
        apply_theme(self.window, app._theme)
