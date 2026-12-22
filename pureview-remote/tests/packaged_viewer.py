"""Run the packaged Windows viewer on loopback, or use --source for local diagnostics.

Run from pureview-remote with python -m tests.packaged_viewer after build_exe.py.
Pass --settings on Windows to exercise the actual SDL and Tk windows twice.
No host service, desktop capture, actual device or saved login is used.
"""

import argparse
import ctypes
from contextlib import chdir
import json
from multiprocessing.connection import Pipe
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import access_keys
from client_tunnel import _activate_viewer, _launch_viewer, _prepare_viewer
from udp_proto import (
    C_AUTH, C_CTRL, C_DISCONNECT, C_PING, CODEC_H264, MAGIC, S_AUTH_OK, S_AUTH_PENDING,
    S_CTRL_ACK, S_PONG, pack_video_chunks,
)


ROOT = Path(__file__).resolve().parents[1]
LOCAL = "127.0.0.1"
DEVICE = "SMOKE001"


def _command(source):
    if source:
        # Source normally logs beside native_viewer.py. Keep its logs in the
        # same disposable directory as the frozen viewer's APPDATA instead.
        boot = (
            "import sys, pathlib; sys.path.insert(0, sys.argv.pop(1)); "
            "import paths; paths.DATA_DIR = pathlib.Path.cwd(); "
            "import native_viewer; sys.exit(native_viewer.main())"
        )
        return [sys.executable, "-I", "-B", "-c", boot, str(ROOT)]
    exe = ROOT / "dist" / "PureViewRemote.exe"
    if os.name != "nt" or not exe.is_file():
        raise RuntimeError("The packaged smoke test requires the Windows build in dist/")
    return [str(exe), "--viewer"]


