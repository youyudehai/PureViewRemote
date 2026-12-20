"""One temporary EasyTier node for a manual check of selected connectors."""

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
from uuid import uuid4

from node_metrics import NodeMetric, connector, measurements
from mesh_runtime import stable_mesh_dir
from paths import RESOURCE_DIR

_BIN = RESOURCE_DIR / "bin" / "easytier"
_BUSY = threading.Lock()
_LOCAL = "127.0.0.1"
MAX_PROBES = 32


def _environment(work: Path) -> dict[str, str]:
    # Do not inherit ET_* settings, account data, proxy URLs, or search paths.
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return {
        "SystemRoot": root, "WINDIR": root, "PATH": str(Path(root) / "System32"),
        **{key: str(work) for key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP")},
    }


def _collect(proc, cli: Path, rpc: str, options: dict, peers: list[str],
             stop: threading.Event) -> dict[str, NodeMetric]:
    aliases = {url: url for url in peers}
    results = {}
    started = time.monotonic()
    deadline = started + 8
    # Wait for actual heartbeat statistics. Connection time isn't a ping.
    next_read = started + 4
    while not stop.is_set():
        if proc.poll() is not None:
            raise OSError("临时 EasyTier 节点已提前退出")
        now = time.monotonic()
        if now >= deadline:
            break
        if now < next_read:
            stop.wait(min(0.25, next_read - now, deadline - now))
            continue
        try:
            reply = subprocess.run(
                [str(cli), "-p", rpc, "-v", "-o", "json", "peer"],
                **options, stdout=subprocess.PIPE, timeout=min(1.0, deadline - now),
            )
            if reply.returncode == 0:
                sample = measurements(json.loads(reply.stdout), aliases)
                results.update(sample)
                if len(results) == len(peers) and all(m.latency_ms is not None for m in results.values()):
                    break
        except (subprocess.TimeoutExpired, ValueError, RecursionError):
            pass  # RPC may still be starting. A missing sample isn't zero loss.
        next_read = time.monotonic() + 0.75
    return {} if stop.is_set() else results


def probe_missing(urls: list[str], stop: threading.Event) -> dict[str, NodeMetric]:
    """Check missing heartbeats on a worker thread. Never share the live mesh."""
    # connector validates via link_route._endpoint and strips URL variations.
    # A single bounded command covers all selected transports, including
    # TCP and UDP for the same address. Never add defaults or rewrite DNS.
    requested = {}
    for url in urls:
        if not isinstance(url, str):
            continue
        canonical = connector(url)
        if canonical.startswith(("udp://", "tcp://")):
            requested[url] = canonical
    peers = list(dict.fromkeys(requested.values()))[:MAX_PROBES]
    if not peers or stop.is_set():
        return {}
    if not _BUSY.acquire(blocking=False):
        raise BlockingIOError("已有节点检测正在进行")
    try:
        folder = stable_mesh_dir(_BIN)
        core, cli = folder / "easytier-core.exe", folder / "easytier-cli.exe"
        if not core.is_file() or not cli.is_file() or (folder / "version.txt").read_bytes().strip() != b"v2.6.4":
            raise OSError("缺少配套的 EasyTier v2.6.4 组件")
        with TemporaryDirectory(prefix="pv-probe-") as folder:
            work = Path(folder)
            options = dict(cwd=work, env=_environment(work), stdin=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
                reservation.bind((_LOCAL, 0))
                rpc = f"{_LOCAL}:{reservation.getsockname()[1]}"
            args = [
                str(core), "--machine-id", str(uuid4()), "--hostname", "pv-probe",
                "--network-name", "pv-probe-" + secrets.token_hex(16),
                "--ipv4", "10.126.126.2/24", "--no-tun", "--use-smoltcp", "--no-listener",
                "--private-mode", "true", "--bind-device", "false",
                "--rpc-portal", rpc, "--disable-upnp", "--disable-p2p",
                *([] if any("://[" in url for url in peers) else ["--disable-ipv6"]),
                "--disable-kcp-input", "--disable-quic-input", "--disable-sym-hole-punching",
                "--disable-udp-hole-punching", "--disable-tcp-hole-punching",
                # v2.6.4 uses public STUN defaults unless both lists are explicitly empty.
                "--stun-servers", "--stun-servers-v6", "--peers", *peers,
            ]
            if stop.is_set():
                return {}
            private = {**options, "env": {**options["env"], "ET_NETWORK_SECRET": secrets.token_hex(32)}}
            proc = subprocess.Popen(args, **private, stdout=subprocess.DEVNULL)
            try:
                metrics = _collect(proc, cli, rpc, options, peers, stop)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1)
            if stop.is_set():
                return {}
            return {url: metrics[key] for url, key in requested.items() if key in metrics}
    finally:
        _BUSY.release()
