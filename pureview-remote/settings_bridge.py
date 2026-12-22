"""Private child window channels. The F8 form never receives file credentials."""
from __future__ import annotations

import json
import logging
from multiprocessing.connection import Pipe
import os
from queue import Empty, Full, Queue
import subprocess
import sys
import threading
import time

from paths import RESOURCE_DIR, is_frozen

log = logging.getLogger("pureview.settings")
_LIMIT = 65536
MAX_DROP_FILES = 32


def _encode(data):
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(raw) > _LIMIT:
        raise ValueError("Settings message too large")
    return raw


def send(pipe, data):
    pipe.send_bytes(_encode(data))


def read(pipe):
    data = json.loads(pipe.recv_bytes(_LIMIT).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid settings message")
    return data


def open_child(handle):
    if os.name == "nt":
        from multiprocessing.connection import PipeConnection
        os.set_handle_inheritable(handle, False)
        return PipeConnection(handle)
    from multiprocessing.connection import Connection
    os.set_inheritable(handle, False)
    return Connection(handle)


def _launch(handle, option="--viewer-settings"):
    cmd = [sys.executable]
    if not is_frozen():
        cmd.append(str(RESOURCE_DIR / "gui_app.py"))
    cmd.extend((option, str(handle)))
    if os.name != "nt":
        return subprocess.Popen(cmd, pass_fds=(handle,), close_fds=True)
    info = subprocess.STARTUPINFO()
    info.lpAttributeList = {"handle_list": [handle]}
    os.set_handle_inheritable(handle, True)
    try:
        return subprocess.Popen(cmd, close_fds=True, startupinfo=info,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    finally:
        os.set_handle_inheritable(handle, False)


class SettingsSession:
    """One Tk process per open. SDL only drains a bounded in-memory queue."""

    def __init__(self, initial, status, *, files=False):
        self.files = files
        self.initial = initial
        self._status = status
        self._commands = Queue(maxsize=32)
        self._outbox = Queue(maxsize=32) if files else None
        self._stop = threading.Event()
        self.ready = threading.Event()
        self.failed = False
        self.proc = None
        self._label = "Files" if files else "F8"
        self.worker = threading.Thread(target=self._serve, name=self._label + "-bridge", daemon=True)

    def start(self):
        self.worker.start()

    def notify_files(self, paths=()):
        """Queue a local drop even while the file window is starting."""
        if (self._outbox is None or self._stop.is_set() or len(paths) > MAX_DROP_FILES
                or sum(map(len, paths)) > _LIMIT):
            return False
        try:
            message = {"op": "drop", "paths": list(paths)} if paths else {"op": "focus"}
            self._outbox.put_nowait(_encode(message))
        except (Full, ValueError):
            return False
        return True

    def pump(self, dispatch):
        # Only the SDL thread may change audio or send viewer controls.
        for _ in range(8):
            try:
                message = self._commands.get_nowait()
            except Empty:
                break
            dispatch(message, self.initial["video"])
        return self.worker.is_alive() or not self._commands.empty()

    def cancel(self):
        self._stop.set()

    def close(self):
        self.cancel()
        # Only called on shutdown, never on a playback iteration.
        self.worker.join(timeout=0.45)
        if self.worker.is_alive() and self.proc is not None:
            try:
                self.proc.terminate()
            except OSError:
                pass

    def _serve(self):
        try:
            parent, child = Pipe()
            with parent:
                with child:
                    self.proc = (_launch(child.fileno(), "--viewer-files") if self.files
                                 else _launch(child.fileno()))
                send(parent, self.initial)
                next_sample = 0
                while not self._stop.is_set():
                    if self.files and self.ready.is_set():
                        # Only the bridge writes to the child. A busy Tk window
                        # must never block presentation or input in SDL.
                        for _ in range(8):
                            try:
                                raw = self._outbox.get_nowait()
                            except Empty:
                                break
                            parent.send_bytes(raw)
                        now = time.monotonic()
                        if now >= next_sample:
                            sample = self._status()
                            if sample and sample.get("op") == "status":
                                send(parent, sample)
                            next_sample = now + 0.4
                    if not parent.poll(0.08):
                        if self.proc.poll() is not None:
                            break
                        continue
                    message = read(parent)
                    if message == {"op": "ready"}:
                        self.ready.set()
                    elif self.files:
                        continue
                    elif message == {"op": "status"}:
                        send(parent, self._status())
                    else:
                        self._commands.put_nowait(message)
        except EOFError:
            pass
        except Exception as exc:
            if not self._stop.is_set():
                self.failed = True
                log.warning("%s channel closed (%s)", self._label, type(exc).__name__)
        finally:
            if self.proc is not None:
                try:
                    code = self.proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    code = self.proc.wait(timeout=1)
                if not self._stop.is_set() and (code or not self.ready.is_set()):
                    self.failed = True
                    log.warning("%s window exited (0x%08X)", self._label, code & 0xFFFFFFFF)
