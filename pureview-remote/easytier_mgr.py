"""EasyTier P2P mesh manager: binary discovery, one-click downloader, process lifecycle & live peer status."""

from __future__ import annotations

import asyncio
import ctypes
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import requests

from config import DEFAULT_CHINA_STUN_SERVERS, EASYTIER_DIR, EasyTierConfig
from mesh_runtime import stable_mesh_dir
from network_info import get_physical_lan_ip, has_proxy_tun_adapter, rewrite_peer_urls_bypass_fakeip
from node_metrics import NodeMetric, measurements
from paths import is_frozen

log = logging.getLogger("pureview.easytier")

GITHUB_RELEASE_WEB = "https://github.com/EasyTier/EasyTier/releases/latest"
GITHUB_RELEASE_API = "https://api.github.com/repos/EasyTier/EasyTier/releases/latest"
DOWNLOAD_MIRRORS = [
    "",                       # Direct GitHub official download
    "https://ghfast.top/",    # Domestic China GitHub acceleration mirror
    "https://gh-proxy.com/",  # Backup China mirror
]


def is_windows_admin() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_easytier_binaries(bin_dir: Path = EASYTIER_DIR) -> tuple[Path | None, Path | None]:
    """Frozen builds always use the packaged pair. Source checkouts can use local installs."""
    if is_frozen():
        folder = stable_mesh_dir(EASYTIER_DIR)
        core, cli = folder / "easytier-core.exe", folder / "easytier-cli.exe"
        return (core, cli) if core.is_file() and cli.is_file() else (None, None)

    from paths import DATA_DIR

    search_dirs = [bin_dir, DATA_DIR / "bin" / "easytier"]
    core: Path | None = None
    cli: Path | None = None
    for d in search_dirs:
        if core is None and (d / "easytier-core.exe").is_file():
            core = d / "easytier-core.exe"
        if cli is None and (d / "easytier-cli.exe").is_file():
            cli = d / "easytier-cli.exe"
    if core is None and (p := shutil.which("easytier-core")):
        core = Path(p)
    if cli is None and (p := shutil.which("easytier-cli")):
        cli = Path(p)
    return core, cli


def mesh_process_options(exe: Path) -> dict:
    """Keep the versioned binary folder read-only in use, including for CLI probes."""
    if not is_frozen():
        return {"cwd": str(exe.parent)} if exe.name == "easytier-core.exe" else {}
    # Any per-run files belong with the ephemeral bundle. Only the verified
    # helper's absolute path is stable, not the credentials or RPC state.
    system = os.environ.get("SystemRoot", r"C:\Windows")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ET_")}
    env["PATH"] = str(Path(system) / "System32")
    return {"cwd": str(EASYTIER_DIR), "env": env}


_flags_lock = threading.Lock()
_cached_flags = None


def _core_identity(core: Path) -> tuple:
    info = core.stat()
    return core, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _inspect_core_flags(core_exe: Path) -> set[str]:
    """Share one successful capability probe between the host and the viewer."""
    global _cached_flags
    if not is_frozen() or not core_exe.is_absolute():
        return _probe_core_flags(core_exe)
    # A launch and the first connection can overlap. Verify the selected
    # binary is still the same before using or publishing a positive result.
    with _flags_lock:
        try:
            identity = _core_identity(core_exe)
            if _cached_flags and _cached_flags[0] == identity:
                return set(_cached_flags[1])
            _cached_flags = None
            flags = _probe_core_flags(core_exe)
            if flags and _core_identity(core_exe) == identity:
                _cached_flags = identity, frozenset(flags)
                return flags
        except OSError:
            _cached_flags = None
    return set()


def prepare_mesh_runtime() -> None:
    """For a frozen client without a running host, prepare local tools off Tk."""
    if is_frozen():
        core, _ = find_easytier_binaries()
        if core is not None:
            _inspect_core_flags(core)


