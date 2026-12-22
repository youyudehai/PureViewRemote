"""Persistent configuration for PureView Remote (原画远控)."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import tempfile
import threading
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import device_history
from access_keys import valid_public_key
from pairing import (
    derive_easytier_credentials,
    generate_auth_code,
    generate_device_id,
    make_connect_token,
    normalize_device_id,
)
from paths import DATA_DIR, RESOURCE_DIR

_SAVE_LOCK = threading.RLock()

BASE_DIR = RESOURCE_DIR
CONFIG_PATH = DATA_DIR / "config.json"
CERTS_DIR = DATA_DIR / "certs"
EASYTIER_DIR = RESOURCE_DIR / "bin" / "easytier"

# Shared bootstrap endpoints. Actual reachability and capacity depend on the network.
DEFAULT_EASYTIER_PEERS = [
    "udp://183.230.36.171:11010",
    "tcp://183.230.36.171:11010",
]
# Operator permits transit but does not promise video throughput. Old installs
# used this by default. Only a fresh, explicit local selection opts back in.
SHANGHAI_RELAY = "tcp://225284.xyz:11010"

# China domestic STUN servers: prevents Clash/VPN proxies from corrupting STUN NAT type into unpunchable Symmetric!
DEFAULT_CHINA_STUN_SERVERS = [
    "stun.chat.bilibili.com:3478",
    "stun.hitv.com:3478",
    "stun.miwifi.com:3478",
    "stun.douyucdn.cn:18000",
]

_DEPRECATED_DEAD_PEERS = {
    "tcp://public.easytier.cn:11010",
    "tcp://public.easytier.top:11010",
    "udp://public.easytier.cn:11010",
    "udp://public.easytier.top:11010",
    # Previous overseas/high-latency (>1000ms) default nodes
    "tcp://225284.xyz:11010",
    "udp://225284.xyz:11010",
    "tcp://us01.225284.xyz:11010",
    "udp://us01.225284.xyz:11010",
    # Rate-limited relays (0.5M / 2.4M cap) that caused 6000ms bufferbloat under --latency-first
    "tcp://et-cn-02.kivotos.online:11010",
    "tcp://easytier.weiai.org.cn:11010",
    "udp://easytier.weiai.org.cn:11010",
}


@dataclass
class EasyTierConfig:
    enabled: bool = True
    auto_start: bool = True
    no_tun: bool = True              # True = zero-admin userspace smoltcp mode (no WinTun / no UAC!)
    network_name: str = ""
    network_secret: str = ""
    ipv4: str = "10.126.126.1"
    service_ip: str = "10.126.126.1" # Direct virtual IP in both TUN and no_tun smoltcp modes (bidirectional TCP + UDP!)
    peers: list[str] = field(default_factory=lambda: list(DEFAULT_EASYTIER_PEERS))
    enable_kcp: bool = False         # Keep False in no_tun+port-forward mode (KCP proxy conflicts with smoltcp port-forward)
    rpc_port: int = 15888
    dual_stack: bool = True         # Expand only the private EasyTier transport listeners.
    shanghai_relay: bool = False

    @property
    def active_peers(self) -> list[str]:
        extra = [SHANGHAI_RELAY] if self.shanghai_relay else []
        return list(dict.fromkeys([*self.peers, *extra]))

    def ensure_secrets(self) -> bool:
        changed = False
        if not self.network_name:
            self.network_name = f"pv-{secrets.token_hex(4)}"
            changed = True
        if not self.network_secret:
            self.network_secret = secrets.token_urlsafe(12)
            changed = True
        if not self.ipv4:
            self.ipv4 = "10.126.126.1"
            changed = True
        if not self.service_ip or self.service_ip == "10.126.127.1":
            self.service_ip = "10.126.126.1"
            changed = True
        if not self.peers:
            self.peers = list(DEFAULT_EASYTIER_PEERS)
            changed = True
        return changed

    def sanitize(self) -> "EasyTierConfig":
        self.enabled = bool(self.enabled)
        self.auto_start = bool(self.auto_start)
        self.no_tun = bool(self.no_tun)
        self.dual_stack = self.dual_stack is True
        self.shanghai_relay = self.shanghai_relay is True
        self.network_name = str(self.network_name).strip()[:64]
        self.network_secret = str(self.network_secret).strip()[:64]
        ip = str(self.ipv4).strip().split("/")[0]
        self.ipv4 = ip if ip else "10.126.126.1"
        sip = str(self.service_ip).strip().split("/")[0]
        # Auto-migrate legacy mapped CIDR 10.126.127.1 -> 10.126.126.1 so EasyTier bidirectional UDP works natively
        if not sip or sip == "10.126.127.1":
            sip = self.ipv4 or "10.126.126.1"
        self.service_ip = sip
        cleaned_peers = [str(p).strip() for p in (self.peers or []) if str(p).strip()]
        # Auto-migrate configs that only contained deprecated/throttled default nodes (preserving custom user VPS nodes!)
        _all_known_old = _DEPRECATED_DEAD_PEERS | set(DEFAULT_EASYTIER_PEERS)
        if (
            not cleaned_peers
            or all(p in _DEPRECATED_DEAD_PEERS for p in cleaned_peers)
            or (any(p in _DEPRECATED_DEAD_PEERS for p in cleaned_peers) and all(p in _all_known_old for p in cleaned_peers))
        ):
            cleaned_peers = list(DEFAULT_EASYTIER_PEERS)
        self.peers = cleaned_peers
        self.enable_kcp = bool(self.enable_kcp)
        # KCP proxy conflicts with EasyTier 2.6.4 no-tun smoltcp port-forward
        if self.no_tun and self.enable_kcp:
            self.enable_kcp = False
        self.rpc_port = max(1024, min(65535, int(self.rpc_port or 15888)))
        return self

    @property
    def target_ip(self) -> str:
        """Virtual IP that remote clients (PC controller / mobile app) connect to."""
        return self.service_ip if self.no_tun else self.ipv4


@dataclass
class VideoConfig:
    codec: str = "h264"          # h264 | hevc | av1
    width: int = 0               # 0 = native monitor width
    height: int = 0              # 0 = native monitor height
    fps: int = 60                # 30 | 60 | 90 | 120
    bitrate_mbps: int = 15       # Crisp 2K原画 well within EasyTier 40+ Mbps UDP pipe
    auto_bitrate: bool = False   # Off by default to avoid unexpected mid-session encoder restarts
    chroma: str = "420"          # 420 | 444
    preset: str = "ull"          # ull | balanced | hq
    monitor_index: int = 0
    capture_backend: str = "auto"  # auto | ddagrab | gdigrab | testsrc
    draw_mouse: bool = False     # False = zero-ghosting hardware cursor sync (no double cursor!)
    hdr_mode: str = "off"        # Session only: off | sdr (GPU) | software
    gop_seconds: int = 1         # 1-second GOP for instant recovery after packet drop

    def sanitize(self) -> "VideoConfig":
        if self.codec not in ("h264", "hevc", "av1"):
            self.codec = "h264"
        self.width = max(0, min(7680, int(self.width)))
        self.height = max(0, min(4320, int(self.height)))
        if self.width % 2 != 0:
            self.width -= 1
        if self.height % 2 != 0:
            self.height -= 1
        self.fps = max(15, min(144, int(self.fps)))
        self.bitrate_mbps = max(2, min(120, int(self.bitrate_mbps)))
        self.auto_bitrate = bool(self.auto_bitrate)
        if self.chroma not in ("420", "444"):
            self.chroma = "420"
        # AV1 WebCodecs 4:4:4 has limited browser decode support; keep 420 for AV1
        if self.codec == "av1" and self.chroma == "444":
            self.chroma = "420"
        if self.preset not in ("ull", "balanced", "hq"):
            self.preset = "ull"
        self.monitor_index = max(0, int(self.monitor_index))
        if self.capture_backend not in ("auto", "ddagrab", "gdigrab", "testsrc"):
            self.capture_backend = "auto"
        if self.hdr_mode not in ("off", "sdr", "software"):
            self.hdr_mode = "off"
        self.draw_mouse = bool(self.draw_mouse)
        self.gop_seconds = max(1, min(10, int(self.gop_seconds)))
        return self


@dataclass
class AudioConfig:
    enabled: bool = True
    codec: str = "opus"          # opus | pcm
    bitrate_kbps: int = 160      # 64..320

    def sanitize(self) -> "AudioConfig":
        self.enabled = bool(self.enabled)
        if self.codec not in ("opus", "pcm"):
            self.codec = "opus"
        self.bitrate_kbps = max(64, min(320, int(self.bitrate_kbps)))
        return self


@dataclass(frozen=True)
class LauncherPreferences:
    """Only deliberate UI selections. Never restore a target, credential or consent."""
    method: str = "code"
    resolution: str = "last"
    tab: str | None = None  # Until explicitly selected, follow the first available sync snapshot.

    @classmethod
    def parse(cls, raw) -> "LauncherPreferences":
        if not isinstance(raw, dict):
            return cls()
        method, resolution, tab = raw.get("method"), raw.get("resolution"), raw.get("tab")
        return cls(
            method if method in ("code", "password") else "code",
            resolution if resolution in ("remote", "controller", "last") else "last",
            tab if tab in ("recent", "synced") else None,
        )


@dataclass
class AppConfig:
    host: str = "0.0.0.0"
    port: int = 8443
    use_tls: bool = True
    device_id: str = ""
    pin: str = ""
    require_approval: bool = True
    unattended_enabled: bool = False  # Legacy require_approval=False was never explicit consent.
    # Keep the PIN policy attended in password mode, also on older releases.
    password_public_key: str = ""
    trusted_devices: list[dict[str, str]] = field(default_factory=list)
    token_secret: str = ""
    pair_token: str = ""             # Synced automatically for QR & mobile auto-login
    cert_spki_pin: str = ""          # Host TLS SPKI SHA-256 fingerprint for Chromium cert pinning
    max_clients: int = 4
    video: VideoConfig = field(default_factory=VideoConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    easytier: EasyTierConfig = field(default_factory=EasyTierConfig)
    recent_devices: list[dict[str, str]] = field(default_factory=list, repr=False)
    preconnect: bool = True
    file_transfer_enabled: bool = True
    launcher: LauncherPreferences = field(default_factory=LauncherPreferences)

    @property
    def password_active(self) -> bool:
        return (valid_public_key(self.password_public_key)
                and isinstance(self.pin, str) and len(self.pin) == 16
                and all(c in "0123456789abcdef" for c in self.pin)
                and isinstance(self.token_secret, str) and len(self.token_secret.strip()) >= 32)

    def is_trusted(self, public_key: str) -> bool:
        return valid_public_key(public_key) and any(
            d.get("public_key") == public_key for d in self.trusted_devices
        )

    @property
    def unattended_active(self) -> bool:
        """Only a local opt-in with a newly issued long code can skip the prompt."""
        return (
            not self.password_public_key
            and self.unattended_enabled is True
            and self.require_approval is False
            and isinstance(self.pin, str)
            and len(self.pin) >= 16
            and self.pin.isascii() and self.pin.isalnum()
            and isinstance(self.token_secret, str)
            and len(self.token_secret.strip()) >= 32
        )

    def _normalize_approval(self) -> bool:
        if self.unattended_active:
            return False
        changed = self.require_approval is not True or self.unattended_enabled is not False
        if self.password_public_key and not self.password_active:
            self.password_public_key = ""
            changed = True
        self.require_approval = True
        self.unattended_enabled = False
        return changed

    def sync_easytier_from_pairing(self) -> None:
        net_name, net_secret = derive_easytier_credentials(self.device_id, self.pin)
        self.easytier.network_name = net_name
        self.easytier.network_secret = net_secret

    def connect_token(self) -> str:
        return make_connect_token(self.device_id, self.pin)

    def ensure_secrets(self) -> bool:
        # Repairing a missing secret must never activate an old opt-in.
        changed = self._normalize_approval()
        if not self.device_id or not self.pin or len(self.token_secret.strip()) < 32:
            self.password_public_key = ""
            self.trusted_devices = []
        if not self.device_id:
            self.device_id = generate_device_id()
            changed = True
        else:
            norm = normalize_device_id(self.device_id)
            if norm != self.device_id:
                self.device_id = norm
                changed = True
        if not self.pin:
            self.pin = generate_auth_code()
            changed = True
        if not self.token_secret or len(self.token_secret) < 32:
            self.token_secret = secrets.token_hex(32)
            changed = True
        if self.easytier.ensure_secrets():
            changed = True
        # Keep EasyTier credentials deterministically derived from (device_id, pin)
        expected_net, expected_sec = derive_easytier_credentials(self.device_id, self.pin)
        if self.easytier.network_name != expected_net or self.easytier.network_secret != expected_sec:
            self.easytier.network_name = expected_net
            self.easytier.network_secret = expected_sec
            changed = True
        return changed

    def make_pair_token(self) -> str:
        """Deterministic HMAC pairing token tied to current PIN + secret."""
        mac = hmac.new(
            self.token_secret.encode("utf-8"),
            f"pair:{self.pin}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return mac[:24]

    def verify_pin_or_token(self, pin: str = "", token: str = "") -> bool:
        if not self.pin or not self.pin.strip():
            return False
        if isinstance(pin, str) and pin.strip():
            try:
                if hmac.compare_digest(pin.strip().encode("utf-8"), self.pin.encode("utf-8")):
                    return True
            except UnicodeEncodeError:
                return False
        return bool(
            isinstance(token, str) and token.isascii() and token.strip()
            and len(self.token_secret.strip()) >= 32
            and hmac.compare_digest(token.strip(), self.make_pair_token())
        )

    def save(self, path: Path = CONFIG_PATH) -> None:
        # GUI, WebSocket and UDP settings can be saved from different threads.
        # A failed or interrupted write must leave the previous file intact.
        with _SAVE_LOCK:
            self._normalize_approval()
            self.video.sanitize()
            self.audio.sanitize()
            self.easytier.sanitize()
            if self.device_id and self.pin:
                self.sync_easytier_from_pairing()
            self.pair_token = self.make_pair_token()
            profile = asdict(self)
            # Also enforce the allowlist on unrelated settings writes. Old or
            # manually constructed entries must never reintroduce cleartext.
            profile["recent_devices"] = device_history.sanitize(self.recent_devices)
            profile["launcher"] = asdict(LauncherPreferences.parse(profile["launcher"]))
            profile["video"].pop("hdr_mode", None)  # Never turn on conversion for a future viewer.
            data = json.dumps(profile, indent=2, ensure_ascii=False)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".pv-config-", delete=False
            )
            temp_path = Path(tmp.name)
            try:
                with tmp:
                    tmp.write(data)
                temp_path.replace(path)
                self.recent_devices = profile["recent_devices"]
            finally:
                temp_path.unlink(missing_ok=True)

    def save_trust(self, devices: list[dict[str, str]], path: Path = CONFIG_PATH) -> None:
        # Serialize a prospective grant, exposing it in memory only after atomic replace.
        with _SAVE_LOCK:
            snapshot = deepcopy(self)
            snapshot.trusted_devices = devices
            snapshot.save(path)
            self.trusted_devices = devices

    def remember_device(self, device_id: str, auth_code: str = "", label: str = "", *,
                        method: str = "code") -> bool:
        """Update memory. An empty credential explicitly removes the previous one."""
        did = device_history.device_id(device_id)
        if not did or method not in ("code", "password"):
            return False
        with _SAVE_LOCK:
            if not label:
                label = next((d["label"] for d in self.recent_devices
                              if d.get("device_id") == did and d.get("label")), "")
            entry = device_history.entry(did, method, label, auth_code)
            others = [d for d in self.recent_devices if d.get("device_id") != did]
            self.recent_devices = [entry, *others[:device_history.MAX_DEVICES - 1]]
            return auth_code == "" or "protected_credential" in entry

    def recall_device(self, device_id: str, method: str = "code") -> str:
        return device_history.recall(self.recent_devices, device_id, method)

    def forget_device(self, device_id: str) -> bool:
        """Remove one device and its saved credential from memory."""
        did = device_history.device_id(device_id)
        with _SAVE_LOCK:
            kept = [d for d in self.recent_devices if d.get("device_id") != did]
            if not did or len(kept) == len(self.recent_devices):
                return False
            self.recent_devices = kept
            return True

    def save_device(self, device_id: str, auth_code: str = "", *, method: str = "code",
                    path: Path = CONFIG_PATH) -> bool:
        """Record a successful login atomically. On DPAPI failure save only the ID."""
        if not device_history.device_id(device_id) or method not in ("code", "password"):
            return False
        with _SAVE_LOCK:
            snapshot = deepcopy(self)
            ok = snapshot.remember_device(device_id, auth_code, method=method)
            snapshot.save(path)
            self.recent_devices = snapshot.recent_devices
            return ok

    def delete_device(self, device_id: str, *, path: Path = CONFIG_PATH) -> bool:
        """Remove persisted history without exposing an in-memory change on I/O failure."""
        with _SAVE_LOCK:
            snapshot = deepcopy(self)
            if not snapshot.forget_device(device_id):
                return False
            snapshot.save(path)
            self.recent_devices = snapshot.recent_devices
            return True

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "AppConfig":
        if path.exists():
            try:
                raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
                video = VideoConfig(**{k: v for k, v in raw.get("video", {}).items() if k in VideoConfig.__dataclass_fields__ and k != "hdr_mode"}).sanitize()
                audio = AudioConfig(**{k: v for k, v in raw.get("audio", {}).items() if k in AudioConfig.__dataclass_fields__}).sanitize()
                et_raw = raw.get("easytier", {}) if isinstance(raw.get("easytier"), dict) else {}
                easytier = EasyTierConfig(**{k: v for k, v in et_raw.items() if k in EasyTierConfig.__dataclass_fields__}).sanitize()
                recent_raw = raw.get("recent_devices", [])
                recent = device_history.sanitize(recent_raw, migrate=True)
                trusted = []
                raw_trust = raw.get("trusted_devices", [])
                if isinstance(raw_trust, list):
                    for d in raw_trust[:32]:
                        if isinstance(d, dict) and valid_public_key(d.get("public_key")):
                            name = "".join(c for c in str(d.get("name") or "") if c.isprintable())[:48]
                            trusted.append({"public_key": d["public_key"], "name": name or "设备"})
                password_key = raw.get("password_public_key", "")
                cfg = cls(
                    host=str(raw.get("host", "0.0.0.0")),
                    port=int(raw.get("port", 8443)),
                    use_tls=bool(raw.get("use_tls", True)),
                    device_id=str(raw.get("device_id", "")),
                    pin=raw["pin"] if isinstance(raw.get("pin"), str) else "",
                    require_approval=raw.get("require_approval") is not False,
                    unattended_enabled=raw.get("unattended_enabled") is True and password_key == "",
                    password_public_key=password_key if valid_public_key(password_key) else "",
                    trusted_devices=trusted,
                    token_secret=raw["token_secret"] if isinstance(raw.get("token_secret"), str) else "",
                    pair_token=str(raw.get("pair_token", "")),
                    cert_spki_pin=str(raw.get("cert_spki_pin", "")),
                    max_clients=max(1, min(16, int(raw.get("max_clients", 4)))),
                    video=video,
                    audio=audio,
                    easytier=easytier,
                    recent_devices=recent,
                    preconnect=raw.get("preconnect", True) is True,
                    file_transfer_enabled=raw.get("file_transfer_enabled", True) is True,
                    launcher=LauncherPreferences.parse(raw.get("launcher")),
                )
                need_save = cfg.ensure_secrets() or recent != recent_raw
                if (raw.get("require_approval") is not cfg.require_approval
                        or raw.get("unattended_enabled") is not cfg.unattended_enabled):
                    need_save = True
                expected_tok = cfg.make_pair_token()
                if cfg.pair_token != expected_tok:
                    cfg.pair_token = expected_tok
                    need_save = True
                if need_save:
                    cfg.save(path)
                return cfg
            except OSError:
                # A failed migration is not a reason to discard the host's
                # identity and retry the same write with an empty profile.
                raise
            except Exception:
                pass
        cfg = cls()
        cfg.ensure_secrets()
        cfg.save(path)
        return cfg
