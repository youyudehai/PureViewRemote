"""Embedded zero-admin LAN + EasyTier Native UDP tunnel & Native SDL2 Viewer launcher."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from multiprocessing.connection import Pipe
from pathlib import Path
from typing import Callable

import access_keys
from config import DEFAULT_CHINA_STUN_SERVERS, DEFAULT_EASYTIER_PEERS
from easytier_mgr import _inspect_core_flags, find_easytier_binaries, mesh_listener, mesh_process_options
from lan_discovery import discover_host_on_lan
from link_route import UNKNOWN_ROUTE, active_relay_label, inspect_peers
from node_metrics import NodeMetric, measurements, relay_caption
from network_info import get_physical_lan_ip, has_proxy_tun_adapter, rewrite_peer_urls_bypass_fakeip
from pairing import derive_easytier_credentials, format_device_id, normalize_device_id
from paths import RESOURCE_DIR, is_frozen
from relay_control import RelayControl
from route_channel import RouteChannel
from stream_size import RESOLUTION_MODES
from udp_proto import C_HELLO, MAGIC, S_HELLO_OK, disable_udp_connreset

log = logging.getLogger("pureview.client_tunnel")

MESH_TIMEOUT = 30.0
RESUME_MESH_TIMEOUT = 12.0
INITIAL_ROUTE_TIMEOUT = 0.45
DIRECT_RECHECK_WINDOW = 2.0


def _client_ip(target: str, previous: str = "") -> str:
    # With DHCP the first device to join may claim the host's .1 address.
    # EasyTier would then forward to its own OS instead of across the mesh.
    remote = ipaddress.IPv4Interface(target).ip
    network = ipaddress.IPv4Network((remote, 24), strict=False)
    return secrets.choice([str(ip) for ip in network.hosts() if ip != remote and str(ip) != previous])


def _launch_viewer(cmd: list[str], auth_code: str, password_mode: bool, device_id: str,
                   session_handle: int | None = None, *, account_seed: str | None = None,
                   account_trust: dict[str, str] | None = None, account_resume: bool = False) -> subprocess.Popen:
    """Pass credentials and the optional lifecycle pipe via explicit inherited handles."""
    access_keys.validate_account_options(account_seed is not None, account_trust, account_resume)
    if account_seed is not None:
        if auth_code or password_mode:
            raise ValueError("账号连接不能混用其他凭据")
        credentials = {"account_seed": account_seed, "device_id": device_id}
        if account_trust is not None:
            credentials["account_trust"] = account_trust
        if account_resume:
            credentials["account_resume"] = True
    else:
        credentials = {"auth_code": auth_code, "password_mode": password_mode, "device_id": device_id}
    payload = json.dumps(credentials, ensure_ascii=False).encode("utf-8")
    # Keep the entire message below the default pipe capacity, even before spawn.
    if len(payload) > 2048:
        raise ValueError("连接凭据过长")
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(payload)
        handles = [] if session_handle is None else [session_handle]
        if session_handle is not None:
            cmd = [*cmd, "--session-pipe", str(session_handle)]
        if os.name == "nt":
            import msvcrt
            handle = msvcrt.get_osfhandle(reader.fileno())
        else:
            handle = reader.fileno()
        return _spawn_viewer([*cmd, "--auth-pipe", str(handle)], [handle, *handles])


def _spawn_viewer(cmd, handles):
    if os.name == "nt":
        info = subprocess.STARTUPINFO()
        info.lpAttributeList = {"handle_list": handles}
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        kwargs = {"startupinfo": info}
    else:
        kwargs = {"pass_fds": tuple(handles)}
    return subprocess.Popen(cmd, close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            **kwargs)


def _prepare_viewer(cmd):
    """Load the viewer while the mesh starts. No destination or credential is sent yet."""
    parent, child = Pipe()
    try:
        with child:
            handle = child.fileno()
            return _spawn_viewer([*cmd, "--standby", str(handle)], [handle]), parent
    except Exception:
        parent.close()
        raise


def _activate_viewer(pipe, args, device_id, seed):
    # Only the trusted flow may use the standby process. Transfer the actual
    # loopback endpoint after HELLO (a TCP fallback changes the local port).
    payload = json.dumps(dict(args=args, device_id=device_id, account_seed=seed, account_resume=True),
                         ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > 4096:
        raise ValueError("启动参数过长")
    pipe.send_bytes(payload)


def _find_free_port(start: int, count: int = 80, udp: bool = False, *, listener: bool = False) -> int:
    address = "0.0.0.0" if listener else "127.0.0.1"
    protocols = (socket.SOCK_DGRAM, socket.SOCK_STREAM) if listener else (
        socket.SOCK_DGRAM if udp else socket.SOCK_STREAM,
    )
    for port in range(start, start + count):
        try:
            for protocol in protocols:
                with socket.socket(socket.AF_INET, protocol) as s:
                    s.bind((address, port))
            return port
        except OSError:
            continue
    raise OSError("没有可用的本机端口")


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
    """Only accept a readiness reply from the requested address and port."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        disable_udp_connreset(sock)
        try:
            sock.connect((host, udp_port))
        except (OSError, OverflowError):
            return False
        deadline = time.monotonic() + timeout
        # The local forwarder often comes up just after our first HELLO.
        # Probe it promptly, then back off to normal pacing while routing.
        loopback = host == "127.0.0.1"
        interval = 0.1 if loopback else 0.4
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(min(interval, remaining))
            interval = 0.2 if loopback else 0.4
            try:
                sock.send(MAGIC + bytes([C_HELLO]))
                if sock.recv(64) == MAGIC + bytes([S_HELLO_OK]):
                    return True
            except (socket.timeout, ConnectionResetError):
                continue
            except OSError:
                return False
        return False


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
        on_status: Callable[[str, str], None] | None = None,
        password_mode: bool = False,
        dual_stack: bool = True,
        resolution_mode: str = "remote",
        *,
        files_only: bool = False,
        resolution_override: bool = False,
        account_seed: str | None = None,
        account_mesh: str | None = None,
        account_trust: dict[str, str] | None = None,
        account_resume: bool = False,
        on_account_trusted: Callable[[], None] | None = None,
        account_started: float | None = None,
    ) -> None:
        self.files_only = files_only
        if files_only and (account_seed is not None or account_mesh is not None or not auth_code):
            raise ValueError("请使用连接密码或授权码进行文件传输")
        self.raw_target = str(device_id or "").strip()
        self.device_id = normalize_device_id(device_id)
        self._account_mode = account_seed is not None or account_mesh is not None
        access_keys.validate_account_options(self._account_mode, account_trust, account_resume)
        if self._account_mode:
            if (not isinstance(account_seed, str) or not re.fullmatch("[0-9a-f]{64}", account_seed)
                    or not isinstance(account_mesh, str) or not re.fullmatch("[0-9a-f]{24}", account_mesh)
                    or device_id != self.device_id or not re.fullmatch("[A-Z0-9]{4,32}", self.device_id)
                    or type(remote_port) is not int or not 1 <= remote_port <= 65534
                    or auth_code != "" or password_mode):
                raise ValueError("同账号连接凭据无效，请从同步设备重新连接。")
        self._account_seed, self._account_mesh = account_seed, account_mesh
        self._account_trust = dict(account_trust) if account_trust is not None else None
        self._account_resume = account_resume
        self._account_started = account_started if self._account_mode else None
        self._first_frame_label = ""
        self._prepared = None
        self._on_account_trusted = on_account_trusted if account_trust is not None else None
        self.password_mode = password_mode
        self.dual_stack = dual_stack
        self.resolution_mode = resolution_mode if resolution_mode in RESOLUTION_MODES else "remote"
        self.resolution_override = resolution_override and resolution_mode in RESOLUTION_MODES
        self.auth_code = str(auth_code or "") if password_mode else str(auth_code or "").strip()
        self.peers = list(peers) if peers else list(DEFAULT_EASYTIER_PEERS)
        self._active_nodes: list[str] = []
        self._node_aliases: dict[str, str] = {}
        self._relay_label = ""
        self._next_label_check = 0.0
        self.remote_ip = remote_ip
        self.remote_port = remote_port
        self.remote_udp_port = remote_port + 1
        self.use_tls = use_tls
        self.on_status = on_status

        self._proc: subprocess.Popen | None = None
        self._viewer_proc: subprocess.Popen | None = None
        self._viewer_lock = threading.Lock()
        self._session_pipe = None
        self._relays: RelayControl | None = None
        self._auth_reported = False
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self.connect_host: str = "127.0.0.1"
        self.local_tcp_port: int = 0
        self.local_udp_port: int = 0
        self.rpc_port: int = 0
        self.connected: bool = False
        self.link_summary: str = ""
        self.is_direct_lan: bool = False
        self._mode = ""
        self._channel: RouteChannel | None = None

    def _emit(self, state: str, msg: str) -> None:
        if self.on_status and not self._stop_evt.is_set():
            self.on_status(state, msg)

    def start(self, auto_open_window: bool = True) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._auth_reported = False
        self._thread = threading.Thread(
            target=self._worker,
            args=(auto_open_window,),
            name="easytier-client-tunnel",
            daemon=True,
        )
        self._thread.start()

    def cancel(self) -> None:
        # Never join the worker from Tk while it is posting a status to Tk.
        self._stop_evt.set()
        self.connected = False

    def stop(self) -> None:
        self.cancel()
        if self._thread and threading.current_thread() is not self._thread:
            self._thread.join(timeout=5.0)

    @staticmethod
    def _terminate(proc: subprocess.Popen | None) -> None:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    def _worker(self, auto_open_window: bool) -> None:
        try:
            self._run(auto_open_window)
        except Exception as exc:
            # An exception from Popen may contain sensitive command arguments.
            log.warning("Tunnel startup or monitoring failed (%s)", type(exc).__name__)
            if not self._stop_evt.is_set():
                self._emit("error", "连接未完成，请检查本机可用端口、节点设置和目标地址后重试。")
        finally:
            self.cancel()
            with self._viewer_lock:
                self._discard_prepared()
                self._account_seed = self._account_mesh = self._account_trust = None
                self._on_account_trusted = None
                viewer, self._viewer_proc = self._viewer_proc, None
                pipe, self._session_pipe = self._session_pipe, None
            if pipe is not None:
                with pipe:
                    if viewer is not None and viewer.poll() is None:
                        try:
                            # Let the viewer send C_DISCONNECT before closing the mesh.
                            pipe.send_bytes(b"X")
                            viewer.wait(timeout=0.75)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
            self._terminate(viewer)
            if self._relays is not None:
                self._relays.close()
                self._relays = None
            self._terminate(self._proc)
            self._proc = None
            if self._channel is not None:
                self._channel.close()
                self._channel = None

    def _discard_prepared(self):
        if self._prepared is not None:
            proc, pipe = self._prepared
            self._prepared = None
            pipe.close()
            self._terminate(proc)

    def _prepare_resume(self):
        if self._prepared or not self._account_resume or self._stop_evt.is_set() or not is_frozen():
            return
        try:
            self._prepared = _prepare_viewer([sys.executable, "--viewer"])
        except (OSError, ValueError):
            # Optional overlap. The regular launch path is still available.
            pass

    def open_window(self) -> bool:
        """One viewer per connection. An exited viewer ends this session."""
        try:
            with self._viewer_lock:
                if not self.local_udp_port or self._stop_evt.is_set():
                    return False
                if self._viewer_proc is not None:
                    return self._viewer_proc.poll() is None
                self._start_viewer()
                return True
        except (OSError, ValueError):
            self._emit("error", "无法启动原生窗口或传递连接凭据，请重新连接。")
            self.cancel()
            return False

    def _start_viewer(self) -> None:
        if self.files_only:
            from settings_bridge import _launch, send
            parent, child = Pipe()
            self._session_pipe = parent
            with child:
                self._viewer_proc = _launch(child.fileno(), "--viewer-files")
            send(parent, dict(host=self.connect_host, port=self.local_tcp_port, lan=self.is_direct_lan,
                              device="" if _parse_direct_address(self.raw_target) else self.device_id,
                              files_only=True, login=dict(secret=self.auth_code, password=self.password_mode)))
            return
        if self._account_mode and (not self._account_seed or self.is_direct_lan or self.connect_host != "127.0.0.1"):
            raise ValueError("同账号连接需要通过内置组网。")
        base_label = format_device_id(self.device_id) if self.device_id else self.connect_host
        if self.is_direct_lan:
            mode_tag = "局域网直连"
        else:
            mode_tag = {"direct": "P2P直连", "relay": "中继"}.get(self._mode, UNKNOWN_ROUTE)
        label = f"{base_label}·{mode_tag}" if mode_tag else base_label
        base_args = [
            "--host", self.connect_host,
            "--port", str(self.local_udp_port),
            "--name", socket.gethostname(),
            "--label", label,
            "--resolution-mode", self.resolution_mode,
        ]
        if self.local_tcp_port:
            base_args += ["--files-port", str(self.local_tcp_port)]
            if self.is_direct_lan:
                base_args.append("--files-lan")
        if self.resolution_override:
            base_args.append("--resolution-override")
        if self._channel and self._channel.name:
            base_args += ["--route-channel", self._channel.name]
            if self._relays:
                if not self._relays.adaptive:
                    base_args.append("--no-alternate")
                for caption in self._relays.captions:
                    base_args += ["--relay-option", caption]
                if self._relays.enabled_mask:
                    base_args += ["--relay-enabled", str(self._relays.enabled_mask)]
        if self._mode == "relay":
            base_args.append("--relay")
        if is_frozen():
            cmd = [sys.executable, "--viewer"] + base_args
        else:
            cmd = [sys.executable, str(RESOURCE_DIR / "native_viewer.py")] + base_args

        expected_id = "" if _parse_direct_address(self.raw_target, self.remote_port) else self.device_id
        if self._prepared is not None:
            viewer, parent = self._prepared
            if viewer.poll() is None and self._account_resume and not self._stop_evt.is_set():
                try:
                    _activate_viewer(parent, base_args, expected_id, self._account_seed)
                except (OSError, ValueError):
                    pass
                else:
                    self._account_seed = self._prepared = None
                    self._session_pipe, self._viewer_proc = parent, viewer
                    return
            self._discard_prepared()
            if self._stop_evt.is_set():
                return
        parent, child = Pipe()
        try:
            with child:
                viewer = _launch_viewer(cmd, self.auth_code, self.password_mode, expected_id,
                                        child.fileno(), account_seed=self._account_seed,
                                        account_trust=self._account_trust, account_resume=self._account_resume)
                self._account_seed = None
        except Exception:
            parent.close()
            raise
        self._session_pipe = parent
        self._viewer_proc = viewer

    def _viewer_active(self) -> bool:
        """Drain a final authentication success even if the user closed immediately."""
        if self._stop_evt.is_set():
            return False
        proc = self._viewer_proc
        if proc is None:
            return True  # Tunnel-only clients may open the viewer later.
        exit_code = proc.poll()
        pipe = self._session_pipe
        if pipe is not None:
            try:
                while pipe.poll():
                    data = pipe.recv_bytes(8)
                    if self._stop_evt.is_set():
                        return False
                    if data == b"N" and self._account_resume and not self._auth_reported:
                        self._emit("account_rejected", "信任已失效，请通过 OneDrive 重新验证。")
                        self.cancel()
                        return False
                    if (data == b"A" or data == b"T" and self._account_trust is not None) and not self._auth_reported:
                        self._auth_reported = True
                        callback, self._on_account_trusted = self._on_account_trusted, None
                        self._account_trust = None
                        if data == b"T" and callback is not None:
                            try:
                                callback()
                            except Exception as exc:
                                # A local persistence failure must not drop a verified session.
                                log.warning("Could not save device trust (%s)", type(exc).__name__)
                        self._emit("authenticated", f"已通过远端验证 · {self.link_summary}")
                    elif self._auth_reported and len(data) == 7 and data[:1] == b"F":
                        if self._account_started is not None:
                            elapsed = int.from_bytes(data[1:], "big") - round(self._account_started * 1000)
                            if 0 <= elapsed <= round((time.perf_counter() - self._account_started) * 1000) + 2:
                                self._account_started = None
                                method = "信任快连" if self._account_resume else "同账号"
                                self._first_frame_label = f"{method} · 连接到首帧 {elapsed} ms"
                                self._emit("first_frame", f"{self._first_frame_label} · {self.link_summary}")
                    elif exit_code is None and self._auth_reported and self._relays:
                        self._relays.message(data, pipe.send_bytes, time.monotonic())
                if exit_code is None and self._auth_reported and self._relays:
                    self._relays.tick(pipe.send_bytes, time.monotonic())
            except (EOFError, OSError):
                pass  # Pipe closure can precede process exit.
        if exit_code is not None:
            self.connected = False
            if self._stop_evt.is_set():
                return False
            if exit_code:
                # Windows exception codes can be signed. Never log the command
                # line, device identity or contents of the session pipe.
                code = f"0x{exit_code & 0xFFFFFFFF:08X}"
                log.warning("Remote viewer exited unexpectedly (%s)", code)
                window = "文件传输" if self.files_only else "远控"
                self._emit("error", f"{window}窗口异常退出，连接已断开。请反馈错误码 {code}。")
            else:
                self._emit("stopped", "文件传输已断开。" if self.files_only else "远控窗口已关闭，连接已断开。")
            self.cancel()
            return False
        return not self._stop_evt.is_set()

    def _hold_direct(self, auto_open: bool) -> None:
        if auto_open and not self.open_window():
            return
        while self._viewer_active():
            self._stop_evt.wait(0.1)

    def open_browser_window(self) -> bool:
        """Optional fallback: open the web client in default browser."""
        if self.files_only or self.password_mode or self._account_mode or not self.local_tcp_port:
            return False
        scheme = "https" if self.use_tls else "http"
        host_fmt = f"[{self.connect_host}]" if ":" in self.connect_host else self.connect_host
        host_name = urllib.parse.quote(socket.gethostname())
        webbrowser.open(f"{scheme}://{host_fmt}:{self.local_tcp_port}/#name={host_name}")
        return True

    def _query_cli_json(self, subcmd: str, timeout: float = 1.0, *, verbose: bool = False):
        _, cli = find_easytier_binaries()
        if not cli or not self.rpc_port:
            return None
        try:
            r = subprocess.run(
                [str(cli), "-p", f"127.0.0.1:{self.rpc_port}", *(["-v"] if verbose else []), "-o", "json", subcmd],
                **mesh_process_options(cli),
                capture_output=True,
                encoding="utf-8", errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout)
        except Exception:
            pass
        return None

    def node_metrics(self) -> dict[str, NodeMetric]:
        """Called by the diagnostics worker. Never block playback on an extra query."""
        proc = self._proc
        if not self.connected or not proc or proc.poll() is not None or self._stop_evt.is_set():
            return {}
        relays = self._relays
        if relays and relays.selected:
            return relays.node_metrics()
        rows = self._query_cli_json("peer", timeout=1.2, verbose=True)
        if proc is not self._proc or self._stop_evt.is_set():
            return {}
        return measurements(rows, self._node_aliases)

    def _run(self, auto_open_window: bool) -> None:
        if self._account_mode:
            # LAN broadcast replies don't authenticate a device. Even on the
            # same subnet use the host's private mesh for every account login.
            if not self._account_seed or not self._account_mesh:
                self._emit("error", "同账号连接已过期，请从同步设备重新连接。")
                return
            self._join_mesh(auto_open_window)
            return
        # Path 0: Direct IP / Domain input (e.g. 192.168.1.5)
        direct = _parse_direct_address(self.raw_target, self.remote_port)
        if direct is not None:
            host, port = direct
            udp_port = port + 1
            self._emit("connecting", f"正在原生 UDP 直连 {host}:{udp_port}...")
            if _probe_udp_hello(host, udp_port, timeout=2.5):
                if self._stop_evt.is_set():
                    return
                self.connect_host = host
                self.local_tcp_port = port
                self.local_udp_port = udp_port
                self.is_direct_lan = True
                self.connected = True
                self.link_summary = f"直接原生 UDP 连接 ({host}:{udp_port})"
                self._emit("connected", f"直连通道就绪 · {host} · 原生 UDP")
                self._hold_direct(auto_open_window)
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
                if self._stop_evt.is_set():
                    return
                self.connect_host = lan_ip
                self.local_tcp_port = lan_port
                self.local_udp_port = lan_udp
                self.use_tls = lan_tls
                self.is_direct_lan = True
                self.connected = True
                self.link_summary = f"局域网 UDP 直连 ({lan_ip})"
                self._emit("connected", f"通道就绪 · {self.link_summary}")
                self._hold_direct(auto_open_window)
                return

        if self._stop_evt.is_set():
            return

        self._join_mesh(auto_open_window)

    def _join_mesh(self, auto_open_window: bool) -> None:
        core, _ = find_easytier_binaries()
        if core is None:
            self._emit("error", "未找到内置 EasyTier 核心文件")
            return

        if self._account_mode:
            # The mesh name depends only on the device ID. The host supplied
            # its already-derived mesh secret separately from the signing seed.
            name, _ = derive_easytier_credentials(self.device_id, "")
            self._connect_mesh(core, name, self._account_mesh, auto_open_window)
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
        self._connect_mesh(core, net_name, net_secret, auto_open_window)

    def _inspect_easytier_progress(self, deadline: float, *, check_connector: bool = True,
                                   quick_recheck: bool = False):
        def query(command):
            left = deadline - time.monotonic()
            if self._stop_evt.is_set() or left < 0.05:
                return None
            return self._query_cli_json(command, timeout=min(left, 1.0))

        public, found, direct, summary = inspect_peers(query("peer"), self.remote_ip)
        # Early route checks must not count as extra adaptive quality samples.
        adaptive = (not quick_recheck and self._auth_reported and self._relays is not None and self._relays.adaptive
                    and not check_connector)
        if direct or not found or summary == UNKNOWN_ROUTE:
            self._relay_label = ""
            self._next_label_check = 0.0
            if adaptive:
                self._relays.observe(None, time.monotonic())
        elif self.connected and not check_connector and self._active_nodes:
            # The normal peer table's latency-first estimate may be for a
            # different route. Identify the actual shortest-hop next hop,
            # only after launch. Never postpone a working initial connection.
            now = time.monotonic()
            if (adaptive or now >= self._next_label_check) and deadline - now >= 0.1 and not self._stop_evt.is_set():
                rows = self._query_cli_json("peer", timeout=min(0.6, deadline-now), verbose=True)
                if adaptive:
                    self._relays.observe(rows, time.monotonic())
                actual = active_relay_label(rows, self.remote_ip, self._active_nodes)
                self._relay_label = relay_caption(actual, self._node_aliases)
                self._next_label_check = now + (5.0 if self._relay_label else 2.0)
            pieces = [p for p in summary.split(" · ") if not p.startswith("预估 ")]
            if self._relay_label:
                pieces.insert(1, self._relay_label)
            summary = " · ".join(pieces)
        if check_connector and not (public or found):
            connectors = query("connector")
            if isinstance(connectors, list):
                public = any(isinstance(c, dict) and str(c.get("status")).casefold() in ("connected", "0")
                             for c in connectors)
        return public, found, direct, summary

    def _start_mesh(self, core: Path, name: str, secret: str, local_ip: str, phys_ip: str,
                    proxy_tun: bool, peers: list[str], tcp_retry: bool, supported: set[str]) -> None:
        self._active_nodes = list(peers)
        self._relay_label = ""
        self._next_label_check = 0.0
        # The second attempt gets new sockets as well as a different virtual IP.
        shift = 20 if tcp_retry else 0
        self.connect_host = "127.0.0.1"
        self.local_tcp_port = _find_free_port(18443 + shift)
        self.local_udp_port = _find_free_port(18444 + shift, udp=True)
        self.rpc_port = _find_free_port(15890 + shift)
        listen = _find_free_port(11110 + shift, listener=True)
        bind_ip, private_args = mesh_listener(phys_ip, self.dual_stack, proxy_tun, supported)
        # EasyTier 2.6.4's default LeastHop first retains direct links, then
        # minimizes cumulative link latency across equal-hop relay paths.
        # Global --latency-first can prefer a relay over an available P2P link.
        cmd = [
            str(core), "--ipv4", f"{local_ip}/24", "--no-tun", "--use-smoltcp",
            "-l", f"udp://{bind_ip}:{listen}", "-l", f"tcp://{bind_ip}:{listen}",
            *private_args,
            "--default-protocol", "tcp" if tcp_retry else "udp",
            "--stun-servers", *DEFAULT_CHINA_STUN_SERVERS,
            "--network-name", name,
            "--rpc-portal", f"127.0.0.1:{self.rpc_port}",
            "--hostname", f"PV-Client-{socket.gethostname()[:16]}",
            "--port-forward", f"udp://127.0.0.1:{self.local_udp_port}/{self.remote_ip}:{self.remote_udp_port}",
            "--port-forward", f"tcp://127.0.0.1:{self.local_tcp_port}/{self.remote_ip}:{self.remote_port}",
            "--bind-device", "false" if proxy_tun else "true", "--multi-thread",
        ]
        if proxy_tun:
            cmd.append("--disable-ipv6")
        for peer in peers:
            cmd += ["--peers", peer]
        options = mesh_process_options(core)
        if self._account_mode:
            env = {k: v for k, v in options.get("env", os.environ).items() if not k.upper().startswith("ET_")}
            options["env"] = dict(env, ET_NETWORK_SECRET=secret)
        else:
            cmd += ["--network-secret", secret]
        self._proc = subprocess.Popen(
            cmd, **options, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _connect_mesh(self, core: Path, name: str, secret: str, auto_open: bool) -> None:
        self._emit("connecting", "正在建立跨网连接，优先尝试 P2P 直连…")
        phys_ip = get_physical_lan_ip() or "0.0.0.0"
        proxy = has_proxy_tun_adapter()
        supported = _inspect_core_flags(core) if self.dual_stack and not proxy else set()
        peers = rewrite_peer_urls_bypass_fakeip(self.peers, phys_ip=phys_ip if phys_ip != "0.0.0.0" else "")
        # Only retry through TCP connectors explicitly present in the user's
        # node list. EasyTier still carries native UDP over that transport.
        backup = [peer for peer in peers if peer.lower().startswith("tcp://")]
        profiles = [peers, backup] if backup else [peers]
        start = time.monotonic()
        budget = RESUME_MESH_TIMEOUT if self._account_resume else MESH_TIMEOUT
        local_ip = ""
        saw_node = saw_host = False
        previous_hint = ""
        for index, nodes in enumerate(profiles):
            if self._stop_evt.is_set():
                return
            if index:
                self._terminate(self._proc)
                self._proc = None
                if self._stop_evt.is_set():
                    return
                self._emit("connecting", "首轮未连通，改用已配置的 TCP 节点重试，仍优先直连…")
            deadline = start + budget * (index + 1) / len(profiles)
            local_ip = _client_ip(self.remote_ip, local_ip)
            self._node_aliases = {original: actual for original, actual in zip(self.peers, peers)
                                  if actual in nodes}
            try:
                self._start_mesh(core, name, secret, local_ip, phys_ip, proxy, nodes, bool(index), supported)
            except OSError:
                self._emit("error", "EasyTier 无法启动，请检查内置组件和本机可用端口。")
                return
            if not index and auto_open:
                self._prepare_resume()
            # Don't block HELLO on diagnostic CLI subprocesses in the first
            # two seconds of a resume. UDP readiness still gates every launch.
            next_inspect = time.monotonic() + 2.0 if self._account_resume else 0.0
            if self._account_resume and not auto_open:
                # Idle preparation only needs HELLO, not CLI snapshots.
                next_inspect = float("inf")
            while not self._stop_evt.is_set() and (left := deadline - time.monotonic()) > 0:
                if self._proc.poll() is not None:
                    if index + 1 < len(profiles):
                        break
                    self._emit("error", "EasyTier 启动后退出，请检查节点和本机端口是否可用。")
                    return
                if _probe_udp_hello(self.connect_host, self.local_udp_port, min(1.0, left)):
                    self._relays = RelayControl(
                        core, name, secret, local_ip, self.remote_ip, self.remote_udp_port,
                        self.local_udp_port, self.peers, dict(zip(self.peers, peers)),
                    )
                    self._mesh_ready(auto_open, start + budget)
                    return
                if time.monotonic() >= next_inspect and not self._stop_evt.is_set():
                    probe_deadline = min(deadline, time.monotonic() + 0.35) if self._account_resume else deadline
                    public, found, _, summary = self._inspect_easytier_progress(probe_deadline)
                    saw_node |= public
                    saw_host |= found
                    next_inspect = time.monotonic() + 2.0
                    if found:
                        hint = f"已找到对端（{summary}），等待视频通道响应"
                    elif public:
                        hint = "已接入组网节点，等待被控电脑加入同一网络"
                    else:
                        hint = "正在连接组网节点"
                    seconds = max(0, round(start + budget - time.monotonic()))
                    hint = f"{'TCP 重试 · ' if index else ''}{hint} · 剩余约 {seconds} 秒"
                    if previous_hint != hint and not self._stop_evt.is_set():
                        self._emit("connecting", hint)
                        previous_hint = hint
                self._stop_evt.wait(min(0.05 if self._account_resume else 0.2, max(0, deadline - time.monotonic())))
        if self._stop_evt.is_set():
            return
        if self._account_resume:
            self._emit("account_unreachable", "快连未能找到被控电脑，请检查网络或通过 OneDrive 重新验证。")
            return
        if saw_host:
            reason = f"组网已发现对端，但 UDP {self.remote_udp_port} 未响应。请检查被控服务和两端端口设置。"
        elif saw_node and self._account_mode:
            reason = "节点已连接，未找到被控电脑。请确认被控服务正在运行，并检查两端节点设置。"
        elif saw_node:
            method = "连接密码" if self.password_mode else "授权码"
            reason = f"节点已连接，未找到被控电脑。请核对设备码、{method}、被控服务和两端节点设置。"
        else:
            reason = "未能确认组网节点在线。请检查网络，或在两端设置相同的可用节点后重试。"
        self._emit("error", f"连接超时 · {reason}")

    @staticmethod
    def _route_mode(direct: bool, summary: str) -> str:
        if not summary or summary == UNKNOWN_ROUTE:
            return ""
        return "direct" if direct else "relay"

    def _mesh_ready(self, auto_open: bool, deadline: float) -> None:
        if self.files_only:
            if self._relays:
                self._relays.close()
                self._relays = None
            self.connected, self.link_summary = True, "文件传输"
            self._emit("connected", "文件通道就绪，正在验证…")
            self._hold_direct(auto_open)
            return
        # UDP HELLO succeeded. Take one bounded snapshot for the initial video
        # profile, then let the viewer start while EasyTier keeps trying P2P.
        if self._stop_evt.is_set():
            return
        now = time.monotonic()
        _, found, direct, summary = self._inspect_easytier_progress(
            min(deadline, now + (0.15 if self._account_resume else INITIAL_ROUTE_TIMEOUT)), check_connector=False)
        if self._stop_evt.is_set():
            return
        mode = self._route_mode(direct, summary) if found else ""
        recheck_until = min(deadline, now + DIRECT_RECHECK_WINDOW) if mode != "direct" else now
        self._channel = RouteChannel()
        self._set_route(mode, summary if mode else UNKNOWN_ROUTE)
        if auto_open and not self.open_window():
            return
        pending = ""
        next_route_check = time.monotonic() + (2.5 if mode == "direct" else 0.25)
        published = True
        selected = 0
        automatic = True
        while self._viewer_active():
            # Continue to keep the original automatic mesh warm. Its route
            # observations must never overwrite a confirmed manual selection.
            if self._relays and (selected, automatic) != (self._relays.selected, self._relays.automatic):
                selected, automatic = self._relays.selected, self._relays.automatic
                pending = ""
                if selected:
                    self._relay_label = self._relays.captions[selected - 1]
                    mode = "自动中继" if automatic else "手动中继"
                    self._set_route("relay", f"{mode} · {self._relay_label}")
                    next_route_check = time.monotonic() + 2.5
                else:
                    self._relay_label = self._mode = ""
                    self._channel.publish("")
                    published = False
                    next_route_check = self._next_label_check = 0.0
            if selected:
                if automatic and time.monotonic() >= next_route_check:
                    # Look for recovered P2P or an alternate relay on the
                    # standby mesh without replacing the live window title.
                    rows = self._query_cli_json("peer", timeout=0.6, verbose=True)
                    self._relays.observe(rows, time.monotonic())
                    next_route_check = time.monotonic() + 2.5
                self._stop_evt.wait(0.1)
                continue
            if self._proc.poll() is not None:
                self.connected = False
                self._emit("stopped", "远程隧道已断开，请重新连接。")
                return
            remaining = next_route_check - time.monotonic()
            if remaining > 0:
                self._stop_evt.wait(min(0.1, remaining) if self._viewer_proc is not None else remaining)
                continue
            now = time.monotonic()
            quick = now < recheck_until and self._mode != "direct"
            _, found, direct, summary = self._inspect_easytier_progress(
                now + (INITIAL_ROUTE_TIMEOUT if quick else 1.0), check_connector=False, quick_recheck=quick)
            if not self._viewer_active():
                return
            if self._relays and self._relays.selected:
                continue
            next_route_check = time.monotonic() + (0.45 if quick else 2.5)
            candidate = self._route_mode(direct, summary) if found else ""
            if not candidate or self._stop_evt.is_set():
                # Clear the last node on a failed snapshot. Preserve the video
                # profile until a route change is confirmed by two samples.
                if published:
                    self._channel.publish("")
                    published = False
                pending = ""
                continue
            # Require consecutive samples before changing the shared video profile.
            if candidate != self._mode and self._mode and pending != candidate:
                self._channel.publish("")
                published = False
                pending = candidate
                continue
            pending = ""
            if candidate != self._mode or summary != self.link_summary:
                self._set_route(candidate, summary)
            elif not published:
                self._channel.publish(candidate, self._relay_label if candidate == "relay" else "")
            published = True

    def _set_route(self, mode: str, summary: str) -> None:
        self._mode, self.link_summary = mode, summary
        self._channel.publish(mode, self._relay_label if mode == "relay" else "")
        self.connected = True
        title = self._first_frame_label or f"通道就绪 · {format_device_id(self.device_id)}"
        self._emit("connected", f"{title} · {summary}")