def _probe_core_flags(core_exe: Path) -> set[str]:
    """Detect supported CLI flags from `easytier-core --help`."""
    try:
        r = subprocess.run(
            [str(core_exe), "--help"],
            **mesh_process_options(core_exe),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode:
            return set()
        text = (r.stdout or "") + "\n" + (r.stderr or "")
        flags: set[str] = set()
        for candidate in (
            "--enable-kcp-proxy",
            "--multi-thread",
            "--rpc-portal",
            "--hostname",
            "--compression",
            "--no-tun",
            "--use-smoltcp",
            "--proxy-networks",
            "--default-protocol",
            "--need-p2p",
            "--private-mode",
            "--bind-device",
            "--stun-servers",
            "--disable-ipv6",
        ):
            if candidate in text:
                flags.add(candidate)
        return flags
    except Exception:
        return set()


def mesh_listener(phys_ip: str, dual_stack: bool, proxy_tun: bool, supported: set[str]) -> tuple[str, list[str]]:
    """Choose only EasyTier's transport binding. Never widen RPC or port forwards."""
    # In 2.6.4 an unspecified IPv4 listener also advertises public/direct
    # candidates and creates an optional IPv6 listener. Never expand on a
    # proxy TUN or a core that cannot reject foreign incoming networks.
    if dual_stack and not proxy_tun and "--private-mode" in supported:
        return "0.0.0.0", ["--private-mode", "true"]
    return phys_ip, []


def _http_get(url: str, timeout: int = 30, headers: dict | None = None) -> requests.Response:
    """HTTP GET with automatic proxy/direct fallback for domestic networks."""
    hdrs = {"User-Agent": "PureView-Remote/1.0"}
    if headers:
        hdrs.update(headers)
    last_exc: Exception | None = None
    # Try default (respecting Windows proxy) first, then direct without proxy
    for trust_env in (True, False):
        try:
            sess = requests.Session()
            sess.trust_env = trust_env
            r = sess.get(url, headers=hdrs, timeout=timeout, allow_redirects=True)
            r.raise_for_status()
            return r
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"请求失败 ({url}): {last_exc}")


def _resolve_latest_asset() -> tuple[str, str, str]:
    """Resolve (tag, asset_name, asset_url) via GitHub web redirect (no API rate limit), with API fallback."""
    # Method 1: GitHub web redirect -> .../releases/tag/vX.Y.Z (never rate-limited)
    try:
        r = _http_get(GITHUB_RELEASE_WEB, timeout=20)
        final_url = str(r.url).rstrip("/")
        if "/releases/tag/" in final_url:
            tag = final_url.split("/releases/tag/")[-1]
            asset_name = f"easytier-windows-x86_64-{tag}.zip"
            asset_url = f"https://github.com/EasyTier/EasyTier/releases/download/{tag}/{asset_name}"
            return tag, asset_name, asset_url
    except Exception as exc:
        log.debug("Web redirect version lookup failed, trying API: %s", exc)

    # Method 2: GitHub REST API fallback
    resp = _http_get(GITHUB_RELEASE_API, timeout=20, headers={"Accept": "application/vnd.github+json"})
    release = resp.json()
    tag = str(release.get("tag_name", "latest"))
    for asset in release.get("assets") or []:
        name = str(asset.get("name", ""))
        low = name.lower()
        if "windows" in low and ("x86_64" in low or "amd64" in low) and low.endswith(".zip") and "gui" not in low:
            return tag, name, str(asset.get("browser_download_url", ""))
    raise RuntimeError(f"未在 EasyTier {tag} 发布页找到 Windows x86_64 核心压缩包")


