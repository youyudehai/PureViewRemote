"""One private, relay-only EasyTier path alongside the automatic controller mesh."""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Interface
import json
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import threading
from uuid import uuid4

from link_route import _route_ip, active_relay_label
from node_metrics import NodeMetric, connector, measurements
from relay_probe import _environment
from relay_metrics import relay_snapshot

_LOCAL = "127.0.0.1"


class ManualPath:
    """Single-use transport. The caller must still authenticate the new UDP path."""

    def __init__(self, core: Path, network: str, secret: str, local_ip: str, remote_ip: str,
                 remote_udp_port: int, urls: list[str]) -> None:
        local = IPv4Address(local_ip)
        remote = IPv4Interface(remote_ip).ip
        if (not network or not secret or local == remote
                or type(remote_udp_port) is not int or not 1 <= remote_udp_port <= 65535):
            raise ValueError("无效的手动线路参数")
        peers = dict.fromkeys(connector(url) for url in urls if isinstance(url, str))
        addresses = {url.partition("://")[2] for url in peers}
        if (len(addresses) != 1 or any(not isinstance(url, str) for url in urls)
                or any(not url.startswith(("udp://", "tcp://")) for url in peers)):
            raise ValueError("请选择同一节点的 TCP 或 UDP 地址")
        self._peers = list(peers)
        self._endpoint = addresses.pop()
        self._aliases = {url: url for url in urls}
        self._local = local
        self._remote = remote
        self._remote_port = remote_udp_port
        self._core = Path(core).resolve()
        self._network = network
        self._secret = secret
        self.port = 0
        self.metric: NodeMetric | None = None
        self._rpc = ""
        self._proc: subprocess.Popen | None = None
        self._work: TemporaryDirectory | None = None
        self._lock = threading.RLock()

    def _options(self):
        work = Path(self._work.name)
        return dict(cwd=work, env=_environment(work), stdin=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def start(self) -> None:
        with self._lock:
            if not self._secret:
                raise RuntimeError("手动线路不可重复启动")
            try:
                self._work = TemporaryDirectory(prefix="pv-manual-")
                with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
                      socket.socket(socket.AF_INET, socket.SOCK_STREAM) as rpc):
                    udp.bind((_LOCAL, 0))
                    rpc.bind((_LOCAL, 0))
                    self.port = udp.getsockname()[1]
                    self._rpc = f"{_LOCAL}:{rpc.getsockname()[1]}"
                cmd = [
                    str(self._core), "--machine-id", str(uuid4()), "--hostname", "PV-Client-Manual",
                    "--network-name", self._network, "--ipv4", f"{self._local}/24",
                    "--no-tun", "--use-smoltcp", "--no-listener", "--private-mode", "true",
                    "--bind-device", "false", "--rpc-portal", self._rpc,
                    "--port-forward", f"udp://{_LOCAL}:{self.port}/{self._remote}:{self._remote_port}",
                    "--disable-p2p", "--disable-upnp", "--disable-udp-hole-punching",
                    "--disable-tcp-hole-punching", "--disable-sym-hole-punching",
                    "--disable-kcp-input", "--disable-quic-input",
                    *([] if self._endpoint.startswith("[") else ["--disable-ipv6"]),
                    "--stun-servers", "--stun-servers-v6", "--peers", *self._peers,
                ]
                options = self._options()
                options["env"]["ET_NETWORK_SECRET"] = self._secret
                self._proc = subprocess.Popen(cmd, **options, stdout=subprocess.DEVNULL)
            except BaseException:
                self.close()
                raise
            finally:
                self._secret = ""

    def alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def close(self) -> None:
        with self._lock:
            self._secret = ""
            self.port = 0
            proc, self._proc = self._proc, None
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1)
            finally:
                if self._work is not None:
                    self._work.cleanup()
                    self._work = None

    def _snapshot(self) -> list:
        with self._lock:
            if not self.alive():
                return []
            try:
                reply = subprocess.run(
                    [str(self._core.with_name("easytier-cli.exe")), "-p", self._rpc, "-v", "-o", "json", "peer"],
                    **self._options(), stdout=subprocess.PIPE, timeout=0.5,
                )
                pairs = json.loads(reply.stdout) if reply.returncode == 0 else None
                return pairs if isinstance(pairs, list) and self.alive() else []
            except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
                return []

    def confirmed(self) -> bool:
        self.metric = None
        pairs = self._snapshot()
        if active_relay_label(pairs, str(self._remote), self._peers) != self._endpoint:
            return False
        for pair in pairs:
            if not isinstance(pair, dict) or not isinstance(route := pair.get("route"), dict):
                return False
            if _route_ip(route) == self._remote and route.get("cost") != 2:
                return False
            peer = pair.get("peer")
            if peer is None:
                # In 2.6.4 a remote need_p2p overrides our disable_p2p for
                # indirect peers. Already connected relays are checked below.
                flags = route.get("feature_flag")
                if route.get("cost") == 1 or (isinstance(flags, dict) and flags.get("need_p2p")):
                    return False
                continue
            if (route.get("cost") != 1 or not isinstance(peer, dict)
                    or not isinstance(peer.get("conns"), list)):
                return False
            for conn in peer["conns"]:
                if not isinstance(conn, dict):
                    return False
                if conn.get("is_closed"):
                    continue
                tunnel = conn.get("tunnel")
                if (conn.get("is_client") is not True or not isinstance(tunnel, dict)
                        or not any(connector(tunnel.get(key)) in self._peers
                                   for key in ("remote_addr", "resolved_remote_addr"))):
                    return False
        # Reuse the verified snapshot. Polling the CLI a second time on every
        # health check adds process overhead and could read a different path.
        _, links = relay_snapshot(pairs, str(self._remote), (self._aliases,))
        self.metric = links.get(1)
        return True

    def node_metrics(self) -> dict[str, NodeMetric]:
        return measurements(self._snapshot(), self._aliases)
