"""F8 in-session relay handoff, driven by the existing viewer receive loop."""
from __future__ import annotations

from queue import SimpleQueue
import re
import struct

from session_path import Transfer


class ViewerPath:
    """The popup and SDL thread enqueue requests. Only RX writes the pipe or moves UDP."""

    def _init_path(self):
        self._relay_options: tuple[str, ...] = ()
        self._relay_selected = 0
        self._relay_pending = self._relay_available = False
        self._relay_status = ""
        self._path_queue = SimpleQueue()
        self._path_key = None
        self._path_serial = 0
        self._path_index = None
        self._transfer = self._candidate = None
        self._rollback = False
        self._path_last_live = self._fallback_after = 0.0
        self._path_deadline = self._path_retry = 0.0

    def _enable_path(self, key):
        if (self.host == "127.0.0.1" and self._session_pipe is not None and self._relay_options
                and isinstance(key, str) and re.fullmatch("[0-9a-f]{64}", key)):
            self._path_key = bytes.fromhex(key)
            self._relay_available = True

    def _choose_relay(self, index):
        if (not self._relay_available or self._relay_pending or not self.authenticated
                or type(index) is not int or not 0 <= index <= len(self._relay_options)
                or index == self._relay_selected):
            return
        self._relay_pending = True
        self._relay_status = "正在验证新线路，原线路继续使用…"
        self._path_queue.put(b"R" + bytes([index]))

    def _report_path(self, kind, index):
        try:
            self._session_pipe.send_bytes(kind + bytes([index]))
            return True
        except (ValueError, OSError):
            self._relay_available = False
            return False

    def _finish_path(self, ok, now, status):
        index = self._path_index
        if ok:
            self.target = self._candidate
            self._relay_selected = index
            # A new relay can have a different capacity even when the route
            # type did not change. Keep the codec and exact current profile.
            with self._frame_lock:
                self._rtt_samples.clear()
            self.rtt_ms = self._rtt_baseline_ms = self._high_rtt_streak = 0
            self._congestion_notice = ""
            self._last_congestion_step_ts = self._path_last_live = now
            self._reset_relay_recovery()
        self._report_path(b"D" if ok else b"F", index)
        self._transfer = self._candidate = self._path_index = None
        self._rollback = False
        self._relay_status = status
        self._relay_pending = False

    def _start_transfer(self, endpoint, now, rollback=False):
        self._candidate = endpoint
        self._path_serial += 1
        self._transfer = Transfer(self._path_key, self._path_serial)
        self._rollback = rollback
        self._path_deadline = now + 2.0
        self._send_transfer(now)

    def _send_transfer(self, now):
        self._path_retry = now + 0.100
        try:
            self.sock.sendto(self._transfer.packet(), self._candidate)
        except OSError:
            pass  # A missing reply uses the same retry/rollback path.

    def _path_reply(self, data, source, now):
        if self._transfer is None or source != self._candidate:
            return
        previous = self._transfer.challenge
        if self._transfer.receive(data):
            if self._rollback:
                self._finish_path(False, now, "新线路未确认，已恢复原线路。")
            else:
                label = self._relay_options[self._path_index - 1] if self._path_index else "自动（P2P 直连优先）"
                self._finish_path(True, now, f"已切换至{label}")
        elif previous is None and self._transfer.challenge is not None:
            self._send_transfer(now)

    def _path_event(self, event, now):
        if len(event) not in (2, 4) or event[1] > len(self._relay_options):
            return
        index = event[1]
        if event[:1] == b"R" and len(event) == 2:
            if self._path_index is None:
                self._path_index = index
                self._path_deadline = now + 16.0
                if not self._report_path(b"R", index):
                    self._finish_path(False, now, "无法通知主窗口。")
        elif event[:1] == b"E" and len(event) == 2 and self._path_index == index:
            self._finish_path(False, now, "无法确认新线路，未切换。请检查两端是否都启用了该节点。")
        elif event[:1] == b"M" and len(event) == 4 and self._transfer is None:
            port = struct.unpack_from(">H", event, 2)[0]
            if self._path_index is None and index == 0 and self._relay_selected:
                # The local launcher detected the manual EasyTier process or
                # its pinned next hop disappearing.
                self._relay_status = "手动线路失效，正在恢复自动选择…"
                self._relay_pending = True
                self._path_index = 0
            if index != self._path_index:
                self._report_path(b"F", index)
            elif not port or (index == 0) != (port == self.udp_port):
                self._finish_path(False, now, "新线路端口无效，未切换。")
            else:
                self._start_transfer(("127.0.0.1", port), now)

    def _path_tick(self, now):
        if not self._relay_available:
            return
        if (self._relay_selected and not self._relay_pending and now >= self._fallback_after
                and now - self._path_last_live > 2.0):
            self._fallback_after = now + 8.0
            self._choose_relay(0)
            self._relay_status = "手动线路未响应，正在尝试恢复自动选择…"
        while not self._path_queue.empty():
            self._path_event(self._path_queue.get_nowait(), now)
        if self._path_index is None:
            return
        if now >= self._path_deadline:
            if self._transfer and self._transfer.challenge and not self._rollback:
                # COMMIT could have reached the host even if every ACK was
                # lost. Re-confirm the original path with a newer serial.
                self._relay_status = "确认超时，正在恢复原线路…"
                self._start_transfer(self.target, now, rollback=True)
            else:
                self._finish_path(False, now, "切换超时，原线路也未确认。" if self._rollback
                                  else "新线路超时，未切换。")
        elif self._transfer and now >= self._path_retry:
            self._send_transfer(now)