def download_easytier(
    dest_dir: Path = EASYTIER_DIR,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[Path, Path]:
    """Download the latest official EasyTier Windows x86_64 release zip and extract binaries."""
    def _log(msg: str) -> None:
        log.info(msg)
        if progress_cb:
            progress_cb(msg)

    _log("正在查询 EasyTier 官方最新版本...")
    tag, asset_name, asset_url = _resolve_latest_asset()

    zip_bytes = b""
    last_err: Exception | None = None
    for prefix in DOWNLOAD_MIRRORS:
        dl_url = f"{prefix}{asset_url}" if prefix else asset_url
        label = "官方直连" if not prefix else f"加速镜像 ({prefix.strip('/')})"
        _log(f"正在下载 EasyTier {tag} ({asset_name}) [{label}]...")
        try:
            r = _http_get(dl_url, timeout=120)
            if len(r.content) > 500_000 and r.content[:2] == b"PK":
                zip_bytes = r.content
                break
            raise RuntimeError("返回内容不是有效的 ZIP 文件")
        except Exception as exc:
            last_err = exc
            _log(f"  {label}失败，尝试下一个线路: {exc}")

    if not zip_bytes:
        raise RuntimeError(f"所有线路下载 EasyTier 失败: {last_err}")

    _log(f"下载完成 ({len(zip_bytes) / (1024 * 1024):.1f} MB)，正在解压核心文件...")
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            fname = Path(info.filename).name
            if fname.lower() in ("easytier-core.exe", "easytier-cli.exe", "wintun.dll", "packet.dll"):
                target = dest_dir / fname
                target.write_bytes(zf.read(info))
                extracted.append(fname)

    core = dest_dir / "easytier-core.exe"
    cli = dest_dir / "easytier-cli.exe"
    if not core.is_file():
        raise RuntimeError("解压后未找到 easytier-core.exe")

    (dest_dir / "version.txt").write_text(tag, encoding="utf-8")
    _log(f"EasyTier {tag} 已就绪（提取: {', '.join(extracted)}）")
    return core, cli


def _pick_free_port(preferred: int, fallback_start: int, count: int = 80, *,
                    host: str = "0.0.0.0", udp: bool = False, exclude: int | None = None) -> int:
    """The mesh shares one TCP/UDP listener port. RPC only needs loopback TCP."""
    for port in dict.fromkeys([preferred, *range(fallback_start, fallback_start + count)]):
        if port == exclude:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
                tcp.bind((host, port))
                if udp:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagram:
                        datagram.bind((host, port))
                return port
        except OSError:
            continue
    raise OSError("无法为 EasyTier 分配可用的本机端口")


@dataclass
class EasyTierStatus:
    installed: bool = False
    running: bool = False
    external_instance: bool = False
    is_admin: bool = False
    version: str = ""
    ipv4: str = ""
    network_name: str = ""
    network_secret: str = ""
    peers: list[str] = field(default_factory=list)
    connected_peers: list[dict] = field(default_factory=list)
    connected_connectors: int = 0
    total_connectors: int = 0
    note: str = ""
    last_error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class EasyTierManager:
    """Manages the embedded `easytier-core.exe` P2P virtual LAN node."""

    def __init__(self, config: EasyTierConfig, bin_dir: Path = EASYTIER_DIR) -> None:
        self.config = config.sanitize()
        self.bin_dir = bin_dir
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task | None = None
        self._log_tail: list[str] = []
        self._last_error: str = ""
        self._external_running: bool = False
        self._active_rpc_port: int = self.config.rpc_port
        self._node_aliases: dict[str, str] = {}

    def build_command(self, core_exe: Path) -> list[str]:
        cfg = self.config.sanitize()
        supported = _inspect_core_flags(core_exe)
        phys_ip = get_physical_lan_ip() or "0.0.0.0"
        proxy_tun = has_proxy_tun_adapter()
        peers = cfg.active_peers
        resolved_peers = rewrite_peer_urls_bypass_fakeip(peers, phys_ip=phys_ip if phys_ip != "0.0.0.0" else "")
        self._node_aliases = dict(zip(peers, resolved_peers))
        self._active_rpc_port = _pick_free_port(cfg.rpc_port, 15888, host="127.0.0.1")
        bind_ip, private_args = mesh_listener(phys_ip, cfg.no_tun and cfg.dual_stack, proxy_tun, supported)
        listen_port = _pick_free_port(11010, 11020, host=bind_ip, udp=True, exclude=self._active_rpc_port)

        cmd: list[str] = [
            str(core_exe),
            "--network-name", cfg.network_name,
            "--network-secret", cfg.network_secret,
            # Older builds sometimes saved the IP of an unrelated GUI node in
            # ipv4. In no-TUN mode bind the service address clients actually use.
            "--ipv4", f"{cfg.target_ip}/24",
            "-l", f"tcp://{bind_ip}:{listen_port}",
            "-l", f"udp://{bind_ip}:{listen_port}",
            *private_args,
        ]
        # Never silently fall back to creating a TUN adapter if --help failed.
        if cfg.no_tun:
            cmd += ["--no-tun", "--use-smoltcp"]
        for peer in resolved_peers:
            cmd += ["--peers", peer]
        # Only enable KCP proxy in TUN mode; in no-tun smoltcp port-forward mode KCP proxy breaks forwarding
        if cfg.enable_kcp and not cfg.no_tun and "--enable-kcp-proxy" in supported:
            cmd.append("--enable-kcp-proxy")
        # EasyTier attempts direct links by default. --need-p2p would override
        # the explicit --disable-p2p on a peer's manual relay-only path.
        if "--default-protocol" in supported:
            cmd += ["--default-protocol", "udp"]
        # Use China domestic STUN servers so Clash/VPN proxies never poison NAT classification into unpunchable Symmetric!
        if "--stun-servers" in supported:
            cmd += ["--stun-servers"] + list(DEFAULT_CHINA_STUN_SERVERS)
        if proxy_tun:
            # Avoid selecting a proxy's virtual adapter as the physical uplink.
            if cfg.no_tun and "--bind-device" in supported:
                cmd += ["--bind-device", "false"]
            if "--disable-ipv6" in supported:
                cmd.append("--disable-ipv6")
        elif "--bind-device" in supported:
            cmd += ["--bind-device", "true"]
        if "--multi-thread" in supported:
            cmd.append("--multi-thread")
        if cfg.no_tun or "--rpc-portal" in supported:
            cmd += ["--rpc-portal", f"127.0.0.1:{self._active_rpc_port}"]
        if "--hostname" in supported:
            cmd += ["--hostname", "PureView-PC"]
        return cmd

    def node_metrics(self) -> dict[str, NodeMetric]:
        proc = self._proc
        if not proc or proc.returncode is not None:
            return {}
        rows = self._query_cli_json("peer", verbose=True)
        if proc is not self._proc or proc.returncode is not None:
            return {}
        return measurements(rows, self._node_aliases)

    def _query_cli_json(self, subcmd: str, rpc_port: int | None = None, *, verbose=False) -> dict | list | None:
        _, cli_exe = find_easytier_binaries(self.bin_dir)
        if not cli_exe:
            return None
        port = rpc_port if rpc_port is not None else self._active_rpc_port
        try:
            cmd = [str(cli_exe), "-p", f"127.0.0.1:{port}", *(["-v"] if verbose else []), "-o", "json", subcmd]
            r = subprocess.run(
                cmd,
                **mesh_process_options(cli_exe),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1.2 if verbose else 2,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout)
        except Exception:
            pass
        return None

    def _detect_external_easytier(self) -> str | None:
        """Only explicit TUN setups may use an existing node on the configured RPC port."""
        node = self._query_cli_json("node", rpc_port=self.config.rpc_port)
        if isinstance(node, dict):
            ip = str(node.get("ipv4_addr") or node.get("ipv4") or "").split("/")[0].strip()
            if ip:
                return ip
        return None

    async def start(self) -> bool:
        self._last_error = ""
        if not self.config.enabled or not self.config.auto_start:
            return False
        if self._proc is not None and self._proc.returncode is None:
            return True

        core_exe, _ = await asyncio.to_thread(find_easytier_binaries, self.bin_dir)
        if not core_exe:
            self._last_error = "未检测到 EasyTier 核心文件（请先运行「下载EasyTier组件.bat」或 python easytier_mgr.py --download）"
            log.warning(self._last_error)
            return False

        # A reachable RPC service is not evidence that it joined this device's
        # private network. Always start our own credentialed userspace node.
        self._external_running = False
        if not self.config.no_tun:
            ext_ip = await asyncio.to_thread(self._detect_external_easytier)
            if ext_ip == self.config.target_ip:
                self._external_running = True
                self._active_rpc_port = self.config.rpc_port
                log.info("Using existing EasyTier TUN node at %s.", ext_ip)
                return True
            if not is_windows_admin():
                self._last_error = "EasyTier 虚拟网卡模式需要管理员权限（或保持默认无网卡模式即可免管理员启动）"
                log.warning(self._last_error)
                return False

        self._log_tail.clear()
        try:
            # --help and peer DNS resolution can take several seconds.
            cmd = await asyncio.to_thread(self.build_command, core_exe)
            log.info("Starting EasyTier P2P mesh (network=%s, ipv4=%s)", self.config.network_name, self.config.target_ip)
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                **mesh_process_options(core_exe),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self._stderr_task = asyncio.create_task(self._drain_output(), name="easytier-log")
            # Wait briefly to verify process did not immediately crash (e.g. WinTun error)
            await asyncio.sleep(1.2)
            if self._proc.returncode is not None:
                tail = " | ".join(self._log_tail[-3:]) or f"exit code {self._proc.returncode}"
                self._last_error = f"EasyTier 启动失败: {tail}"
                log.error(self._last_error)
                self._proc = None
                return False
            return True
        except Exception as exc:
            self._last_error = f"EasyTier 启动异常: {exc}"
            log.exception(self._last_error)
            return False

    async def _drain_output(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._log_tail.append(text)
                    if len(self._log_tail) > 40:
                        self._log_tail.pop(0)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def stop(self) -> None:
        self._external_running = False
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
            except ProcessLookupError:
                pass
        if self._stderr_task:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
            self._stderr_task = None

    async def restart(self, new_config: EasyTierConfig | None = None) -> bool:
        if new_config is not None:
            self.config = new_config.sanitize()
        await self.stop()
        return await self.start()

    @property
    def is_running(self) -> bool:
        """Use the existing process state without running CLI diagnostics."""
        proc = self._proc
        return (proc is not None and proc.returncode is None) or self._external_running

    def get_status(self) -> EasyTierStatus:
        core_exe, _ = find_easytier_binaries(self.bin_dir)
        installed = core_exe is not None
        ver_file = self.bin_dir / "version.txt"
        version = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else ""
        admin = is_windows_admin()
        running = self.is_running

        connected_peers: list[dict] = []
        connected_connectors = 0
        total_connectors = len(self.config.peers)
        active_ip = self.config.target_ip
        if running:
            if not self.config.no_tun:
                node = self._query_cli_json("node")
                if isinstance(node, dict):
                    nip = str(node.get("ipv4_addr") or node.get("ipv4") or "").split("/")[0].strip()
                    if nip:
                        active_ip = nip
            conn_data = self._query_cli_json("connector")
            if isinstance(conn_data, list):
                total_connectors = len(conn_data) or total_connectors
                for item in conn_data:
                    if isinstance(item, dict) and str(item.get("status", "")).lower() == "connected":
                        connected_connectors += 1
            peers_data = self._query_cli_json("peer")
            if isinstance(peers_data, list):
                for p in peers_data:
                    if not isinstance(p, dict):
                        continue
                    # Count public server peers too as live connectivity proof
                    host_p = str(p.get("hostname") or "")
                    if host_p.startswith("PublicServer_") and connected_connectors == 0:
                        connected_connectors = 1
                    connected_peers.append({
                        "ipv4": str(p.get("ipv4") or "").split("/")[0],
                        "hostname": host_p,
                        "cost": str(p.get("cost") or ""),
                        "lat_ms": str(p.get("lat_ms") or ""),
                        "tunnel_proto": str(p.get("tunnel_proto") or ""),
                    })

        if not self.config.enabled:
            note = "EasyTier 外网组网已关闭"
        elif not installed:
            note = "尚未下载 EasyTier 核心文件（请先运行「下载EasyTier组件.bat」）"
        elif running:
            if connected_connectors > 0:
                note = f"已连入公网打洞节点 ({connected_connectors}/{max(1, total_connectors)}) · 直连优先，可使用中继"
            else:
                note = "正在连接公网打洞节点（局域网已可直接连接；若持续未连入可点 ⚙️ 换节点）"
        elif self._last_error:
            note = self._last_error
        elif not self.config.no_tun and not admin:
            note = "需以管理员身份启动以拉起虚拟网卡"
        else:
            note = "EasyTier 未启动"

        return EasyTierStatus(
            installed=installed,
            running=running,
            external_instance=self._external_running,
            is_admin=admin,
            version=version,
            ipv4=active_ip if (installed and self.config.enabled) else "",
            network_name=self.config.network_name,
            network_secret=self.config.network_secret,
            peers=list(self.config.peers),
            connected_peers=connected_peers,
            connected_connectors=connected_connectors,
            total_connectors=total_connectors,
            note=note,
            last_error=self._last_error,
        )


def main() -> None:
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
    parser = argparse.ArgumentParser(description="EasyTier 核心组件下载与状态检查")
    parser.add_argument("--download", action="store_true", help="从 GitHub 官方发布页下载最新 Windows x86_64 EasyTier")
    parser.add_argument("--status", action="store_true", help="查看本地 EasyTier 安装状态")
    args = parser.parse_args()

    if args.download:
        core, cli = download_easytier(progress_cb=print)
        print(f"[成功] 核心路径: {core}")
        if cli.is_file():
            print(f"[成功] CLI 路径: {cli}")
    else:
        core, cli = find_easytier_binaries()
        print("easytier-core:", core or "未安装")
        print("easytier-cli :", cli or "未安装")
        print("管理员权限   :", "是" if is_windows_admin() else "否")


if __name__ == "__main__":
    main()
