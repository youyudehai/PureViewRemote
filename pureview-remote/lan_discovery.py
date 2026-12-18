"""Zero-server UDP broadcast LAN discovery so two PCs on the same Wi-Fi/LAN connect in <200ms."""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import threading
import time

from network_info import _discover_lan_ips
from pairing import normalize_device_id

log = logging.getLogger("pureview.lan_discovery")

LAN_DISCOVERY_PORT = 54329


def _device_tag(device_id: str) -> str:
    did = normalize_device_id(device_id)
    return hashlib.sha256(f"pureview-lan-v1:{did}".encode("utf-8")).hexdigest()[:16]


class LanDiscoveryResponder:
    """Host-side lightweight UDP listener that replies only when queried with our Device ID hash."""

    def __init__(self, device_id: str, service_port: int, use_tls: bool = True) -> None:
        self.device_id = normalize_device_id(device_id)
        self.service_port = service_port
        self.use_tls = use_tls
        self._stop_evt = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", LAN_DISCOVERY_PORT))
            sock.settimeout(0.5)
            self._sock = sock
        except OSError as exc:
            log.debug("LAN discovery responder bind skipped: %s", exc)
            return

        self._thread = threading.Thread(target=self._loop, name="lan-discovery", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _loop(self) -> None:
        expected_tag = _device_tag(self.device_id)
        sock = self._sock
        if sock is None:
            return
        while not self._stop_evt.is_set():
            try:
                data, addr = sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                msg = json.loads(data.decode("utf-8", errors="ignore"))
                if msg.get("cmd") != "pv_discover":
                    continue
                if msg.get("tag") != expected_tag:
                    continue
                lan_ips = _discover_lan_ips()
                # Prefer LAN IP on the same subnet as requester if available
                reply_ip = lan_ips[0] if lan_ips else ""
                req_prefix = ".".join(addr[0].split(".")[:3])
                for ip in lan_ips:
                    if ip.startswith(req_prefix + "."):
                        reply_ip = ip
                        break
                if not reply_ip:
                    continue
                resp = json.dumps({
                    "cmd": "pv_here",
                    "tag": expected_tag,
                    "ip": reply_ip,
                    "port": self.service_port,
                    "tls": self.use_tls,
                    "hostname": socket.gethostname(),
                }).encode("utf-8")
                sock.sendto(resp, addr)
            except Exception:
                continue


def discover_host_on_lan(device_id: str, timeout: float = 0.6) -> tuple[str, int, bool] | None:
    """Broadcast a LAN probe for device_id. Returns (ip, port, use_tls) if found on local network."""
    tag = _device_tag(device_id)
    payload = json.dumps({"cmd": "pv_discover", "tag": tag}).encode("utf-8")
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.15)
        # Send to global broadcast + each local /24 subnet broadcast
        targets = {"255.255.255.255"}
        for ip in _discover_lan_ips():
            parts = ip.split(".")
            if len(parts) == 4:
                targets.add(f"{parts[0]}.{parts[1]}.{parts[2]}.255")
        deadline = time.monotonic() + timeout
        for _ in range(2):
            for bcast in targets:
                try:
                    sock.sendto(payload, (bcast, LAN_DISCOVERY_PORT))
                except OSError:
                    pass
            while time.monotonic() < deadline:
                try:
                    data, addr = sock.recvfrom(512)
                    msg = json.loads(data.decode("utf-8", errors="ignore"))
                    if msg.get("cmd") == "pv_here" and msg.get("tag") == tag:
                        ip = str(msg.get("ip") or addr[0])
                        port = int(msg.get("port") or 8443)
                        use_tls = bool(msg.get("tls", True))
                        sock.close()
                        return ip, port, use_tls
                except socket.timeout:
                    break
                except Exception:
                    continue
        sock.close()
    except Exception:
        pass
    return None
