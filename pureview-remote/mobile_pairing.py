"""Build Android pairing links without passing host configuration to the phone."""

import base64
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv4Network
import re

from PIL import Image

from cloud_errors import UserSyncError
from config import DEFAULT_EASYTIER_PEERS, AppConfig


_PRIVATE = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


@dataclass(frozen=True)
class PairingLinks:
    lan: tuple[str, ...] = field(default=(), repr=False)
    mesh: str = field(default="", repr=False)
    lan_error: str = ""
    mesh_error: str = ""


def _private_ipv4(host):
    if not isinstance(host, str):
        return False
    try:
        ip = IPv4Address(host)
    except ValueError:
        return False
    return str(ip) == host and any(ip in network for network in _PRIVATE)


def _spki_digest(value: str) -> bytes:
    """Accept only the canonical Base64 SHA-256 fingerprint from the running host."""
    if not isinstance(value, str) or len(value) != 44:
        return b""
    try:
        digest = base64.b64decode(value, validate=True)
    except ValueError:
        return b""
    if len(digest) != 32 or base64.b64encode(digest).decode("ascii") != value:
        return b""
    return digest


def pairing_security_code(value: str) -> str:
    """Display only. QR links and TLS verification retain the full fingerprint."""
    return _spki_digest(value)[:8].hex(" ", 2).upper()


def _android_pin(value):
    return base64.urlsafe_b64encode(_spki_digest(value)).decode("ascii").rstrip("=")


def _identity(config):
    pin, did, port = _android_pin(config.cert_spki_pin), config.device_id, config.port
    if not config.use_tls:
        raise UserSyncError("请先启用 HTTPS 并重新启动被控服务。")
    if not pin:
        raise UserSyncError("未获取到有效的证书指纹，请重新启动被控服务。")
    if not isinstance(did, str) or not re.fullmatch(r"[A-Za-z0-9]{4,32}", did):
        raise UserSyncError("设备码无效，请检查本机配置。")
    if type(port) is not int or not 1 <= port <= 65535:
        raise UserSyncError("被控端口无效，请检查本机配置。")
    return port, f"#pvpin={pin}&did={did.upper()}"


def _mesh_url(et, running, port, fragment):
    if not et.enabled or not running:
        raise UserSyncError("本机组网服务未启动，请启动 EasyTier 后重试。")
    if not set(DEFAULT_EASYTIER_PEERS).intersection(et.active_peers):
        raise UserSyncError("安卓内置组网需要默认节点，请在「节点设置」中恢复默认节点。")
    if et.target_ip != "10.126.126.1":
        raise UserSyncError("安卓内置组网目前只支持默认服务地址 10.126.126.1。")
    return f"https://{et.target_ip}:{port}/{fragment}&mesh=1"


@dataclass(frozen=True)
class MobileRecord:
    """Exactly one public mesh URL. Never accept a browser token as cloud data."""
    did: str
    payload: bytes = field(repr=False)

    @classmethod
    def from_host(cls, config, *, running):
        url = _mesh_url(config.easytier, running, *_identity(config))
        return cls(config.device_id.upper(), url.encode("utf-8"))

    def __post_init__(self):
        match = re.fullmatch(
            rb"https://10\.126\.126\.1:([1-9][0-9]{0,4})/#pvpin=([A-Za-z0-9_-]{43})&did=([A-Z0-9]{4,32})&mesh=1",
            self.payload,
        ) if isinstance(self.payload, bytes) else None
        if (not match or int(match[1]) > 65535 or match[3].decode("ascii") != self.did
                or base64.urlsafe_b64encode(base64.urlsafe_b64decode(match[2] + b"="))[:-1] != match[2]):
            raise UserSyncError("手机配对文件内容或设备码无效，已停止写入。")

    @property
    def name(self):
        return f"pvm1-{self.did}.pvlink"

    @property
    def copy_pattern(self):
        return re.compile(rf"pvm1-{self.did}(?:[- _.(].*)?\.pvlink", re.ASCII | re.IGNORECASE)

    def matches(self, name):
        return self.name == name

    def conflict(self, name):
        return self.copy_pattern.fullmatch(name) is not None

    def needs_update(self, previous):
        if previous is None:
            return True
        # Never replace an unrelated file even if its name happens to match.
        return MobileRecord(self.did, previous) != self


def pairing_links(config: AppConfig, state: dict) -> PairingLinks:
    """Use the live server's port and TLS pin. Never forward arbitrary state URLs."""
    try:
        port, fragment = _identity(config)
    except UserSyncError as error:
        return PairingLinks(lan_error=str(error), mesh_error=str(error))

    # A URI fragment never travels in the browser's HTTP request. Keep the
    # existing query token for LAN browser clients only.
    et, net, token = config.easytier, state["network"], state["pair_token"]
    lan, mesh = (), ""
    lan_error = mesh_error = ""
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{24}", token):
        lan_error = "未获取到有效的局域网配对令牌，请重新打开此窗口。"
    else:
        lan = tuple(dict.fromkeys(
            f"https://{ip}:{port}/?pair={token}{fragment}"
            for ip in net["lan_ips"] if _private_ipv4(ip) and ip != et.target_ip
        ))
        if not lan:
            lan_error = "未检测到局域网地址。请连接 Wi-Fi 或网线后重新打开此窗口。"

    try:
        mesh = _mesh_url(et, net["easytier_running"], port, fragment)
    except UserSyncError as error:
        mesh_error = str(error)
    return PairingLinks(lan, mesh, lan_error, mesh_error)


def qr_image(matrix: list[list[bool]], pixels: int) -> Image.Image:
    """Draw exact integer modules with a quiet zone of at least four modules."""
    size = len(matrix)
    scale = max(1, pixels // (size + 8))
    code = Image.new("L", (size, size))
    code.putdata([0 if bit else 255 for row in matrix for bit in row])
    image = Image.new("L", (max(pixels, size + 8),) * 2, 255)
    offset = (image.width - size * scale) // 2
    image.paste(code.resize((size * scale,) * 2, Image.Resampling.NEAREST), (offset, offset))
    return image
