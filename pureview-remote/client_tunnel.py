"""Embedded zero-admin LAN + EasyTier Native UDP tunnel & Native SDL2 Viewer launcher."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Callable

import access_keys
from config import DEFAULT_CHINA_STUN_SERVERS, DEFAULT_EASYTIER_PEERS
from easytier_mgr import find_easytier_binaries
from lan_discovery import discover_host_on_lan
from network_info import get_physical_lan_ip, has_proxy_tun_adapter, rewrite_peer_urls_bypass_fakeip
from pairing import derive_easytier_credentials, format_device_id, normalize_device_id
from paths import RESOURCE_DIR, is_frozen
from tls_cert import get_der_spki_pin
from udp_proto import C_HELLO, MAGIC, S_HELLO_OK, disable_udp_connreset

log = logging.getLogger("pureview.client_tunnel")


def _launch_viewer(cmd: list[str], auth_code: str, password_mode: bool, device_id: str) -> subprocess.Popen:
    """Give only the viewer a read handle. Windowed PyInstaller apps have no sys.stdin."""
    payload = json.dumps({
        "auth_code": auth_code, "password_mode": password_mode, "device_id": device_id,
    }, ensure_ascii=False).encode("utf-8")
    # Keep the entire message below the default pipe capacity, even before spawn.
    if len(payload) > 2048:
        raise ValueError("连接凭据过长")
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(payload)
        if os.name == "nt":
            import msvcrt
            handle = msvcrt.get_osfhandle(reader.fileno())
            info = subprocess.STARTUPINFO()
            info.lpAttributeList = {"handle_list": [handle]}
            os.set_handle_inheritable(handle, True)
            kwargs = {"startupinfo": info}
        else:
            handle = reader.fileno()
            kwargs = {"pass_fds": (handle,)}
        return subprocess.Popen(
            [*cmd, "--auth-pipe", str(handle)], close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kwargs,
        )


def _find_free_port(start: int, count: int = 80, udp: bool = False) -> int:
    sock_type = socket.SOCK_DGRAM if udp else socket.SOCK_STREAM
    for port in range(start, start + count):
        with socket.socket(socket.AF_INET, sock_type) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return start


def _fetch_server_spki_pin(host: str, port: int, timeout: float = 3.0) -> str:
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, port), timeout=timeout) as raw_sock:
            with ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
                der_cert = tls_sock.getpeercert(binary_form=True)
        if not der_cert:
            return ""
        return get_der_spki_pin(der_cert)
    except Exception:
        return ""


def _parse_direct_address(raw: str, default_port: int = 8443) -> tuple[str, int] | None:
    s = str(raw or "").strip()
    if not s or " " in s:
        return None
    for prefix in ("https://", "http://"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):].split("/")[0]
    if s.startswith("[") and "]" in s:
        host, rest = s[1:].split("]", 1)
        port = int(rest[1:]) if rest.startswith(":") and rest[1:].isdigit() else default_port
        return host, port
    if ":" in s and s.count(":") == 1:
        host, pstr = s.split(":", 1)
        if pstr.isdigit() and ("." in host or host == "localhost"):
            return host, int(pstr)
    if "." in s:
        try:
            ipaddress.ip_address(s)
            return s, default_port
        except ValueError:
            if any(c.isalpha() for c in s):
                return s, default_port
    return None


def _probe_udp_hello(host: str, udp_port: int, timeout: float = 1.2) -> bool:
    """Stateless native UDP readiness probe (retries once so EasyTier smoltcp binds UDP socket on first packet)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    disable_udp_connreset(sock)
    sock.settimeout(min(0.45, timeout / 2.0))
    try:
        import time as _time
        end_t = _time.monotonic() + timeout
        while _time.monotonic() < end_t:
            try:
                sock.sendto(MAGIC + bytes([C_HELLO]), (host, udp_port))
                data, _ = sock.recvfrom(64)
                if len(data) >= 3 and data[:2] == MAGIC and data[2] == S_HELLO_OK:
                    return True
            except (socket.timeout, ConnectionResetError):
                continue
            except OSError:
                return False
        return False
    finally:
        sock.close()


