"""Run the packaged Windows viewer on loopback, or use --source for local diagnostics.

Run from pureview-remote with python -m tests.packaged_viewer after build_exe.py.
No host service, desktop capture, actual device or saved login is used.
"""

import argparse
from contextlib import chdir
import json
from multiprocessing.connection import Pipe
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import access_keys
from client_tunnel import _launch_viewer
from udp_proto import C_AUTH, C_DISCONNECT, MAGIC, S_AUTH_OK, S_AUTH_PENDING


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


def _exercise(sock, proc, control, password):
    # A one-use synthetic password avoids creating a persistent DPAPI identity.
    challenge = dict(type="auth_challenge", proof_mode="password", device_id=DEVICE, nonce=secrets.token_hex(32))
    public = access_keys.public_key_hex(access_keys.password_key(password, DEVICE))
    deadline = time.monotonic() + 45
    peer = None
    while True:
        body, addr = _receive(sock, proc, deadline, C_AUTH, peer)
        auth = json.loads(body)
        if (auth.get("client_name") != "smoke" or auth.get("proof_mode") != "password"
                or "pin" in auth or password.encode() in body):
            raise RuntimeError("Unexpected authentication request")
        if control.poll():
            raise RuntimeError("Viewer signaled before AUTH_OK")
        if "nonce" not in auth:
            peer = addr
            sock.sendto(MAGIC + bytes([S_AUTH_PENDING]) + json.dumps(challenge).encode(), peer)
            continue
        if (peer is None or auth["nonce"] != challenge["nonce"]
                or not access_keys.verify_signature(public, "password", DEVICE, auth["nonce"], auth.get("signature"))):
            raise RuntimeError("Invalid synthetic password proof")
        break

    sock.sendto(MAGIC + bytes([S_AUTH_OK]) + b'{"monitors":[],"video_config":{}}', peer)
    if not control.poll(5) or control.recv_bytes(1) != b"A":
        raise RuntimeError("Missing authentication notification on the inherited pipe")
    control.send_bytes(b"X")
    _receive(sock, proc, time.monotonic() + 5, C_DISCONNECT, peer)
    if proc.wait(timeout=12) != 0:
        raise RuntimeError(f"Viewer exited with code {proc.returncode}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", action="store_true", help="Explicitly run the Python viewer instead")
    source = parser.parse_args().source
    cmd = _command(source)
    password = secrets.token_hex(16)
    with TemporaryDirectory() as work, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((LOCAL, 0))
        sock.settimeout(0.25)
        cmd.extend(["--host", LOCAL, "--port", str(sock.getsockname()[1]), "--name", "smoke"])
        parent, child = Pipe()
        with parent:
            with child, chdir(work), patch.dict(os.environ, _environment(work), clear=True):
                proc = _launch_viewer(cmd, password, True, DEVICE, child.fileno())
            try:
                _exercise(sock, proc, parent, password)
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