def _environment(work):
    env = {key: work for key in ("HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "TMP", "TEMP", "TMPDIR")}
    env.update(SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software")
    if os.name == "nt":
        system = os.environ["SystemRoot"]
        env.update(SystemRoot=system, WINDIR=system, PATH=str(Path(system) / "System32"))
    else:
        env.update(PATH=os.defpath, LANG="C.UTF-8")
    return env


def _receive(sock, proc, deadline, kind, peer=None):
    while time.monotonic() < deadline:
        try:
            data, addr = sock.recvfrom(4096)
        except TimeoutError:
            if proc.poll() is not None:
                raise RuntimeError(f"Viewer exited early ({proc.returncode}), expected UDP type {kind}")
            continue
        if addr[0] == LOCAL and (peer is None or peer == addr) and data[:3] == MAGIC + bytes([kind]):
            return data[3:], addr
    raise TimeoutError(f"Viewer did not send UDP type {kind}")


def _viewer_tree(pid):
    """Only this test's viewer, its one-file bootloader child and settings descendants."""
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", ctypes.c_size_t),
            ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD),
            ("priority", w.LONG), ("flags", w.DWORD), ("name", w.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    for fn in (kernel.Process32FirstW, kernel.Process32NextW):
        fn.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    parents = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            if entry.name.lower() == "pureviewremote.exe":
                parents[entry.pid] = entry.parent
            found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    owned = {pid}
    while children := {p for p, parent in parents.items() if parent in owned} - owned:
        owned.update(children)
    return owned


class _Windows:
    """Target specific test HWNDs, without activating windows or sending global keys."""

    def __init__(self):
        from ctypes import wintypes as w

        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.callback = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.user.EnumWindows.argtypes = [self.callback, w.LPARAM]
        self.user.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        self.user.IsWindowVisible.argtypes = [w.HWND]
        self.user.IsHungAppWindow.argtypes = [w.HWND]
        self.user.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        self.user.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]

    def owner(self, hwnd):
        pid = ctypes.c_ulong()
        self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def find(self, root, prefix, marker=""):
        pids = _viewer_tree(root)
        matches = []

        @self.callback
        def visit(hwnd, _):
            pid = self.owner(hwnd)
            if pid in pids and self.user.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(1024)
                self.user.GetWindowTextW(hwnd, title, len(title))
                if title.value.startswith(prefix) and marker in title.value:
                    matches.append((hwnd, pid))
            return True

        if not self.user.EnumWindows(visit, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        if len(matches) > 1:
            raise RuntimeError("Duplicate test windows")
        return matches[0] if matches else None

    def live(self, window):
        hwnd, pid = window
        return self.owner(hwnd) == pid and self.user.IsWindowVisible(hwnd) and not self.user.IsHungAppWindow(hwnd)

    def post(self, window, message, key=0, flags=0):
        if not self.live(window):
            raise RuntimeError("Test window stopped responding or changed owner")
        if not self.user.PostMessageW(window[0], message, key, flags):
            raise ctypes.WinError(ctypes.get_last_error())


def _test_frame():
    from imageio_ffmpeg import get_ffmpeg_exe

    # A single self-contained IDR. No screen capture or hardware encoder required.
    return subprocess.check_output([
        get_ffmpeg_exe(), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=navy:s=320x192",
        "-frames:v", "1", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-f", "h264", "pipe:1",
    ], timeout=10)


def _settings(sock, proc, peer, marker):
    """Keep actual video and pings running while two F8 windows sit idle."""
    frame = _test_frame()
    windows = _Windows()
    frame_id = pings = 0
    sock.settimeout(0.05)

    def stream(seconds):
        nonlocal frame_id, pings
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Viewer exited during F8 test ({proc.returncode})")
            frame_id += 1
            for chunk in pack_video_chunks(frame, frame_id, True, CODEC_H264, 1, 0):
                sock.sendto(chunk, peer)
            try:
                data, addr = sock.recvfrom(4096)
            except TimeoutError:
                continue
            if addr != peer or data[:2] != MAGIC or len(data) < 3:
                continue
            if data[2] == C_PING and len(data) >= 11:
                pings += 1
                sock.sendto(MAGIC + bytes([S_PONG]) + data[3:11] + struct.pack(">HH", 200, 1), peer)
            elif data[2] == C_CTRL and len(data) > 7:
                if json.loads(data[7:]).get("type") == "set_video":
                    raise RuntimeError("Opening settings unexpectedly changed video")
                sock.sendto(MAGIC + bytes([S_CTRL_ACK]) + data[3:7], peer)
            elif data[2] in (C_DISCONNECT, C_AUTH):
                raise RuntimeError("Viewer lost the original session")

    def wait_for(find, description):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            stream(0.15)
            if result := find():
                return result
        raise TimeoutError(f"Timed out waiting for {description}")

    main = wait_for(lambda: windows.find(proc.pid, "PureView", marker), "the test viewer")
    panel = "PureView 画质与快捷控制"
    for attempt in (1, 2):
        windows.post(main, 0x0100, 0x77, 0x00420001)  # WM_KEYDOWN, VK_F8, scan 0x42
        windows.post(main, 0x0101, 0x77, 0xC0420001)  # WM_KEYUP
        dialog = wait_for(lambda: windows.find(main[1], panel), "the settings window")
        if dialog[1] == main[1]:
            raise RuntimeError("Settings must run outside the SDL process")
        before = pings
        for _ in range(11):
            stream(0.5)
            if not windows.live(main) or not windows.live(dialog):
                raise RuntimeError("An idle F8 window or viewer closed or stopped responding")
        if pings - before < 3:
            raise RuntimeError("No sustained viewer heartbeat while settings were open")
        windows.post(dialog, 0x0010)  # WM_CLOSE, only this test's settings window
        wait_for(lambda: dialog[1] not in _viewer_tree(main[1]), "the settings process to exit")
        before = pings
        stream(1.2)
        if pings == before or not windows.live(main):
            raise RuntimeError("Closing F8 interrupted the viewer")
        print(f"F8 {attempt}/2 passed with the original viewer window and connection", flush=True)


def _exercise(sock, proc, control, password, marker="", *, frame=None, started=None):
    # Synthetic credentials only. Never create a persistent DPAPI identity.
    mode = "account" if frame else "password"
    challenge = dict(type="auth_challenge", proof_mode=mode, device_id=DEVICE, nonce=secrets.token_hex(32))
    key = (access_keys.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(password)) if frame
           else access_keys.password_key(password, DEVICE))
    public = access_keys.public_key_hex(key)
    deadline = time.monotonic() + 45
    peer = None
    while True:
        body, addr = _receive(sock, proc, deadline, C_AUTH, peer)
        auth = json.loads(body)
        if (auth.get("client_name") != "smoke" or auth.get("proof_mode") != mode
                or (frame and auth.get("public_key") != public)
                or "pin" in auth or password.encode() in body):
            raise RuntimeError("Unexpected authentication request")
        if control.poll():
            raise RuntimeError("Viewer signaled before AUTH_OK")
        if "nonce" not in auth:
            peer = addr
            sock.sendto(MAGIC + bytes([S_AUTH_PENDING]) + json.dumps(challenge).encode(), peer)
            continue
        if (peer is None or auth["nonce"] != challenge["nonce"]
                or not access_keys.verify_signature(public, mode, DEVICE, auth["nonce"], auth.get("signature"))):
            raise RuntimeError("Invalid synthetic login proof")
        break

    sock.sendto(MAGIC + bytes([S_AUTH_OK]) + b'{"monitors":[],"video_config":{}}', peer)
    if not control.poll(5) or control.recv_bytes(1) != b"A":
        raise RuntimeError("Missing authentication notification on the inherited pipe")
    if frame:
        for index in range(1, 161):
            for chunk in pack_video_chunks(frame, index, True, CODEC_H264, 1, 0):
                sock.sendto(chunk, peer)
            if control.poll(0.05):
                signal = control.recv_bytes(8)
                if len(signal) == 7 and signal.startswith(b"F"):
                    elapsed = int.from_bytes(signal[1:], "big") - started
                    if elapsed < 0 or elapsed > round(time.perf_counter() * 1000) - started + 1:
                        raise RuntimeError("Out of range presentation time")
                    print(f"Prepared viewer activation to synthetic first frame on loopback: {elapsed} ms", flush=True)
                    break
        else:
            raise RuntimeError("No first frame from the authenticated account viewer")
    if marker:
        _settings(sock, proc, peer, marker)
    control.send_bytes(b"X")
    _receive(sock, proc, time.monotonic() + 5, C_DISCONNECT, peer)
    if proc.wait(timeout=12) != 0:
        raise RuntimeError(f"Viewer exited with code {proc.returncode}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", action="store_true", help="Explicitly run the Python viewer instead")
    parser.add_argument("--settings", action="store_true", help="Test native Windows F8 windows on the packaged EXE")
    args = parser.parse_args()
    source = args.source
    if args.settings and (source or os.name != "nt"):
        parser.error("--settings requires the packaged Windows build")
    marker = "smoke-" + secrets.token_hex(8) if args.settings else ""
    _run(source, marker)
    if not marker:
        _run(source, marker, frame=_test_frame())


def _run(source, marker, frame=None):
    cmd = _command(source)
    password = secrets.token_hex(32 if frame else 16)
    with TemporaryDirectory() as work, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((LOCAL, 0))
        sock.settimeout(0.25)
        options = ["--host", LOCAL, "--port", str(sock.getsockname()[1]), "--name", "smoke"]
        env = _environment(work)
        if marker:
            options.extend(["--label", marker])
            env["SDL_VIDEODRIVER"] = "windows"
        with chdir(work), patch.dict(os.environ, env, clear=True):
            started = round(time.perf_counter() * 1000)
            if frame:
                proc, parent = _prepare_viewer(cmd)
            else:
                parent, child = Pipe()
                with child:
                    proc = _launch_viewer(cmd + options, password, True, DEVICE, child.fileno())
        with parent:
            try:
                if frame:
                    if not parent.poll(45) or parent.recv_bytes(1) != b"R":
                        raise RuntimeError("Viewer standby failed")
                    activated = round(time.perf_counter() * 1000)
                    print(f"Standalone viewer import time: {activated - started} ms", flush=True)
                    started = activated
                    _activate_viewer(parent, options, DEVICE, password)
                _exercise(sock, proc, parent, password, marker, frame=frame, started=started)
            finally:
                if proc.poll() is None:
                    # A failed one-file bootloader can also own a viewer child.
                    if os.name == "nt":
                        kill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
                        subprocess.run([str(kill), "/PID", str(proc.pid), "/T", "/F"], timeout=5, check=False)
                    else:
                        proc.kill()
                    proc.wait(timeout=5)
    print(f"{'Source' if source else 'Packaged'} viewer passed loopback AUTH_OK, pipe notification and disconnect")


if __name__ == "__main__":
    main()