class EasyTierClientTunnel:
    """Connects to a remote PureView Host via Direct IP, LAN (<200ms), or EasyTier Native UDP (40+ Mbps)."""

    def __init__(
        self,
        device_id: str,
        auth_code: str,
        peers: list[str] | None = None,
        remote_ip: str = "10.126.126.1",
        remote_port: int = 8443,
        use_tls: bool = True,
        enable_kcp: bool = False,
        latency_first: bool = True,
        on_status: Callable[[str, str], None] | None = None,
        password_mode: bool = False,
    ) -> None:
        self.raw_target = str(device_id or "").strip()
        self.device_id = normalize_device_id(device_id)
        self.password_mode = password_mode
        self.auth_code = str(auth_code or "") if password_mode else str(auth_code or "").strip()
        self.peers = list(peers) if peers else list(DEFAULT_EASYTIER_PEERS)
        self.remote_ip = remote_ip
        self.remote_port = remote_port
        self.remote_udp_port = remote_port + 1
        self.use_tls = use_tls
        self.latency_first = latency_first
        self.on_status = on_status

        self._proc: subprocess.Popen | None = None
        self._viewer_proc: subprocess.Popen | None = None
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self.connect_host: str = "127.0.0.1"
        self.local_tcp_port: int = 0
        self.local_udp_port: int = 0
        self.rpc_port: int = 0
        self.spki_pin: str = ""
        self.connected: bool = False
        self.link_summary: str = ""
        self.is_direct_lan: bool = False

    def _emit(self, state: str, msg: str) -> None:
        if self.on_status:
            self.on_status(state, msg)

    def start(self, auto_open_window: bool = True) -> None:
        self.stop()
        self._stop_evt.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(auto_open_window,),
            name="easytier-client-tunnel",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self.connected = False
        vp = self._viewer_proc
        self._viewer_proc = None
        if vp is not None and vp.poll() is None:
            try:
                vp.terminate()
            except Exception:
                pass
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
        self._thread = None

    def open_window(self) -> bool:
        """Launch the 100% Native Non-Browser SDL2 Direct3D11 Remote Viewer window."""
        if not self.local_udp_port:
            return False
        if self._viewer_proc is not None and self._viewer_proc.poll() is None:
            return True

        base_label = format_device_id(self.device_id) if self.device_id else self.connect_host
        is_relay_mode = False
        if self.is_direct_lan:
            mode_tag = "局域网直连"
        elif "P2P" in self.link_summary:
            mode_tag = "P2P直连"
        elif self.link_summary:
            mode_tag = "国内中继"
            is_relay_mode = True
        else:
            mode_tag = ""
        label = f"{base_label}·{mode_tag}" if mode_tag else base_label
        base_args = [
            "--host", self.connect_host,
            "--port", str(self.local_udp_port),
            "--name", socket.gethostname(),
            "--label", label,
        ]
        if is_relay_mode:
            base_args.append("--relay")
        if is_frozen():
            cmd = [sys.executable, "--viewer"] + base_args
        else:
            cmd = [sys.executable, str(RESOURCE_DIR / "native_viewer.py")] + base_args

        expected_id = "" if _parse_direct_address(self.raw_target, self.remote_port) else self.device_id
        try:
            self._viewer_proc = _launch_viewer(cmd, self.auth_code, self.password_mode, expected_id)
        except (OSError, ValueError):
            self._emit("error", "无法启动原生窗口或传递连接凭据，请重新连接。")
            return False
        return True

    def open_browser_window(self) -> bool:
        """Optional fallback: open the web client in default browser."""
        if self.password_mode or not self.local_tcp_port:
            return False
        scheme = "https" if self.use_tls else "http"
        host_fmt = f"[{self.connect_host}]" if ":" in self.connect_host else self.connect_host
        host_name = urllib.parse.quote(socket.gethostname())
        webbrowser.open(f"{scheme}://{host_fmt}:{self.local_tcp_port}/#name={host_name}")
        return True

    def _query_cli_json(self, subcmd: str):
        _, cli = find_easytier_binaries()
        if not cli or not self.rpc_port:
            return None
        try:
            r = subprocess.run(
                [str(cli), "-p", f"127.0.0.1:{self.rpc_port}", "-o", "json", subcmd],
                capture_output=True,
                text=True,
                timeout=2,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout)
        except Exception:
            pass
        return None

    def _inspect_easytier_progress(self) -> tuple[bool, bool, bool, str]:
        peers = self._query_cli_json("peer")
        has_pub = False
        found_target = False
        is_p2p = False
        summary = ""
        if isinstance(peers, list):
            for p in peers:
                if not isinstance(p, dict):
                    continue
                hn = str(p.get("hostname") or "")
                ip = str(p.get("ipv4") or "")
                if hn.startswith("PublicServer_"):
                    has_pub = True
                if hn.startswith("PureView") or ip.startswith("10.126.126.1"):
                    found_target = True
                    cost_raw = str(p.get("cost") or "")
                    if cost_raw == "p2p":
                        is_p2p = True
                        cost = "P2P 点对点直连 (原生 UDP)"
                    else:
                        cost = f"国内中继({cost_raw})·原生 UDP"
                    lat = f"{p.get('lat_ms')} ms" if p.get("lat_ms") else "-"
                    proto = p.get("tunnel_proto") or "udp"
                    summary = f"{cost} · {lat} · {proto}"
        if not has_pub:
            conns = self._query_cli_json("connector")
            if isinstance(conns, list):
                has_pub = any(isinstance(c, dict) and str(c.get("status", "")).lower() == "connected" for c in conns)
        return has_pub, found_target, is_p2p, summary

    def _run(self, auto_open_window: bool) -> None:
        # Path 0: Direct IP / Domain input (e.g. 192.168.1.5)
        direct = _parse_direct_address(self.raw_target, self.remote_port)
        if direct is not None:
            host, port = direct
            udp_port = port + 1
            self._emit("connecting", f"正在原生 UDP 直连 {host}:{udp_port}...")
            if _probe_udp_hello(host, udp_port, timeout=2.5):
                self.connect_host = host
                self.local_tcp_port = port
                self.local_udp_port = udp_port
                self.is_direct_lan = True
                self.connected = True
                self.link_summary = f"直接原生 UDP 连接 ({host}:{udp_port})"
                self._emit("connected", f"已直连 {host}（原生 UDP 满速零缓冲）")
                if auto_open_window:
                    self.open_window()
                while not self._stop_evt.is_set():
                    self._stop_evt.wait(1.0)
                return
            self._emit("error", f"无法直连 {host}:{udp_port}（请确认对方运行新版且防火墙放行 UDP {udp_port}）")
            return

        # Path 1: Fast Same-LAN UDP Broadcast Discovery (< 600ms, 1000Mbps direct native UDP!)
        self._emit("connecting", f"正在局域网快速探测设备 {format_device_id(self.device_id)}...")
        lan_found = discover_host_on_lan(self.device_id, timeout=0.6)
        if lan_found and not self._stop_evt.is_set():
            lan_ip, lan_port, lan_tls = lan_found
            lan_udp = lan_port + 1
            if _probe_udp_hello(lan_ip, lan_udp, timeout=1.2):
                self.connect_host = lan_ip
                self.local_tcp_port = lan_port
                self.local_udp_port = lan_udp
                self.use_tls = lan_tls
                self.is_direct_lan = True
                self.connected = True
                self.link_summary = f"同局域网原生 UDP 满速直连 ({lan_ip})"
                self._emit("connected", f"局域网秒连成功 · {self.link_summary}")
                if auto_open_window:
                    self.open_window()
                while not self._stop_evt.is_set():
                    self._stop_evt.wait(1.0)
                return

        # Path 2: Cross-Internet EasyTier Native UDP Port-Forward (41+ Mbps, zero smoltcp TCP choke!)
        core, _ = find_easytier_binaries()
        if core is None:
            self._emit("error", "未找到内置 EasyTier 核心文件")
            return

        if self.password_mode:
            try:
                mesh_pin = access_keys.password_pin(access_keys.password_key(self.auth_code, self.device_id))
            except ValueError:
                self._emit("error", "无效的连接密码或设备码。")
                return
        else:
            mesh_pin = self.auth_code
        net_name, net_secret = derive_easytier_credentials(self.device_id, mesh_pin)
        self.connect_host = "127.0.0.1"
        self.local_tcp_port = _find_free_port(18443, udp=False)
        self.local_udp_port = _find_free_port(18444, udp=True)
        self.rpc_port = _find_free_port(15890, udp=False)
        p2p_listen_port = _find_free_port(11110, udp=True)
        phys_ip = get_physical_lan_ip() or "0.0.0.0"
        proxy_tun = has_proxy_tun_adapter()
        resolved_peers = rewrite_peer_urls_bypass_fakeip(self.peers, phys_ip=phys_ip if phys_ip != "0.0.0.0" else "")

        cmd = [
            str(core),
            "-d",
            "--no-tun",
            "--use-smoltcp",
            "-l", f"udp://{phys_ip}:{p2p_listen_port}",
            "-l", f"tcp://{phys_ip}:{p2p_listen_port}",
            "--default-protocol", "udp",
            "--need-p2p",
            "--stun-servers", *DEFAULT_CHINA_STUN_SERVERS,
            "--network-name", net_name,
            "--network-secret", net_secret,
            "--rpc-portal", f"127.0.0.1:{self.rpc_port}",
            "--hostname", f"PV-Client-{socket.gethostname()[:16]}",
            # Primary: 41+ Mbps zero-bloat Native UDP channel!
            "--port-forward", f"udp://127.0.0.1:{self.local_udp_port}/{self.remote_ip}:{self.remote_udp_port}",
            # Secondary: TCP channel kept only for optional browser fallback
            "--port-forward", f"tcp://127.0.0.1:{self.local_tcp_port}/{self.remote_ip}:{self.remote_port}",
        ]
        if proxy_tun:
            cmd.append("--disable-ipv6")
        else:
            cmd += ["--bind-device", "true"]
        for peer in resolved_peers:
            cmd += ["--peers", peer]
        if self.latency_first:
            cmd.append("--latency-first")
        cmd.append("--multi-thread")

        self._emit("connecting", "正在连接国内高速打洞节点建立原生 UDP 通道...")
        try:
            self._proc = subprocess.Popen(
                cmd,
                cwd=str(core.parent),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            self._emit("error", f"EasyTier 启动失败: {exc}")
            return

        attempts = 0
        while not self._stop_evt.is_set():
            if self._proc is None or self._proc.poll() is not None:
                self._emit("error", "EasyTier 隧道异常退出，请重试")
                return
            attempts += 1
            if _probe_udp_hello("127.0.0.1", self.local_udp_port, timeout=1.0):
                _, _, is_p2p, summary = self._inspect_easytier_progress()
                # Quiet P2P punch window: avoid saturating relay with video before EasyTier finishes NAT hole-punching!
                if not is_p2p and not self._stop_evt.is_set():
                    self._emit("connecting", "已连上目标电脑，正在静默完成 P2P 直连打洞（最多等 10 秒以获超低延迟）...")
                    for wait_i in range(10):
                        if self._stop_evt.is_set():
                            return
                        self._stop_evt.wait(1.0)
                        _, _, is_p2p, summary = self._inspect_easytier_progress()
                        if is_p2p:
                            break
                        if wait_i == 4:
                            self._emit("connecting", f"仍在尝试 NAT4 穿透打洞 ({wait_i + 1}/10s)...")

                self.connected = True
                self.link_summary = summary or "EasyTier 原生 UDP 通道已连通"
                self._emit("connected", f"已连通设备 {format_device_id(self.device_id)} · {self.link_summary}")
                if auto_open_window:
                    self.open_window()
                break

            if attempts % 3 == 0:
                has_pub, found_target, _, summary = self._inspect_easytier_progress()
                if found_target:
                    self._emit("connecting", f"已发现目标电脑 ({summary or '已握手'})，正在打通原生 UDP 视频通道...")
                elif has_pub:
                    self._emit(
                        "connecting",
                        f"已连入国内高速节点，正在寻找目标电脑 {format_device_id(self.device_id)}（请确认双方都已升级最新版且授权码一致）...",
                    )
                elif attempts >= 9:
                    self._emit(
                        "connecting",
                        "打洞节点连接较慢，仍在重试（可点右上角「⚙️ 节点设置」配置备用节点）...",
                    )
            self._stop_evt.wait(0.6)

        while not self._stop_evt.is_set() and self._proc is not None and self._proc.poll() is None:
            self._stop_evt.wait(5.0)
            if self._stop_evt.is_set():
                break
            _, found_target, _, summary = self._inspect_easytier_progress()
            if found_target and summary and summary != self.link_summary:
                self.link_summary = summary
                self._emit("connected", f"已连通设备 {format_device_id(self.device_id)} · {summary}")

        if not self._stop_evt.is_set():
            self.connected = False
            self._emit("stopped", "远程隧道已断开")
