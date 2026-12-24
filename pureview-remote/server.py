"""Unified single-port HTTPS + WSS low-latency streaming and remote control server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import secrets
import socket
import struct
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import parse_qs, urlparse

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

from access_keys import valid_public_key, verify_signature
from audio import AudioStreamer
from config import BASE_DIR, CONFIG_PATH, AppConfig, AudioConfig, VideoConfig
from cursor_win import mobile_cursor
from easytier_mgr import EasyTierManager
from file_channel import disconnect_files, serve_files
from encoder import VideoEncoderPipeline
from input_win import WindowsInputController
from lan_discovery import LanDiscoveryResponder
from monitors import detect_gpu_info, list_monitors
from mp4_parser import MediaSample, StreamInitInfo
from network_info import NetworkInfo, get_network_info, qr_to_svg
from tls_cert import create_ssl_context, ensure_tls_cert, get_cert_spki_pin
from mobile_video import MobileVideo
from udp_proto import CODEC_H264, CODEC_HEVC
from udp_server import PureViewUdpServer, UdpClient, _UdpPacer

log = logging.getLogger("pureview.server")

WEB_DIR = BASE_DIR / "web"

# Binary frame prefixes (Server -> Client)
PKT_VIDEO_WEBCODECS = 0x01
PKT_VIDEO_MSE = 0x02
PKT_AUDIO_OPUS = 0x03
PKT_AUDIO_PCM = 0x04

# Binary input prefixes (Client -> Server)
IN_MOUSE_ABS = 0x10
IN_MOUSE_REL = 0x11
IN_MOUSE_BTN = 0x12
IN_MOUSE_WHEEL = 0x13
IN_FRAME_ACK = 0x14

_ABR_LADDER = [3, 5, 8, 12, 18, 28, 40]
_DIRECT_LEASE_SECONDS = 2.0
_CHALLENGE_TTL = 15.0
_MOBILE_DRAIN_SECONDS = 1.5
_AUTH_MAX_BYTES = 8192
_AUTH_MAX_IPS = 1024
# Match Android MobileQuality.patch. Never restore monitor or capture settings
# from a phone's saved preference when a stream starts.
_MOBILE_PRESET_FIELDS = ("codec", "chroma", "preset", "width", "height", "fps", "bitrate_mbps",
                         "draw_mouse", "gop_seconds", "auto_bitrate")
_RESTORE_FIELDS = {"codec", "chroma", "width", "height", "fps", "bitrate_mbps",
                   "draw_mouse", "preset", "monitor_index", "hdr_mode"}

_STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/auth.js": ("auth.js", "application/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/audio-worklet.js": ("audio-worklet.js", "application/javascript; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


@dataclass(frozen=True)
class AuthChallenge:
    mode: str
    device_id: str
    public_key: str
    request_hash: bytes
    nonce: str = field(default_factory=lambda: secrets.token_hex(32))
    expires: float = field(default_factory=lambda: time.monotonic() + _CHALLENGE_TTL)
    authority: object | None = field(default=None, repr=False)

    def payload(self) -> dict:
        return {"type": "auth_challenge", "proof_mode": self.mode,
                "device_id": self.device_id, "nonce": self.nonce}


@dataclass(frozen=True)
class AuthGrant:
    # Keep the authority that granted this particular request. A policy change
    # while awaiting local confirmation or a status probe must not upgrade it.
    policy: str
    device_id: str
    public_key: str
    request_hash: bytes
    response_hash: bytes
    resume: bool = False


@dataclass(slots=True)
class _WssDelta:
    payload: bytes
    timestamp_us: int
    capture_ms: int
    deadline: float


@dataclass(slots=True)
class _WssComparison:
    """Brief copy of an active mobile UDP stream on its owning control socket."""
    generation: int
    ident: str = field(default_factory=lambda: secrets.token_hex(8))
    timer: asyncio.TimerHandle | None = None
    frames: int = 0
    size: int = 0
    key_seq: int = 0


@dataclass
class ClientSession:
    ws: ServerConnection
    remote_ip: str
    session_id: str = field(default_factory=lambda: secrets.token_hex(12))
    ctrl_ws: ServerConnection | None = None
    files_token: str = field(default="", repr=False)
    files_ws: ServerConnection | None = field(default=None, repr=False)
    mode: str = "webcodecs"       # webcodecs | mse
    audio_enabled: bool = True
    needs_keyframe: bool = True
    dropped_frames: int = 0
    sent_frames: int = 0
    last_sent_seq: int = 0
    last_acked_seq: int = 0
    last_sent_time: float = 0.0
    rtt_ms: float = 35.0
    window_sent: int = 0
    window_drops: int = 0
    last_media_drop: float = 0.0
    sending_video: bool = False
    wss_writing_key: bool = False
    wss_tail: list[_WssDelta] = field(default_factory=list, repr=False)
    wss_damaged: bool = False  # Waiting for a key after loss, not a new stream.
    mobile: MobileVideo | None = field(default=None, repr=False)
    # A negotiated WSS capability, independent of whether UDP is reachable.
    mobile_annex_b: bool = False
    mobile_recovery: bool = False
    mobile_compare: bool = False
    comparison: _WssComparison | None = field(default=None, repr=False)
    compare_after: float = 0.0
    chosen_wss: str = ""
    trial: MobileVideo | None = field(default=None, repr=False)
    trial_timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    retry_after: float = 0.0
    trial_bytes: int = 0
    detached: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    next_mobile_idr: float = 0.0
    mobile_timer: asyncio.TimerHandle | None = field(default=None, repr=False)
    last_init: StreamInitInfo | None = field(default=None, repr=False)
    grant: AuthGrant | None = field(default=None, repr=False)


@dataclass
class _QueuedRate:
    client: UdpClient
    persist: bool
    superseded: bool = False


class SessionGate:
    """Serialize the last idle check and new admissions across Tk and the host loop."""

    def __init__(self):
        self._lock = threading.Lock()
        self._updating = False
        self.active = self.epoch = 0

    def enter(self):
        with self._lock:
            if self._updating:
                return False
            self.epoch += 1  # Keep even a short session visible to the downloader.
            self.active += 1
            return True

    def leave(self):
        with self._lock:
            self.active -= 1

    def reserve(self, expected_epoch, server):
        with self._lock:
            if self._updating or self.active or expected_epoch != self.epoch:
                return False
            if server is not None and server._has_any_client():
                return False
            self._updating = True
            return True

    def release(self):
        with self._lock:
            self._updating = False


class PureViewServer:
    """Hosts the Web UI (HTTPS) and low-latency binary stream (WSS) on a single port."""

    def __init__(
        self,
        config: AppConfig,
        dry_run_input: bool = False,
        synthetic_audio: bool = False,
        config_path: Path | None = CONFIG_PATH,
        manage_easytier: bool = True,
        approval_callback: Callable[..., Awaitable[bool]] | None = None,
        on_event: Callable[[str], None] | None = None,
        update_gate: SessionGate | None = None,
    ) -> None:
        self.update_gate = update_gate or SessionGate()
        self.config = config
        self.config_path = config_path
        self.manage_easytier = manage_easytier
        self.approval_callback = approval_callback
        self._pending_approvals: set[asyncio.Future] = set()
        self._stopping = False
        self.on_event = on_event
        self.input_ctrl = WindowsInputController(dry_run=dry_run_input)
        self.easytier = EasyTierManager(self.config.easytier)
        self.udp = PureViewUdpServer(self, port=(self.config.port + 1) if self.config.port else 0)
        self._lan_responder: LanDiscoveryResponder | None = None
        self.net_info = NetworkInfo()  # Filled during start(), without probing twice.
        self.clients: dict[ServerConnection, ClientSession] = {}
        self._file_sessions: dict[ServerConnection, ClientSession] = {}
        self._sessions_by_id: dict[str, ClientSession] = {}
        self._failed_auth: dict[str, list[float]] = {}
        self._issued_challenges: dict[str, list[float]] = {}
        self._pipeline_lock = asyncio.Lock()
        self._audio_start: asyncio.Task | None = None
        self._queued_rate: _QueuedRate | None = None
        self._direct_timer: asyncio.TimerHandle | None = None
        self._easytier_lock = asyncio.Lock()
        self._abr_task: asyncio.Task | None = None
        self._abr_clean_ticks: int = 0
        self._abr_last_change: float = 0.0
        self._base_fps: int = self.config.video.fps
        self._last_runtime_meta: dict = {}
        self._ws_server = None

        self.video = VideoEncoderPipeline(
            config=replace(self.config.video),
            on_init=self._on_video_init,
            on_frame=self._on_video_frame,
            on_error=self._on_video_error,
        )
        self.audio = AudioStreamer(
            config=self.config.audio,
            on_meta=self._on_audio_meta,
            on_packet=self._on_audio_packet,
            synthetic_test=synthetic_audio,
        )

    def _configure_low_latency_socket(self, ws: ServerConnection, sndbuf: int | None = None) -> None:
        try:
            sock = ws.transport.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if sndbuf is not None:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
        except Exception:
            pass

    def _remote_ip(self, ws: ServerConnection) -> str:
        addr = ws.remote_address
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unknown"

    @staticmethod
    def _within_limit(table: dict[str, list[float]], ip: str, limit: int, *, record: bool) -> bool:
        # Both transports share the limits. UDP sources can be spoofed, so
        # bound the address table as well as the timestamps per address.
        now = time.monotonic()
        attempts = [t for t in table.get(ip, []) if now - t < 60.0]
        if len(attempts) >= limit:
            return False
        if record:
            if ip not in table and len(table) >= _AUTH_MAX_IPS:
                table.pop(next(iter(table)))
            table[ip] = [*attempts, now]
        return True

    def _check_rate_limit(self, ip: str) -> bool:
        return self._within_limit(self._failed_auth, ip, 8, record=False)

    def _record_auth_fail(self, ip: str) -> None:
        self._within_limit(self._failed_auth, ip, 8, record=True)

    @staticmethod
    def _parse_auth(raw: str | bytes) -> dict | None:
        if len(raw) > _AUTH_MAX_BYTES:
            return None
        try:
            msg = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if not isinstance(msg, dict) or any(isinstance(v, (dict, list)) for v in msg.values()):
            return None
        return msg

    @staticmethod
    def _auth_hash(msg: dict) -> bytes:
        # Recognize identical UDP retries without retaining the PIN or token.
        payload = json.dumps(msg, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("ascii")).digest()

    def _auth_failure(self, msg: dict | None) -> dict:
        # Only an authoritative miss should evict a cached controller key.
        # Startup, a Graph outage, another live session or a stale reply may
        # otherwise cause a valid enrollment to be discarded on both clients.
        if msg and msg.get("proof_mode") == "account" and valid_public_key(msg.get("public_key")):
            grants = getattr(self.config, "account_grants", None)
            if not self._stopping and grants and grants.unknown(msg["public_key"]) is True:
                return {"code": "invalid_credentials", "reason": "连接凭据无效或已过期"}
            return {"code": "account_unavailable", "reason": "同账号连接暂不可用，请稍后重试"}
        return {"reason": "连接凭据无效或已过期"}

    def _issue_challenge(self, ip: str, msg: dict) -> AuthChallenge | None:
        if self._stopping or "nonce" in msg or "signature" in msg:
            return None
        mode = msg.get("proof_mode")
        authority = None
        cfg = self.config
        if mode == "device":
            key = msg.get("public_key")
            if not valid_public_key(key) or not cfg.verify_pin_or_token(
                    pin=msg.get("pin", ""), token=msg.get("token", "")):
                return None
        elif mode == "password":
            # Never use a public key supplied by the password claimant.
            if (not cfg.password_active or "public_key" in msg
                    or msg.get("pin", "") != "" or msg.get("token", "") != ""):
                return None
            key = cfg.password_public_key
        elif mode == "account":
            # A network claim alone never confers trust. The local host must
            # have admitted this key via its account broker or a trusted enrollment.
            key = msg.get("public_key")
            grants = getattr(cfg, "account_grants", None)
            # Both account controllers use the embedded no-TUN forwarder.
            if (ip != "127.0.0.1" or any(field in msg for field in ("pin", "token", "password"))
                    or not valid_public_key(key) or grants is None
                    or (authority := grants.authority(key)) is None):
                return None
        else:
            return None
        if not self._within_limit(self._issued_challenges, ip, 24, record=True):
            return None
        return AuthChallenge(mode, cfg.device_id, key, self._auth_hash(msg), authority=authority)

    def _verify_auth(self, msg: dict, challenge: AuthChallenge | None, *, files_only=False) -> AuthGrant | None:
        cfg = self.config
        if files_only and (not challenge or challenge.mode not in ("device", "password")):
            return None
        response_hash = self._auth_hash(msg)
        if challenge is None:
            # Old clients send only PIN/QR credentials. Never downgrade an
            # incomplete proof to this path or trust an unsigned public key.
            if any(k in msg for k in ("proof_mode", "public_key", "nonce", "signature")):
                return None
            key = ""
            request_hash = response_hash
        else:
            initial = {k: v for k, v in msg.items() if k not in ("nonce", "signature")}
            if (time.monotonic() >= challenge.expires or cfg.device_id != challenge.device_id
                    or msg.get("nonce") != challenge.nonce
                    or self._auth_hash(initial) != challenge.request_hash
                    or not verify_signature(challenge.public_key, ("files-" if files_only else "") + challenge.mode,
                                            challenge.device_id,
                                            challenge.nonce, msg.get("signature"))):
                return None
            key = challenge.public_key
            request_hash = challenge.request_hash

        resume = False
        if challenge and challenge.mode == "account":
            # Concurrent challenges may exist on different sockets. Consume
            # atomically only after the signature and original request match.
            grants = getattr(cfg, "account_grants", None)
            if (self._stopping or grants is None or challenge.authority is None
                    or grants.consume(key, response_hash, challenge.authority) is not True):
                return None
            resume = grants.resuming(key, response_hash)
            policy = "account"
        elif challenge and challenge.mode == "password":
            policy = "password"
        elif key and cfg.is_trusted(key):
            policy = "trusted"
        elif cfg.unattended_active and not cfg.password_active:
            policy = "unattended"
        else:
            policy = "approval"
        grant = AuthGrant(policy, cfg.device_id, key, request_hash, response_hash, resume)
        if self._auth_still_valid(msg, grant):
            return grant
        self._release_account(grant)
        return None

    def _auth_still_valid(self, msg: dict, grant: AuthGrant) -> bool:
        cfg = self.config
        if self._stopping or grant.device_id != cfg.device_id:
            return False
        if grant.policy == "account":
            grants = getattr(cfg, "account_grants", None)
            return grants is not None and grants.active(grant.public_key, grant.response_hash) is True
        if grant.policy == "password":
            return cfg.password_active and cfg.password_public_key == grant.public_key
        if not cfg.verify_pin_or_token(pin=msg.get("pin", ""), token=msg.get("token", "")):
            return False
        if grant.policy == "trusted":
            return cfg.is_trusted(grant.public_key)
        if grant.policy == "unattended":
            return cfg.unattended_active and not cfg.password_active
        return grant.policy == "approval"

    def _release_account(self, grant: AuthGrant | None) -> None:
        if grant and grant.policy == "account":
            grants = getattr(self.config, "account_grants", None)
            if grants is not None:
                grants.release(grant.public_key, grant.response_hash)

    async def _confirm_account(self, grant: AuthGrant, request: dict, name: str) -> bool:
        grants = getattr(self.config, "account_grants", None)
        if grant.policy != "account" or grants is None or self._account_revoked(grant):
            return False
        return await asyncio.to_thread(grants.confirm, grant.device_id, grant.public_key,
                                       grant.response_hash, request, name)

    def _account_revoked(self, grant: AuthGrant | None) -> bool:
        return bool(grant and grant.policy == "account" and not self._auth_still_valid({}, grant))

    def _watch_account(self, grant: AuthGrant, connected: Callable[[], bool], revoke: Callable[[], None]) -> None:
        """Catch revocations even for an idle screen without any incoming input."""
        if self._stopping or not connected():
            return
        if self._account_revoked(grant):
            revoke()
        else:
            asyncio.get_running_loop().call_later(0.25, self._watch_account, grant, connected, revoke)

    async def _request_approval(self, name: str, ip: str, ws: ServerConnection | None = None,
                                public_key: str = "", *, files_only=False) -> bool:
        """Only a positive local decision grants access in attended mode."""
        if self._stopping or self.approval_callback is None:
            return False
        try:
            args = (name, ip, public_key) if public_key else (name, ip)
            options = {"files_only": True} if files_only else {}
            decision = asyncio.ensure_future(self.approval_callback(*args, **options))
            self._pending_approvals.add(decision)
            waiters = {decision}
            try:
                # A closed browser tab should release the local dialog immediately.
                closed = None
                if ws is not None:
                    closed = asyncio.create_task(ws.wait_closed())
                    waiters.add(closed)
                done, _ = await asyncio.wait(waiters, timeout=35.0, return_when=asyncio.FIRST_COMPLETED)
                return decision in done and closed not in done and decision.result() is True
            finally:
                self._pending_approvals.discard(decision)
                for waiter in waiters:
                    waiter.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)
        except asyncio.CancelledError:
            if not self._stopping:
                raise
            return False
        except Exception:
            return False

    def _build_http_response(self, status: int, reason: str, content_type: str, body: bytes) -> Response:
        hdrs = Headers([
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-cache"),
            ("X-Content-Type-Options", "nosniff"),
        ])
        return Response(status, reason, hdrs, body)

    async def _process_request(self, connection: ServerConnection, request: Request) -> Response | None:
        """Serve Web UI static assets & lightweight JSON/QR APIs on the same port as /ws."""
        parsed = urlparse(request.path)
        path = parsed.path

        if path == "/ws/files":
            # The file protocol uses 64 KiB chunks, never a video-sized frame.
            connection.protocol.max_size = 65536
            return None
        if path in ("/ws", "/ws/ctrl", "/ws/file-session"):
            return None  # Proceed with WebSocket handshake

        if path == "/api/health":
            payload = json.dumps({
                "ok": True,
                "name": "PureView Remote",
                "clients": len(self.clients),
                "tls": self.config.use_tls,
            }).encode("utf-8")
            return self._build_http_response(200, "OK", "application/json; charset=utf-8", payload)

        if path == "/api/qr":
            qs = parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0]
            target_url = (qs.get("url") or [""])[0]
            # Restrict QR generation to valid pairing token (or localhost request) to prevent open proxy abuse
            ip = self._remote_ip(connection)
            is_local = ip in ("127.0.0.1", "::1", "localhost")
            if not (is_local or self.config.verify_pin_or_token(token=token)):
                return self._build_http_response(403, "Forbidden", "text/plain; charset=utf-8", b"Forbidden")
            if not target_url or len(target_url) > 220:
                return self._build_http_response(400, "Bad Request", "text/plain; charset=utf-8", b"Invalid URL")
            try:
                svg = qr_to_svg(target_url, scale=6, border=3).encode("utf-8")
                return self._build_http_response(200, "OK", "image/svg+xml; charset=utf-8", svg)
            except Exception as exc:
                return self._build_http_response(400, "Bad Request", "text/plain; charset=utf-8", str(exc).encode("utf-8"))

        entry = _STATIC_FILES.get(path)
        if entry:
            fname, mime = entry
            fpath = WEB_DIR / fname
            if fpath.exists():
                return self._build_http_response(200, "OK", mime, fpath.read_bytes())

        # Fallback: check safe relative static file in web/
        rel = path.lstrip("/")
        if rel and ".." not in rel and "/" not in rel:
            fpath = WEB_DIR / rel
            if fpath.is_file():
                mime = mimetypes.guess_type(str(fpath))[0] or "application/octet-stream"
                return self._build_http_response(200, "OK", mime, fpath.read_bytes())

        return self._build_http_response(404, "Not Found", "text/plain; charset=utf-8", b"Not Found")

    def _has_any_client(self) -> bool:
        return bool(self._file_sessions) or self._has_media_client()

    def _has_media_client(self) -> bool:
        return bool(self.clients) or (self.udp.client_count > 0)

    def _cancel_direct_timer(self) -> None:
        if self._direct_timer is not None:
            self._direct_timer.cancel()
            self._direct_timer = None

    async def _expire_direct_rate(self, timer: asyncio.TimerHandle) -> None:
        async with self._pipeline_lock:
            # A newer heartbeat may have renewed the lease while we waited.
            if self._direct_timer is timer:
                self._cancel_direct_timer()
                await self.video.set_temporary_rate(self.video.config.bitrate_mbps)

    async def direct_quality(self, client: UdpClient, seq: int, generation: int, base: int, mbps: int) -> None:
        """Best-effort feedback from one native viewer. A busy encoder skips this sample."""
        if self._pipeline_lock.locked() or self._queued_rate is not None:
            return
        async with self._pipeline_lock:
            if (self._stopping or self.clients or self.udp.client_count != 1
                    or self.udp.clients.get(client.addr) is not client or seq != client.last_quality_id
                    or client.grant and self._account_revoked(client.grant)
                    or not self.video.is_running or generation != self.udp._stream_gen
                    or base != self.video.config.bitrate_mbps or not min(10, base) <= mbps <= max(50, base)):
                return
            if not await self.video.set_temporary_rate(mbps):
                return
            self._cancel_direct_timer()
            if mbps != base:
                timer = asyncio.get_running_loop().call_later(
                    _DIRECT_LEASE_SECONDS, lambda: asyncio.create_task(self._expire_direct_rate(timer)))
                self._direct_timer = timer

    def _needs_audio_start(self) -> bool:
        return (not self._stopping and self.config.audio.enabled and not self.audio.is_running
                and (any(s.audio_enabled for s in self.clients.values())
                     or any(c.audio_enabled for c in self.udp.clients.values())))

    def _schedule_audio(self) -> None:
        # Native clients ignore all video before AUTH_OK. Waiting on WASAPI
        # and the Opus process here can cost them the encoder's first IDR.
        if self._audio_start is None and self._needs_audio_start():
            self._audio_start = asyncio.create_task(self._start_audio(), name="viewer-audio")

    async def _start_audio(self) -> None:
        try:
            # Serialize device initialization with audio edits and shutdown.
            # A quick disconnect or mute can make this work unnecessary.
            async with self._pipeline_lock:
                if self._needs_audio_start():
                    try:
                        await self.audio.start()
                    except Exception:
                        log.exception("Audio unavailable; continuing video")
                        await self.audio.stop()
        finally:
            self._audio_start = None

    async def _ensure_pipelines_started(self, *, single_cursor: bool = False) -> None:
        async with self._pipeline_lock:
            if not self._stopping and self._has_media_client():
                # A newly joined viewer must not inherit another viewer's boost.
                if self._direct_timer is not None:
                    self._cancel_direct_timer()
                    await self.video.set_temporary_rate(self.video.config.bitrate_mbps)
                needs_mp4 = any(s.mobile is None and not s.mobile_annex_b for s in self.clients.values())
                if not self.video.is_running:
                    # Native viewers use individual access units. A browser may
                    # require MSE init + fragment boxes for this same stream.
                    self.video.native_only = not needs_mp4
                    # A native viewer's cursor preference only applies to this stream.
                    if single_cursor:
                        self.video.config.draw_mouse = False
                    await self.video.start()
                elif needs_mp4 and self.video.native_only:
                    # Keep the compatible container until idle. A browser
                    # leaving or a second one joining must not trigger a restart.
                    self.video.native_only = False
                    if self.video.init_info is None or not self.video.init_info.init_segment:
                        await self.video.restart(self.video.config)
                if needs_mp4:
                    # Browsers consume the negotiated format immediately.
                    if self._needs_audio_start():
                        await self.audio.start()
                else:
                    self._schedule_audio()
                if needs_mp4 and (self._abr_task is None or self._abr_task.done()):
                    self._abr_clean_ticks = 0
                    self._abr_task = asyncio.create_task(self._abr_loop(), name="auto-abr")

    async def _maybe_stop_pipelines_if_idle(self) -> None:
        async with self._pipeline_lock:
            if not self._has_media_client():
                self._cancel_direct_timer()
                log.info("No active clients; pausing GPU video & audio capture to save power.")
                if self._abr_task:
                    self._abr_task.cancel()
                    try:
                        await self._abr_task
                    except asyncio.CancelledError:
                        pass
                    self._abr_task = None
                await self.video.stop()
                self.video.native_only = False
                self.udp.clear_video_queue()
                self.video.config = replace(self.config.video)
                self._base_fps = self.config.video.fps
                self._abr_last_change = 0.0
                await self.audio.stop()

    def _can_restore_hdr(self, monitor_index: int) -> bool:
        """Only use detection for the current live display, never a previous capture."""
        runtime = self._last_runtime_meta
        monitor = runtime.get("monitor")
        return (self.video.is_running and self.video.init_info is not None
                and self.video.config.hdr_mode == "off" and type(monitor_index) is int
                and self.video.config.monitor_index == monitor_index
                and isinstance(monitor, dict) and monitor.get("index") == monitor_index
                and runtime.get("hdr_detected") is True and not runtime.get("hdr_fallback"))

    def _restore_patch(self, updates: dict, client: UdpClient, seq: int) -> dict | None:
        """Check a startup preference under the pipeline lock, after any queued F8 edits."""
        generation = updates.get("restore_gen")
        if (type(generation) is not int or generation != self.udp._stream_gen
                or not self.video.is_running or self.video.init_info is None
                or self.clients or self.udp.client_count != 1 or client.grant is None
                or client.monitor_count is None or seq != client.last_video_id
                or updates.get("persist") is not False):
            return None
        patch = {k: v for k, v in updates.items() if k not in ("type", "persist", "restore_gen")}
        current = self.video.config
        if (not patch or not patch.keys() <= _RESTORE_FIELDS
                or any(type(v) is not type(getattr(current, k)) for k, v in patch.items())
                or ("monitor_index" in patch and not 0 <= patch["monitor_index"] < client.monitor_count)
                or ("width" in patch) != ("height" in patch)):
            return None
        if "hdr_mode" in patch and (patch["hdr_mode"] not in ("sdr", "software")
                                    or not self._can_restore_hdr(patch.get("monitor_index", current.monitor_index))):
            return None
        if "width" in patch:
            w, h = patch["width"], patch["height"]
            if (w or h) and (w < 320 or h < 240):
                return None
        proposed = replace(current, **patch)
        # Reject out-of-range, odd or incompatible values as a unit. Avoid
        # restarting for an unchanged or partially sanitized preference.
        if proposed == current or replace(proposed).sanitize() != proposed:
            return None
        return patch

    async def apply_video_settings(self, updates: dict, *, persist: bool = True,
                                   mobile_auto: ClientSession | None = None,
                                   mobile_preset: ClientSession | None = None,
                                   udp_client: UdpClient | None = None,
                                   restore_id: int | None = None) -> VideoConfig:
        """Serialize GUI, web, UDP and automatic updates to the shared encoder."""
        if "restore_gen" in updates and (udp_client is None or restore_id is None):
            return self.video.config
        # Only collapse adjacent, still queued native rate edits. Unlike a
        # timer this introduces no delay, never interrupts a driver transaction
        # and preserves ordering around other fields, profiles and viewers.
        previous_rate, self._queued_rate = self._queued_rate, None
        rate = None
        if (udp_client is not None and type(updates.get("bitrate_mbps")) is int
                and updates.keys() <= {"type", "bitrate_mbps", "persist"}):
            rate = self._queued_rate = _QueuedRate(udp_client, persist)
            if (previous_rate is not None and previous_rate.client is udp_client
                    and previous_rate.persist == persist):
                previous_rate.superseded = True
        async with self._pipeline_lock:
            if self._queued_rate is rate:
                self._queued_rate = None
            if self._stopping or (rate is not None and rate.superseded):
                return self.video.config
            if udp_client is not None:
                if (self.udp.clients.get(udp_client.addr) is not udp_client
                        or udp_client.grant and self._account_revoked(udp_client.grant)):
                    return self.video.config
                if restore_id is not None:
                    patch = self._restore_patch(updates, udp_client, restore_id)
                    if patch is None:
                        return self.video.config
                    updates = patch
                    persist = False
                    if "bitrate_mbps" in patch:
                        udp_client.last_rate_id = restore_id
                # Native viewers handle congestion separately from browser ABR.
                if "hdr_mode" not in updates and persist:
                    updates = dict(updates, auto_bitrate=False)
            if mobile_auto is not None:
                active = (mobile_auto.mobile.ready if mobile_auto.mobile is not None
                          else mobile_auto.mobile_annex_b and mobile_auto.last_init is not None)
                if (self.clients.get(mobile_auto.ws) is not mobile_auto or not active
                        or len(self.clients) + self.udp.client_count != 1
                        or self._account_revoked(mobile_auto.grant) or not self.video.hot_bitrate):
                    return self.video.config
                persist = False
                updates = {"bitrate_mbps": updates.get("bitrate_mbps")}
            elif mobile_preset is not None:
                # The viewer count in the first video offer can already be stale.
                # Both mobile transports use one WSS session for controls.
                if (self.clients.get(mobile_preset.ws) is not mobile_preset
                        or len(self.clients) + self.udp.client_count != 1
                        or self._account_revoked(mobile_preset.grant)):
                    return self.video.config
                persist = False
                restore_hdr = (mobile_preset.mobile_annex_b
                               and self._can_restore_hdr(updates.get("restore_hdr_monitor")))
                updates = {key: updates[key] for key in _MOBILE_PRESET_FIELDS
                           if key in updates and type(updates[key]) is type(getattr(self.video.config, key))}
                if restore_hdr:
                    updates["hdr_mode"] = "sdr"
                # Only the explicit Office plan restores an encoder preset.
                if not (updates.get("preset") == "hq" and updates.get("codec") == "hevc"
                        and updates.get("chroma") == "420" and updates.get("fps") == 60):
                    updates.pop("preset", None)
                if not updates:
                    return self.video.config
            if (not persist or "hdr_mode" in updates) and not self._has_media_client():
                # A delayed congestion report must not affect the next session.
                return self.video.config

            # Apply the same patch to two independent profiles. A partial user
            # change must neither persist nor undo the current relay/ABR cap.
            changes = {
                key: type(value)(updates[key])
                for key, value in asdict(self.video.config).items()
                if key in updates
            }
            vc = replace(self.video.config, **changes).sanitize()
            # Conversion is a choice for this display, not all future displays.
            if vc.monitor_index != self.video.config.monitor_index and "hdr_mode" not in changes:
                vc.hdr_mode = "off"
            if persist:
                previous = self.config.video
                persistent = {k: v for k, v in changes.items() if k != "hdr_mode"}
                preferred = replace(previous, **persistent).sanitize()
                if preferred != previous:
                    self.config.video = preferred
                    if self.config_path is not None:
                        try:
                            await asyncio.to_thread(self.config.save, self.config_path)
                        except Exception:
                            self.config.video = previous
                            raise
                    self._base_fps = preferred.fps

            # Toggling adaptive bitrate changes policy, not encoder options.
            # A real reconfiguration already programs the requested rate.
            # A manual re-application of the current profile must also undo a boost.
            encoder_changed = replace(self.video.config, auto_bitrate=vc.auto_bitrate) != vc
            if self._direct_timer is not None:
                self._cancel_direct_timer()
                if not encoder_changed:
                    await self.video.set_temporary_rate(vc.bitrate_mbps)
            if vc != self.video.config:
                self._abr_clean_ticks = 0
                self._abr_last_change = time.monotonic()
                if self.video.is_running and encoder_changed:
                    # A driver may have applied the requested bitrate before its
                    # acknowledgment reaches Python. Complete that transaction
                    # before a cancelled caller releases the pipeline lock.
                    change = asyncio.create_task(self.video.restart(vc))
                    try:
                        await asyncio.shield(change)
                    except asyncio.CancelledError:
                        await change
                        raise
                    finally:
                        if self.video.hot_bitrate:
                            self._last_runtime_meta["bitrate_mbps"] = self.video.config.bitrate_mbps
                else:
                    self.video.config = vc

        # Never let a slow socket hold the pipeline lock. Acknowledge no-ops too.
        update = {"type": "config_updated", "video_config": asdict(vc),
                  "hot_bitrate": self.video.hot_bitrate}
        self.udp.notify_video_settings(update)
        await self._broadcast_json(update)
        return vc

    async def apply_audio_settings(self, updates: dict) -> AudioConfig:
        """Change the shared capture settings, including a disabled-to-enabled transition."""
        async with self._pipeline_lock:
            current = self.config.audio
            ac = AudioConfig(
                enabled=bool(updates.get("enabled", current.enabled)),
                codec=str(updates.get("codec", current.codec)),
                bitrate_kbps=int(updates.get("bitrate_kbps", current.bitrate_kbps)),
            ).sanitize()
            if ac != current:
                self.config.audio = ac
                if self.config_path is not None:
                    try:
                        await asyncio.to_thread(self.config.save, self.config_path)
                    except Exception:
                        self.config.audio = current
                        raise
                await self.audio.restart(ac)
            # restart() deliberately preserves a stopped pipeline. Re-enabling
            # audio with viewers still connected must start it explicitly.
            if ac.enabled and self._has_media_client() and not self.audio.is_running:
                await self.audio.start()

        await self._broadcast_json({"type": "config_updated", "audio_config": asdict(ac)})
        return ac

    async def _abr_loop(self) -> None:
        """Automatic Adaptive Bitrate (ABR): keeps latency low on congested WAN/relays and scales up on fast P2P/LAN."""
        try:
            while self.clients:
                await asyncio.sleep(2.5)
                if not self.clients or not self.video.config.auto_bitrate or self._pipeline_lock.locked():
                    continue
                if self.video.config.capture_backend == "testsrc":
                    continue

                total_sent = 0
                total_drops = 0
                max_rtt = 0.0
                for sess in list(self.clients.values()):
                    if sess.mobile is not None or sess.mobile_annex_b:
                        continue
                    total_sent += sess.window_sent
                    total_drops += sess.window_drops
                    sess.window_sent = 0
                    sess.window_drops = 0
                    if sess.rtt_ms > max_rtt:
                        max_rtt = sess.rtt_ms

                total_frames = total_sent + total_drops
                if total_frames < 10:
                    continue
                drop_ratio = total_drops / total_frames
                now = time.monotonic()
                if now - self._abr_last_change < 4.0:
                    continue

                cur_mbps = self.video.config.bitrate_mbps
                cur_fps = self.video.config.fps

                # Step DOWN on congestion or high relay RTT to prevent multi-second TCP lag
                if drop_ratio >= 0.12 or (max_rtt >= 220 and cur_mbps > 6):
                    self._abr_clean_ticks = 0
                    lower = [b for b in _ABR_LADDER if b < cur_mbps]
                    new_mbps = lower[-1] if lower else cur_mbps
                    new_fps = cur_fps
                    if drop_ratio >= 0.28 and cur_mbps <= 5 and cur_fps > 30:
                        new_fps = 30
                    if new_mbps != cur_mbps or new_fps != cur_fps:
                        log.info("ABR stepping down: %dMbps@%dfps -> %dMbps@%dfps (drops=%.0f%%, rtt=%.0fms)", cur_mbps, cur_fps, new_mbps, new_fps, drop_ratio * 100, max_rtt)
                        await self.apply_video_settings(
                            {"bitrate_mbps": new_mbps, "fps": new_fps}, persist=False,
                        )
                        await self._broadcast_json({
                            "type": "notice",
                            "level": "info",
                            "message": f"⚡ 已自动降码率保低延迟: {new_mbps} Mbps · {new_fps} FPS",
                        })
                # Step UP smoothly when link is clean and fast (LAN / domestic P2P!)
                elif drop_ratio == 0.0 and max_rtt <= 75:
                    self._abr_clean_ticks += 1
                    if self._abr_clean_ticks >= 2:
                        self._abr_clean_ticks = 0
                        higher = [b for b in _ABR_LADDER if b > cur_mbps]
                        new_mbps = higher[0] if higher else cur_mbps
                        new_fps = min(self._base_fps, 60) if cur_fps < 60 and cur_mbps >= 8 else cur_fps
                        if new_mbps != cur_mbps or new_fps != cur_fps:
                            log.info("ABR stepping up: %dMbps@%dfps -> %dMbps@%dfps (rtt=%.0fms)", cur_mbps, cur_fps, new_mbps, new_fps, max_rtt)
                            await self.apply_video_settings(
                                {"bitrate_mbps": new_mbps, "fps": new_fps}, persist=False,
                            )
                else:
                    self._abr_clean_ticks = 0
        except asyncio.CancelledError:
            pass

    async def _send_json(self, ws: ServerConnection, data: dict) -> None:
        try:
            await ws.send(json.dumps(data, ensure_ascii=False))
        except Exception:
            pass

    async def _broadcast_json(self, data: dict) -> None:
        if not self.clients:
            return
        payload = json.dumps(data, ensure_ascii=False)
        for ws in list(self.clients.keys()):
            try:
                await ws.send(payload)
            except Exception:
                pass

    def _viewer_status(self) -> dict:
        return {"viewer_count": len(self.clients) + self.udp.client_count,
                "hot_bitrate": self.video.hot_bitrate}

    async def _phone_pointer(self, sess: ClientSession) -> None:
        """One sender per subscribed, authenticated WSS connection, independent of UDP."""
        last = None
        while (not self._stopping and self.clients.get(sess.ws) is sess
               and not self._account_revoked(sess.grant)):
            # Don't queue historical positions behind a stalled video socket.
            transport = sess.ws.transport
            if transport is not None and transport.get_write_buffer_size() < 65536:
                pos = mobile_cursor(self.video.active_monitor, self.video.config.draw_mouse)
                if pos is not None and pos != last:
                    x, y, embedded = pos
                    await self._send_json(sess.ws, {"type": "mobile_cursor", "x": x, "y": y,
                                                    "embedded": embedded})
                    last = pos
            await asyncio.sleep(1 / 30)

    def _can_offer_mobile(self, sess: ClientSession, auth: dict) -> bool:
        return (auth.get("mobile_video") == 1 and sess.mode == "webcodecs"
                and self.config.use_tls and self.udp._raw_sock is not None
                and self.udp.port == self.config.port + 1
                and self.video.config.codec in ("hevc", "h264")
                and sess.ws.transport.get_extra_info("ssl_object") is not None)

    def _can_recover_mobile(self, sess: ClientSession) -> bool:
        return (sess.mobile_recovery and sess.mobile_annex_b
                and self.udp._codec_id in (CODEC_H264, CODEC_HEVC))

    @staticmethod
    def _end_trial(sess: ClientSession, path: MobileVideo | None) -> None:
        if path is None or sess.trial is not path:
            return
        if sess.trial_timer:
            sess.trial_timer.cancel()
            sess.trial_timer = None
        sess.trial = None
        if sess.mobile is not path:
            path.close()

    async def _mobile_retry(self, sess: ClientSession, msg: dict) -> None:
        # Only the already-authorized main WSS socket can create or transfer
        # ownership of a UDP path. No address or port comes from this message.
        if (self._stopping or self.clients.get(sess.ws) is not sess or not sess.mobile_recovery
                or self._account_revoked(sess.grant)):
            return
        trial = sess.trial
        kind = msg["type"]
        ready = (sess.mobile is None and sess.last_init is not None
                 and sess.last_init is self.video.init_info and self._can_recover_mobile(sess))
        if kind == "mobile_retry":
            now = time.monotonic()
            if (not ready or trial or now < sess.retry_after or self.udp._raw_sock is None
                    or self.udp.port != self.config.port + 1):
                return
            sess.retry_after = now + 4
            trial = sess.trial = MobileVideo(_UdpPacer())
            sess.trial_bytes = 0
            sess.trial_timer = asyncio.get_running_loop().call_later(5, self._end_trial, sess, trial)
            await self._send_json(sess.ws, dict(trial.offer, type="mobile_retry_offer",
                                               generation=self.udp._stream_gen, codec_id=self.udp._codec_id))
            return

        ident = msg.get("id")
        if not isinstance(ident, str) or len(ident) != 16:
            return
        if trial and ident == trial.id.hex():
            if kind == "mobile_cancel":
                self._end_trial(sess, trial)
                return
            if ready and trial.ready and trial.last_id:
                sess.mobile = trial
                sess.chosen_wss = ""
                self._end_trial(sess, trial)
                self._clear_wss_video(sess)
                return
        if kind == "mobile_promote" and (not sess.mobile or ident != sess.mobile.id.hex()):
            # A very late promotion raced expiry. The phone can resume the
            # still-running WSS stream without restarting any other session.
            await self._send_json(sess.ws, {"type": "mobile_abort", "id": ident})

    @staticmethod
    def _clear_comparison(sess: ClientSession, *, chosen: bool = False) -> None:
        trial = sess.comparison
        if trial is None:
            return
        if trial.timer:
            trial.timer.cancel()
        sess.comparison = None
        if chosen:
            # Keep WSS sequence numbers, outstanding ACKs and queued deltas.
            sess.chosen_wss = trial.ident
        else:
            PureViewServer._clear_wss_video(sess)

    def _expire_comparison(self, sess: ClientSession, trial: _WssComparison) -> None:
        if sess.comparison is not trial:
            return
        self._clear_comparison(sess)
        if not self._stopping and self.clients.get(sess.ws) is sess and not self._account_revoked(sess.grant):
            asyncio.create_task(self._send_json(sess.ws, {"type": "mobile_compare_end", "id": trial.ident}))

    async def _mobile_compare(self, sess: ClientSession, msg: dict) -> None:
        if (not sess.mobile_compare or self._stopping or self.clients.get(sess.ws) is not sess
                or self._account_revoked(sess.grant)):
            return
        kind = msg["type"]
        trial = sess.comparison
        path = sess.mobile
        ready = (path is not None and path.ready and sess.last_init is not None
                 and sess.last_init is self.video.init_info and self._can_recover_mobile(sess))
        if kind == "mobile_compare":
            now = time.monotonic()
            gen = msg.get("generation")
            if (not ready or trial or sess.trial or now < sess.compare_after or self._write_busy(sess)
                    or type(gen) is not int or gen != self.udp._stream_gen):
                return
            sess.compare_after = now + 4
            trial = _WssComparison(gen)
            # No binary samples before the phone receives the trial boundary.
            try:
                await sess.ws.send(json.dumps({"type": "mobile_compare_begin",
                                               "id": trial.ident, "generation": gen}))
            except Exception:
                return
            if (self._stopping or self.clients.get(sess.ws) is not sess or self._account_revoked(sess.grant)
                    or sess.mobile is not path or not path.ready or gen != self.udp._stream_gen
                    or sess.last_init is not self.video.init_info):
                return
            self._clear_wss_video(sess)
            sess.comparison = trial
            trial.timer = asyncio.get_running_loop().call_later(2, self._expire_comparison, sess, trial)
            self._recover_mobile(sess, time.monotonic())
            return

        ident = msg.get("id")
        if not isinstance(ident, str) or len(ident) != 16 or ident == sess.chosen_wss:
            return
        if trial is not None and ident == trial.ident:
            if kind == "mobile_keep_udp":
                self._clear_comparison(sess)
                return
            # The first reference must already have reached this same viewer.
            if (ready and trial.generation == self.udp._stream_gen
                    and 0 < trial.key_seq <= sess.last_acked_seq):
                self._clear_comparison(sess, chosen=True)
                sess.mobile = None
                path.close()
                await self._send_json(sess.ws, {"type": "mobile_chosen_wss", "id": ident,
                                               "generation": trial.generation, "codec_id": self.udp._codec_id})
                return
            self._clear_comparison(sess)
        if kind == "mobile_choose_wss":
            await self._send_json(sess.ws, {"type": "mobile_compare_end", "id": ident})

    @staticmethod
    def _close_mobile(sess: ClientSession) -> None:
        PureViewServer._clear_comparison(sess)
        PureViewServer._end_trial(sess, sess.trial)
        if sess.mobile_timer:
            sess.mobile_timer.cancel()
            sess.mobile_timer = None
        if sess.mobile is not None:
            sess.mobile.close()
            sess.mobile = None
            sess.last_init = None

    async def _fallback_mobile(self, sess: ClientSession, path: MobileVideo) -> None:
        if self._stopping or self.clients.get(sess.ws) is not sess or sess.mobile is not path:
            return
        self._close_mobile(sess)
        self._clear_wss_video(sess)
        await self._send_json(sess.ws, {"type": "mobile_wss"})
        await self._ensure_pipelines_started()
        if self.video.init_info is not None:
            await self._send_stream(sess, self.video.init_info)

    def _recover_mobile(self, sess: ClientSession, now: float) -> None:
        # No encoder restart. Once TCP drains, request a fresh reference rather
        # than waiting a full GOP. Keep repeated requests from flooding NVENC.
        if now >= sess.next_mobile_idr:
            sess.next_mobile_idr = now + 0.5
            self.video.request_idr()

    def _mobile_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if self._stopping:
            return
        for sess in self.clients.values():
            path = sess.mobile or sess.trial
            if not path or path.id != data[3:11] or path.ready or self._account_revoked(sess.grant):
                continue
            reply = path.handle(data, addr, time.monotonic())
            if reply:
                self.udp._send(addr, reply)
            if path.ready:
                if sess.mobile_timer:
                    sess.mobile_timer.cancel()
                    sess.mobile_timer = None
                try:
                    path.start(self.udp._raw_sock)
                except Exception:
                    if path is sess.trial:
                        self._end_trial(sess, path)
                    else:
                        asyncio.create_task(self._fallback_mobile(sess, path))
                    return
                if path is sess.trial:
                    self._recover_mobile(sess, time.monotonic())
                elif self.video.init_info is not None:
                    asyncio.create_task(self._send_stream(sess, self.video.init_info))
            return

    async def _send_stream(self, sess: ClientSession, info: StreamInitInfo, *,
                           keyframe_pending: bool = False) -> None:
        if (self._stopping or self.clients.get(sess.ws) is not sess or sess.last_init is info
                or self.video.init_info is not None and self.video.init_info is not info):
            return
        path = sess.mobile
        self._clear_comparison(sess)
        sess.chosen_wss = ""
        self._end_trial(sess, sess.trial)
        recovery = self._can_recover_mobile(sess)
        if path is not None or (sess.mobile_annex_b and not info.init_segment) or recovery:
            if path is not None and not path.ready:
                return
            codec = self.udp._codec_id
            if codec not in (CODEC_H264, CODEC_HEVC):
                # Avoid awaiting a pipeline restart inside its init callback.
                if path is not None:
                    asyncio.create_task(self._fallback_mobile(sess, path))
                return
            msg = {"type": "video_init", "stream": {
                "codec": "hvc1" if codec == CODEC_HEVC else "avc1",
                "width": info.width, "height": info.height, "annex_b": True, "description_b64": ""}}
            if recovery and sess.mobile_compare:
                msg["mobile_compare"] = 1
            if path is not None:
                msg.update(type="mobile_init", generation=self.udp._stream_gen, codec_id=codec, mobile_nack=1)
            elif recovery:
                msg.update(mobile_recovery=1, generation=self.udp._stream_gen, codec_id=codec)
        elif info.init_segment:
            msg = {"type": "video_init", "stream": info.to_meta_dict()}
        else:
            return
        if path is not None or sess.mobile_annex_b:
            # HDR changes restart the encoder and its PTS clock even at identical
            # size/codec. Identify that boundary on WSS too, including when UDP
            # recovery wasn't negotiated. A transport handover keeps the same ID.
            msg["stream"]["stream_gen"] = self.udp._stream_gen
            if keyframe_pending:
                sess.next_mobile_idr = 0.0  # The previous encoder's cooldown no longer applies.
        if sess.mobile_annex_b:
            self._clear_wss_video(sess)
        sess.last_init = info
        sess.needs_keyframe = True
        runtime = {**self._last_runtime_meta, **self._viewer_status()}
        if sess.mobile_annex_b:
            runtime["mobile_hdr_restore"] = True
        await self._send_json(sess.ws, {**msg, "video_config": asdict(self.video.config), "runtime": runtime})
        if not keyframe_pending and sess.mobile is path and (path is not None or sess.mobile_annex_b):
            self.video.request_idr()

    async def _on_video_init(self, info: StreamInitInfo, runtime_meta: dict) -> None:
        self._cancel_direct_timer()
        self._last_runtime_meta = runtime_meta
        if runtime_meta.get("hdr_fallback"):
            update = {"type": "config_updated", "video_config": asdict(self.video.config)}
            self.udp.notify_video_settings(update)
            await self._broadcast_json(update)
        self.udp.on_video_init(info, runtime_meta)
        # native_encode.samples validates the first IDR with its parameter
        # sets before publishing init. Forcing another here doubles the
        # startup burst and consumes the 500 ms recovery budget.
        keyframe_pending = runtime_meta.get("native_nvenc", False)
        for sess in list(self.clients.values()):
            await self._send_stream(sess, info, keyframe_pending=keyframe_pending)

    async def _on_video_error(self, message: str) -> None:
        await self._broadcast_json({"type": "notice", "level": "warn", "message": message})

    async def _on_video_frame(self, sample: MediaSample, capture_ts_ms: int) -> None:
        elem = await self.udp.on_video_frame(sample, capture_ts_ms) if self.udp.client_count else None
        for sess in self.clients.values():
            path = sess.mobile or sess.trial
            if not path or not path.ready or sess.last_init is None or sess.last_init is not self.video.init_info:
                continue
            try:
                if elem is None:
                    elem = self.udp.video_payload(sample)
                if self._stopping or self._account_revoked(sess.grant):
                    self._close_mobile(sess)
                    continue
                if path is sess.trial and (sess.trial_bytes + len(elem) > 2 * 1024 * 1024 or path.last_id >= 32):
                    self._end_trial(sess, path)
                    continue
                sent = path.send(elem, sample.is_keyframe, self.udp._codec_id, self.udp._stream_gen,
                                 capture_ts_ms, sample.timestamp_us, self.video.config.fps)
                if path is sess.trial and sent:
                    # A single encoder feeds both paths only until the phone
                    # validates the reference. Bound traffic even without ACK.
                    if not sess.trial_bytes:
                        sess.trial_timer.cancel()
                        sess.trial_timer = asyncio.get_running_loop().call_later(
                            0.75, self._end_trial, sess, path)
                    sess.trial_bytes += len(elem)
                if path.ready:
                    continue
            except Exception:
                path.close()
            if path is sess.trial:
                self._end_trial(sess, path)
            else:
                asyncio.create_task(self._fallback_mobile(sess, path))
        if not any(s.comparison or (s.mobile is None and (sample.raw_fragment or s.mobile_annex_b))
                   for s in self.clients.values()):
            return

        flags = 1 if sample.is_keyframe else 0
        now = time.monotonic()
        frame_ms = max(8.0, 1000.0 / max(15, self.video.config.fps))

        # Several complete fragments can be ready in one read. Give the
        # previous send a single scheduler turn before treating it as stalled.
        # Never block capture on the network or another viewer.
        if any(session.sending_video for session in self.clients.values()):
            await asyncio.sleep(0)
        for sess in list(self.clients.values()):
            if sess.mobile is not None and sess.comparison is None:
                continue
            if sess.mobile_annex_b:
                # A new WSS decoder must see its description before the IDR.
                if sess.last_init is None or sess.last_init is not self.video.init_info:
                    continue
                payload = sample.sample_data
                if not sess.last_init.init_segment or self._can_recover_mobile(sess):
                    if elem is None:
                        elem = self.udp.video_payload(sample)
                    payload = elem
                trial = sess.comparison
                if trial is not None:
                    if not trial.frames and not sample.is_keyframe:
                        continue
                    # Account for queued samples too. A slow WSS path must
                    # not create prolonged competing traffic on the same link.
                    packet_bytes = len(payload) + 18  # Include the WebCodecs header as on Android.
                    if trial.frames >= 48 or trial.size + packet_bytes > 2 * 1024 * 1024:
                        self._expire_comparison(sess, trial)
                        continue
                    if not trial.frames:
                        trial.timer.cancel()
                        trial.timer = asyncio.get_running_loop().call_later(1, self._expire_comparison, sess, trial)
                    trial.frames += 1
                    trial.size += packet_bytes
                self._phone_wss_frame(sess, payload, sample, capture_ts_ms, now)
                continue
            if not sample.raw_fragment:
                continue
            in_flight = sess.last_sent_seq - sess.last_acked_seq
            max_in_flight = max(3, min(8, int(sess.rtt_ms / frame_ms) + 2))
            window_full = (
                sess.last_acked_seq > 0
                and in_flight >= max_in_flight
                and not (sample.is_keyframe and (now - sess.last_sent_time) > 0.35)
            )

            if self._write_busy(sess) or window_full:
                self._drop_wss(sess, now)
                continue
            if sess.needs_keyframe and not sample.is_keyframe:
                continue
            payload = sample.raw_fragment if sess.mode == "mse" else sample.sample_data
            self._start_wss_send(sess, payload, flags, capture_ts_ms, sample.timestamp_us, now)

    @staticmethod
    def _write_busy(sess: ClientSession) -> bool:
        if sess.sending_video:
            return True
        try:
            transport = sess.ws.transport
            return transport is not None and transport.get_write_buffer_size() > 196_608
        except Exception:
            return False

    @staticmethod
    def _clear_wss_video(sess: ClientSession) -> None:
        # A new stream or transport never inherits a prior delta or stale ACK debt.
        sess.wss_tail.clear()
        sess.last_acked_seq = sess.last_sent_seq
        sess.wss_damaged = False
        sess.needs_keyframe = True

    def _drop_wss(self, sess: ClientSession, now: float, count: int = 1) -> None:
        if sess.comparison is not None:
            # The alternate path failed. Leave UDP and its bitrate alone.
            self._expire_comparison(sess, sess.comparison)
            return
        count += len(sess.wss_tail)
        sess.wss_tail.clear()
        sess.dropped_frames += count
        sess.window_drops += count
        sess.last_media_drop = now
        sess.wss_damaged = sess.mobile_annex_b
        sess.needs_keyframe = True

    def _phone_wss_busy(self, sess: ClientSession) -> bool:
        # Android ACKs every WSS frame. Bound backlog even during the first
        # round trip, when EasyTier can absorb many frames into its local socket.
        frame_ms = max(8.0, 1000.0 / max(15, self.video.config.fps))
        limit = max(4, min(12, int(sess.rtt_ms / frame_ms) + 3))
        return sess.last_sent_seq - sess.last_acked_seq >= limit or self._write_busy(sess)

    def _phone_wss_frame(self, sess: ClientSession, data: bytes, sample: MediaSample,
                         capture_ms: int, now: float) -> None:
        if sample.is_keyframe:
            sess.wss_tail.clear()  # A new reference supersedes the waiting chain.
        elif sess.wss_tail:
            self._drain_wss(sess, now)
            if sess.mobile is not None and sess.comparison is None:
                return
        busy = self._phone_wss_busy(sess)
        if not sample.is_keyframe and sess.needs_keyframe:
            # Count the entire outage, not just the first lost frame. Otherwise
            # the phone sees almost no congestion while waiting for repeated IDRs.
            if sess.wss_damaged:
                self._drop_wss(sess, now)
            if not busy:
                self._recover_mobile(sess, now)
            return
        if busy:
            # A large IDR write or jittery ACK can overlap a couple of
            # consecutive deltas. Keep only a small, contiguous tail. No
            # buffering on a healthy connection and no second concurrent write.
            # Give the larger key write a little more time without raising
            # the byte limit or extending the grace period for later frames.
            limit, grace = (5, 0.085) if sess.wss_writing_key else (3, 0.050)
            if (not sample.is_keyframe and (sess.sending_video or sess.last_sent_seq > sess.last_acked_seq)
                    and len(sess.wss_tail) < limit
                    and sum(len(item.payload) for item in sess.wss_tail) + len(data) <= 262_144):
                sess.wss_tail.append(_WssDelta(data, sample.timestamp_us, capture_ms, now + grace))
            else:
                self._drop_wss(sess, now)
            return
        self._start_wss_send(sess, data, int(sample.is_keyframe), capture_ms, sample.timestamp_us, now)

    def _phone_wss_active(self, sess: ClientSession) -> bool:
        return (not self._stopping and self.clients.get(sess.ws) is sess
                and (sess.mobile is None or sess.comparison is not None)
                and sess.last_init is self.video.init_info and not self._account_revoked(sess.grant))

    def _drain_wss(self, sess: ClientSession, now: float) -> None:
        if not self._phone_wss_active(sess):
            sess.wss_tail.clear()
            return
        if sess.wss_tail and now > sess.wss_tail[0].deadline:
            self._drop_wss(sess, now, 0)
        if sess.needs_keyframe:
            sess.wss_tail.clear()
            # A static desktop might not produce another frame after a stall.
            # Ask for a clean reference as soon as the write or ACK completes.
            if sess.wss_damaged and not self._phone_wss_busy(sess):
                self._recover_mobile(sess, now)
        elif sess.wss_tail and not self._phone_wss_busy(sess):
            delta = sess.wss_tail.pop(0)
            self._start_wss_send(sess, delta.payload, 0, delta.capture_ms, delta.timestamp_us, now)

    def _start_wss_send(self, sess: ClientSession, data: bytes, flags: int,
                        capture_ms: int, pts_us: int, now: float) -> None:
        # Sequence numbers are assigned on dispatch, never on queueing.
        sess.needs_keyframe = False
        sess.wss_damaged = False
        sess.last_sent_seq += 1
        seq = sess.last_sent_seq
        sess.last_sent_time = now
        if sess.mode == "mse":
            pkt = struct.pack(">BBII", PKT_VIDEO_MSE, flags, seq, capture_ms) + data
        else:
            pkt = struct.pack(">BBIIQ", PKT_VIDEO_WEBCODECS, flags, seq, capture_ms, pts_us) + data
        sess.sending_video = True
        sess.wss_writing_key = bool(flags)
        asyncio.create_task(self._deliver_video(sess, pkt))

    async def _deliver_video(self, sess: ClientSession, pkt: bytes) -> None:
        try:
            # A stream change or handover may have happened before this task
            # first ran. _clear_wss_video retires the scheduled sequence.
            if sess.mobile_annex_b and (not self._phone_wss_active(sess)
                                        or sess.last_acked_seq >= sess.last_sent_seq):
                return
            await sess.ws.send(pkt)
            if sess.comparison and not sess.comparison.key_seq and pkt[1] & 1:
                sess.comparison.key_seq = struct.unpack_from(">I", pkt, 2)[0]
            sess.sent_frames += 1
            sess.window_sent += 1
        except Exception:
            self._drop_wss(sess, time.monotonic())
            return
        finally:
            sess.sending_video = False
            sess.wss_writing_key = False
        if sess.wss_tail or sess.wss_damaged:
            self._drain_wss(sess, time.monotonic())

    async def _on_audio_meta(self, meta: dict) -> None:
        await self._broadcast_json({"type": "audio_meta", "audio": meta})

    async def _on_audio_packet(self, payload: bytes, ts_ms: int, is_opus: bool) -> None:
        if self.udp.client_count > 0 and payload:
            self.udp.on_audio_packet(payload, ts_ms, is_opus)
        if not self.clients or not payload:
            return
        pkt_type = PKT_AUDIO_OPUS if is_opus else PKT_AUDIO_PCM
        pkt = struct.pack(">BI", pkt_type, ts_ms) + payload
        for ws, sess in list(self.clients.items()):
            if not sess.audio_enabled:
                continue
            try:
                if ws.transport is not None and ws.transport.get_write_buffer_size() > 512_000:
                    continue
                asyncio.create_task(self._deliver_audio(ws, pkt))
            except Exception:
                pass

    async def _deliver_audio(self, ws: ServerConnection, pkt: bytes) -> None:
        try:
            await ws.send(pkt)
        except Exception:
            pass

    def _build_viewer_state(self) -> dict:
        # Native and mobile viewers only consume these fields. Skip CLI/DNS
        # probes and exclude web-only pairing credentials from their login.
        return {
            "monitors": [m.to_dict() for m in list_monitors()],
            "video_config": asdict(self.video.config),
            "hot_bitrate": self.video.hot_bitrate,
        }

    async def _get_state_payload(self) -> dict:
        # EasyTier CLI, DNS and GPU probes can block for seconds on Windows.
        return await asyncio.to_thread(self._build_state_payload)

    def _build_state_payload(self) -> dict:
        et_status = self.easytier.get_status()
        net_info = get_network_info(
            easytier_ip=et_status.ipv4 or (self.config.easytier.target_ip if self.config.easytier.enabled else ""),
            easytier_running=et_status.running,
        )
        pair_token = self.config.make_pair_token()
        return {
            "gpu": detect_gpu_info(),
            **self._build_viewer_state(),
            "audio_config": asdict(self.config.audio),
            "easytier_config": asdict(self.config.easytier),
            "easytier": et_status.to_dict(),
            "pair_token": pair_token,
            "network": {
                "hostname": net_info.hostname,
                "lan_ips": net_info.lan_ips,
                "easytier_ip": net_info.easytier_ip,
                "easytier_running": net_info.easytier_running,
                "urls": net_info.build_urls(self.config.port, self.config.use_tls, pair_token),
            },
        }

    async def _handle_ctrl_ws(self, ws: ServerConnection, sid: str) -> None:
        """Dedicated low-latency control/input/ACK WebSocket completely isolated from video traffic."""
        self._configure_low_latency_socket(ws)
        sess = self._sessions_by_id.get(sid)
        # Account and mobile comparison clients use one pinned TLS socket
        # for both ACKs and transport decisions.
        if sess is None or sess.mobile_compare or (sess.grant and sess.grant.policy == "account"):
            await ws.close(4003, "Invalid session")
            return
        sess.ctrl_ws = ws
        try:
            async for msg in ws:
                if isinstance(msg, (bytes, bytearray)):
                    self._handle_binary_input(sess, msg)
                elif isinstance(msg, str):
                    await self._handle_json_message(sess, msg, reply_ws=ws)
        except ConnectionClosed:
            pass
        finally:
            if sess.ctrl_ws is ws:
                sess.ctrl_ws = None

    async def _wait_mobile_detach(self, ip: str, auth: dict) -> None:
        """Allow the previous phone's close to race its next TLS handshake.

        This is a wait only. Never evict a live connection on the basis of
        an unsigned hello. Normal challenge, signature and revocation checks
        still run after the wait, even on timeout or a concurrent logout.
        """
        key = auth.get("public_key")
        grants = getattr(self.config, "account_grants", None)
        if (ip != "127.0.0.1" or auth.get("mobile_video") != 1 or self._stopping
                or not valid_public_key(key) or not grants):
            return
        for previous in self.clients.values():
            grant = previous.grant
            if (grant and grant.policy == "account"
                    and grants.occupies(key, grant.public_key, grant.response_hash)):
                try:
                    await asyncio.wait_for(previous.detached.wait(), _MOBILE_DRAIN_SECONDS)
                except asyncio.TimeoutError:
                    pass
                return

    async def _handle_ws(self, ws: ServerConnection) -> None:
        # Route dedicated control channel /ws/ctrl?sid=...
        req_path = ws.request.path if getattr(ws, "request", None) is not None else "/ws"
        parsed = urlparse(req_path)
        if parsed.path == "/ws/files":
            await serve_files(self, ws)
            return
        if parsed.path == "/ws/ctrl":
            sid = (parse_qs(parsed.query).get("sid") or [""])[0]
            await self._handle_ctrl_ws(ws, sid)
            return

        files_only = parsed.path == "/ws/file-session"
        if files_only and (not self.config.use_tls or not self.config.file_transfer_enabled
                           or not ws.transport or ws.transport.get_extra_info("ssl_object") is None):
            await ws.close(4003, "File exchange unavailable")
            return
        # Video/main WebSocket: cap OS TCP send buffer to 256KB to eliminate multi-second kernel bufferbloat
        self._configure_low_latency_socket(ws, sndbuf=262_144)
        ip = self._remote_ip(ws)

        async def receive_auth() -> dict | None:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=_CHALLENGE_TTL)
            except (asyncio.TimeoutError, ConnectionClosed):
                return None
            msg = self._parse_auth(raw) if isinstance(raw, str) else None
            return msg if msg and msg.get("type") == "auth" else None

        auth = await receive_auth()
        if not self._check_rate_limit(ip):
            await self._send_json(ws, {"type": "auth_fail", "reason": "尝试次数过多，请 1 分钟后再试"})
            await ws.close(4003, "Rate limited")
            return

        # Only this socket can answer its challenge, and only once.
        challenge = None
        if auth and auth.get("proof_mode") == "account" and (
                not self.config.use_tls or not ws.transport or ws.transport.get_extra_info("ssl_object") is None):
            auth = None
        if files_only and auth and auth.get("proof_mode") not in ("password", "device"):
            auth = None
        if auth and auth.get("proof_mode") == "account":
            await self._wait_mobile_detach(ip, auth)
        if auth and "proof_mode" in auth:
            challenge = self._issue_challenge(ip, auth)
            if challenge:
                await self._send_json(ws, challenge.payload())
                auth = await receive_auth()
        grant = self._verify_auth(auth, challenge, files_only=files_only) if auth and self._check_rate_limit(ip) else None
        if grant is None:
            self._record_auth_fail(ip)
            await self._send_json(ws, {"type": "auth_fail", **self._auth_failure(auth)})
            await ws.close(4003, "Invalid credentials")
            return

        if not self.update_gate.enter():
            self._release_account(grant)
            await ws.close(1012, "Host restarting")
            return
        try:
            if files_only:
                await self._run_file_session(ws, ip, auth, grant)
            else:
                await self._run_ws_session(ws, ip, auth, grant)
        finally:
            self.update_gate.leave()
            self._release_account(grant)

    async def _run_file_session(self, ws, ip, auth, grant):
        # Never register with video, input, clipboard, or /ws/ctrl.
        name = "".join(c for c in str(auth.get("client_name") or "")[:48] if c.isprintable()).strip() or ip
        if grant.policy == "approval":
            await self._send_json(ws, {"type": "auth_pending"})
            if not await self._request_approval(name, ip, ws, files_only=True):
                await self._send_json(ws, {"type": "auth_fail", "reason": "文件传输请求被拒绝或已超时"})
                return
        if (not self._auth_still_valid(auth, grant) or not self.config.file_transfer_enabled
                or len(self._file_sessions) >= self.config.max_clients):
            await self._send_json(ws, {"type": "auth_fail", "reason": "文件传输未启用、验证过期或连接数已满"})
            return
        session = ClientSession(ws, ip, mode="files", audio_enabled=False, grant=grant,
                                files_token=secrets.token_hex(32))
        self._file_sessions[ws] = session
        try:
            if self.on_event:
                self.on_event(f"仅文件传输 · {name} 已连接")
            await self._send_json(ws, {"type": "auth_ok", "files_v": 2, "files_token": session.files_token})
            auth.clear()
            while (not self._stopping and self.config.file_transfer_enabled
                   and self.config.use_tls and session.grant.device_id == self.config.device_id):
                try:
                    # Heartbeats are WebSocket ping/pong only. No commands allowed.
                    await asyncio.wait_for(ws.recv(), 1)
                    break
                except asyncio.TimeoutError:
                    continue
        except ConnectionClosed:
            pass
        finally:
            self._file_sessions.pop(ws, None)
            disconnect_files(session)
            if self.on_event:
                self.on_event("仅文件传输 · 已断开")

    def _revoke_account_ws(self, sess: ClientSession) -> None:
        self.clients.pop(sess.ws, None)
        self._sessions_by_id.pop(sess.session_id, None)
        self._close_mobile(sess)
        self.input_ctrl.release_all()
        asyncio.create_task(sess.ws.close(4003, "Account access revoked"))

    async def _run_ws_session(self, ws: ServerConnection, ip: str, auth: dict, grant: AuthGrant) -> None:
        if len(self.clients) >= self.config.max_clients:
            await self._send_json(ws, {"type": "auth_fail", "reason": "已达最大并发连接数上限"})
            await ws.close(4008, "Max clients")
            return

        client_name = "".join(c for c in str(auth.get("client_name") or "")[:48] if c.isprintable()).strip() or ip
        if grant.policy == "approval":
            await self._send_json(ws, {
                "type": "auth_pending",
                "message": "授权码已通过，正在等待被控电脑确认",
            })
            if self.on_event:
                self.on_event(f"收到连接请求：{client_name} ({ip})，等待本机确认授权")
            if not await self._request_approval(client_name, ip, ws, grant.public_key):
                await self._send_json(ws, {"type": "auth_fail", "reason": "远端电脑拒绝了本次控制请求（或确认超时）"})
                await ws.close(4004, "Denied by host")
                if self.on_event:
                    self.on_event(f"已拒绝连接请求：{client_name}")
                return

        # Finish the slow probe before registering this socket for broadcasts.
        mode = "mse" if auth.get("mode") == "mse" else "webcodecs"
        mobile_viewer = (mode == "webcodecs" and self.config.use_tls
                         and (auth.get("mobile_video") == 1 or auth.get("mobile_cursor") == 1)
                         and ws.transport is not None and ws.transport.get_extra_info("ssl_object") is not None)
        state = None
        if self._auth_still_valid(auth, grant):
            # A mobile viewer also uses this state when UDP is unavailable.
            # The login authority and its validity checks remain independent.
            if grant.policy == "account" or mobile_viewer:
                state = await asyncio.to_thread(self._build_viewer_state)
            else:
                state = await self._get_state_payload()
        confirmed = False
        if state is not None and grant.resume:
            confirmed = await self._confirm_account(grant, auth, client_name)
        if state is None or not self._auth_still_valid(auth, grant) or grant.resume and not confirmed:
            await self._send_json(ws, {"type": "auth_fail", "reason": "授权已失效，请重新连接"})
            await ws.close(4003, "Authorization expired")
            return
        if len(self.clients) >= self.config.max_clients:
            await ws.close(4008, "Max clients")
            return
        audio_en = bool(auth.get("audio", True))
        sess = ClientSession(ws=ws, remote_ip=ip, mode=mode, audio_enabled=audio_en, grant=grant)
        if mobile_viewer and auth.get("mobile_annex_b") is True:
            sess.mobile_annex_b = True
            # Conservative initial window until the phone reports a real RTT.
            sess.rtt_ms = 90.0
        pointer_task = None
        wants_pointer = mobile_viewer and auth.get("mobile_cursor") == 1
        if self._can_offer_mobile(sess, auth):
            sess.mobile = MobileVideo(_UdpPacer())
            sess.mobile_recovery = sess.mobile_annex_b and auth.get("mobile_recovery") == 1
            sess.mobile_compare = sess.mobile_recovery and auth.get("mobile_compare") == 1
        self.clients[ws] = sess
        self._sessions_by_id[sess.session_id] = sess
        log.info("Client connected from %s (%s, mode=%s, total=%d)", client_name, ip, mode, len(self.clients))
        if self.on_event:
            source = "同账号设备" if grant.policy == "account" else "远程设备"
            self.on_event(f"{source}已接入：{client_name}（当前在线 {len(self.clients)} 台）")

        try:
            if grant.policy == "account":
                if not grant.resume and "trust_key" in auth:
                    confirmed = await self._confirm_account(grant, auth, client_name)
                if confirmed:
                    state = dict(state, account_trust=True)
                self._watch_account(grant, lambda: self.clients.get(ws) is sess, lambda: self._revoke_account_ws(sess))
                if self.clients.get(ws) is not sess:
                    return
            if mobile_viewer and auth.get("files_v") == 1 and self.config.file_transfer_enabled:
                sess.files_token = secrets.token_hex(32)
                state = dict(state, files_token=sess.files_token, files_v=2)
            await self._send_json(ws, {"type": "auth_ok", "session_id": sess.session_id, **state})
            if sess.mobile is not None:
                path = sess.mobile
                sess.mobile_timer = asyncio.get_running_loop().call_later(
                    4, lambda: asyncio.create_task(self._fallback_mobile(sess, path)))
                await self._send_json(ws, path.offer)
            await self._ensure_pipelines_started(single_cursor=wants_pointer or sess.mobile is not None)
            if self._account_revoked(grant):
                return

            # Send current init info immediately if encoder was already running
            if self.video.init_info is not None:
                await self._send_stream(sess, self.video.init_info)
            await self._send_json(ws, {"type": "audio_meta", "audio": self.audio.meta})
            if wants_pointer:
                pointer_task = asyncio.create_task(self._phone_pointer(sess), name="mobile-pointer")

            async for msg in ws:
                if self._account_revoked(grant):
                    return
                if isinstance(msg, (bytes, bytearray)):
                    self._handle_binary_input(sess, msg)
                elif isinstance(msg, str):
                    if await self._handle_json_message(sess, msg, reply_ws=ws) and mobile_viewer:
                        break
        except ConnectionClosed:
            pass
        except Exception as exc:
            log.debug("Client session ended (%s): %s", ip, exc)
        finally:
            self.clients.pop(ws, None)
            self._sessions_by_id.pop(sess.session_id, None)
            disconnect_files(sess)
            self._close_mobile(sess)
            self.input_ctrl.release_all()
            # Drop the old lease before waiting for pointer, socket or GPU
            # shutdown. The outer finally also handles failures before registration.
            # Release checks the response hash, so late cleanup cannot revoke a new lease.
            self._release_account(grant)
            sess.detached.set()
            if pointer_task is not None:
                pointer_task.cancel()
                await asyncio.gather(pointer_task, return_exceptions=True)
            if sess.ctrl_ws is not None:
                try:
                    await sess.ctrl_ws.close(1000, "Main closed")
                except Exception:
                    pass
            log.info("Client disconnected from %s (remaining=%d)", ip, len(self.clients))
            if self.on_event:
                self.on_event(f"远程设备已断开：{client_name}（剩余 {len(self.clients)} 台）")
            await self._maybe_stop_pipelines_if_idle()

    def _handle_binary_input(self, sess: ClientSession, data: bytes | bytearray) -> None:
        if not data:
            return
        cmd = data[0]
        if cmd == IN_MOUSE_ABS and len(data) >= 5:
            x_u16, y_u16 = struct.unpack_from(">HH", data, 1)
            self.input_ctrl.move_abs(x_u16 / 65535.0, y_u16 / 65535.0, self.video.active_monitor)
        elif cmd == IN_MOUSE_REL and len(data) >= 5:
            dx, dy = struct.unpack_from(">hh", data, 1)
            self.input_ctrl.move_rel(dx, dy)
        elif cmd == IN_MOUSE_BTN and len(data) >= 3:
            self.input_ctrl.mouse_button(int(data[1]), bool(data[2]))
        elif cmd == IN_MOUSE_WHEEL and len(data) >= 5:
            dx, dy = struct.unpack_from(">hh", data, 1)
            self.input_ctrl.mouse_wheel(dx, dy)
        elif cmd == IN_FRAME_ACK and len(data) >= 5:
            ack_seq = struct.unpack_from(">I", data, 1)[0]
            if sess.last_acked_seq < ack_seq <= sess.last_sent_seq:
                sess.last_acked_seq = ack_seq
                if sess.wss_tail or sess.wss_damaged:
                    self._drain_wss(sess, time.monotonic())

    async def _apply_easytier_settings(self, msg: dict, *, local_dual_stack: bool | None = None,
                                       local_shanghai: bool | None = None) -> bool:
        async with self._easytier_lock:
            current = self.config.easytier
            peers_in = msg.get("peers", current.peers)
            if isinstance(peers_in, str):
                peers_list = [p.strip() for p in peers_in.replace(",", "\n").splitlines() if p.strip()]
            elif isinstance(peers_in, list):
                peers_list = [str(p).strip() for p in peers_in if str(p).strip()]
            else:
                peers_list = list(current.peers)
            ec = replace(
                current,
                enabled=bool(msg.get("enabled", current.enabled)),
                auto_start=bool(msg.get("auto_start", current.auto_start)),
                # Pairing credentials are managed on the host, never by a remote viewer.
                ipv4=str(msg.get("ipv4", current.ipv4)),
                peers=peers_list,
                # Only a local action can change which interfaces accept mesh traffic.
                dual_stack=current.dual_stack if local_dual_stack is None else local_dual_stack,
                shanghai_relay=current.shanghai_relay if local_shanghai is None else local_shanghai,
                enable_kcp=bool(msg.get("enable_kcp", current.enable_kcp)),
            ).sanitize()
            ec.ensure_secrets()
            if ec == current:
                return False
            self.config.easytier = ec
            if self.config_path is not None:
                try:
                    await asyncio.to_thread(self.config.save, self.config_path)
                except Exception:
                    self.config.easytier = current
                    raise
                # AppConfig.save may restore pairing-derived network credentials.
                if ec == current:
                    self.config.easytier = current
                    return False
            if self.manage_easytier:
                await self.easytier.restart(ec)
            return True

    async def _handle_json_message(self, sess: ClientSession, raw: str, reply_ws: ServerConnection | None = None) -> bool | None:
        """Return True only for a main-channel disconnect from this session."""
        out_ws = reply_ws or sess.ctrl_ws or sess.ws
        try:
            msg = json.loads(raw)
        except Exception:
            return
        mtype = msg.get("type")

        if sess.grant and sess.grant.policy == "account" and (
                mtype == "set_easytier" or (mtype == "action" and msg.get("action") == "refresh_network")):
            return
        if mtype == "ping":
            if "rtt" in msg and isinstance(msg.get("rtt"), (int, float)) and msg["rtt"] >= 0:
                sess.rtt_ms = float(msg["rtt"])
            mobile = sess.mobile if reply_ws is sess.ws else None
            await self._send_json(out_ws, {
                "type": "pong",
                **({"mobile_last_id": mobile.last_id} if mobile and mobile.ready else {}),
                "t": msg.get("t", 0),
                "server_fps": self.video.measured_fps,
                "encoder": self.video.active_encoder,
                "backend": self.video.active_backend,
                "dropped": sess.dropped_frames,
                "in_flight": max(0, sess.last_sent_seq - sess.last_acked_seq),
                "cur_mbps": self.video.config.bitrate_mbps,
                "runtime": self._viewer_status(),
            })
        elif mtype in ("mobile_retry", "mobile_cancel", "mobile_promote") and reply_ws is sess.ws:
            await self._mobile_retry(sess, msg)
        elif mtype in ("mobile_compare", "mobile_choose_wss", "mobile_keep_udp") and reply_ws is sess.ws:
            await self._mobile_compare(sess, msg)
        elif mtype == "mobile_nack":
            if (reply_ws is sess.ws and not self._stopping and self.clients.get(sess.ws) is sess
                    and sess.mobile is not None and sess.last_init is not None
                    and sess.last_init is self.video.init_info and not self._account_revoked(sess.grant)):
                sess.mobile.repair(msg.get("id"), msg.get("parts"), self.udp._stream_gen)
        elif mtype == "mobile_fallback" and reply_ws is sess.ws and sess.mobile is not None:
            await self._fallback_mobile(sess, sess.mobile)
        elif mtype == "key":
            code = str(msg.get("code", ""))
            down = bool(msg.get("down", False))
            self.input_ctrl.key_event(code, down)
        elif mtype == "combo":
            codes = [str(c) for c in (msg.get("codes") or []) if isinstance(c, str)]
            if codes:
                self.input_ctrl.key_combo(codes)
        elif mtype == "text":
            text = str(msg.get("text", ""))
            if text:
                self.input_ctrl.type_text(text)
        elif mtype == "mobile_disconnect" and reply_ws is sess.ws:
            return True
        elif mtype == "release_all":
            self.input_ctrl.release_all()
        elif mtype == "set_mode":
            sess.mode = "mse" if msg.get("mode") == "mse" else "webcodecs"
            sess.needs_keyframe = True
        elif mtype == "set_client_audio":
            sess.audio_enabled = bool(msg.get("enabled", True))
            if sess.audio_enabled:
                self._schedule_audio()
        elif mtype == "set_video":
            try:
                if msg.get("mobile_auto") is True:
                    await self.apply_video_settings(msg, persist=False, mobile_auto=sess)
                elif msg.get("mobile_preset") is True:
                    await self.apply_video_settings(msg, persist=False, mobile_preset=sess)
                else:
                    await self.apply_video_settings(msg, persist=msg.get("persist") is not False)
            except (TypeError, ValueError, OverflowError, OSError):
                log.exception("Unable to apply WebSocket video settings")
                await self._send_json(out_ws, {"type": "notice", "level": "warn", "message": "画质配置未能保存，请检查参数和文件权限"})
        elif mtype == "set_audio":
            try:
                await self.apply_audio_settings(msg)
            except (TypeError, ValueError, OverflowError, OSError):
                log.exception("Unable to apply WebSocket audio settings")
                await self._send_json(out_ws, {"type": "notice", "level": "warn", "message": "音频配置未能保存，请检查参数和文件权限"})
        elif mtype == "set_easytier":
            try:
                changed = await self._apply_easytier_settings(msg)
            except (TypeError, ValueError, OverflowError, OSError):
                log.exception("Unable to apply network settings")
                await self._send_json(out_ws, {"type": "notice", "level": "warn", "message": "组网设置未能保存，请检查参数和文件权限"})
                return
            await self._send_json(sess.ws, {"type": "state", **await self._get_state_payload()})
            message = "EasyTier 组网配置已更新" if changed else "EasyTier 组网配置未变化"
            await self._send_json(sess.ws, {"type": "notice", "level": "info", "message": message})
        elif mtype == "request_keyframe":
            sess.needs_keyframe = True
            if sess.mobile is not None or sess.mobile_annex_b:
                self._recover_mobile(sess, time.monotonic())
                return
            # Fast IDR restart if requested explicitly after decoder reset
            if msg.get("force_restart"):
                async with self._pipeline_lock:
                    await self.video.restart()
        elif mtype == "clipboard_set":
            text = str(msg.get("text", ""))
            ok = self.input_ctrl.set_clipboard_text(text)
            await self._send_json(sess.ws, {"type": "clipboard_ack", "ok": ok})
        elif mtype == "clipboard_get":
            text = self.input_ctrl.get_clipboard_text()
            await self._send_json(sess.ws, {"type": "clipboard", "text": text})
        elif mtype == "action":
            act = str(msg.get("action", ""))
            if act == "lock":
                self.input_ctrl.lock_workstation()
            elif act == "refresh_network":
                await self._send_json(sess.ws, {"type": "state", **await self._get_state_payload()})
            elif act == "pin_update":
                await self._send_json(out_ws, {
                    "type": "notice", "level": "warn", "message": "只能在被控电脑上修改授权码",
                })

    async def start(self) -> int:
        """Start EasyTier (if enabled) and the HTTPS/WSS server, returning the bound TCP port."""
        self._stopping = False
        if self.manage_easytier and self.config.easytier.enabled and self.config.easytier.auto_start:
            await self.easytier.start()

        et_status = await asyncio.to_thread(self.easytier.get_status)
        self.net_info = await asyncio.to_thread(
            get_network_info,
            easytier_ip=et_status.ipv4 or (self.config.easytier.target_ip if self.config.easytier.enabled else ""),
            easytier_running=et_status.running,
        )

        ssl_ctx = None
        if self.config.use_tls:
            san_ips = list(self.net_info.all_ips())
            for extra_ip in (self.config.easytier.ipv4, self.config.easytier.service_ip):
                if extra_ip and extra_ip not in san_ips:
                    san_ips.append(extra_ip)
            cert_path, _ = ensure_tls_cert(ips=san_ips, dns_names=self.net_info.all_dns_names())
            spki_pin = get_cert_spki_pin(cert_path)
            if spki_pin != self.config.cert_spki_pin:
                self.config.cert_spki_pin = spki_pin
                if self.config_path is not None:
                    self.config.save(self.config_path)
            ssl_ctx = create_ssl_context(
                ips=san_ips,
                dns_names=self.net_info.all_dns_names(),
            )

        self._ws_server = await serve(
            self._handle_ws,
            host=self.config.host,
            port=self.config.port,
            ssl=ssl_ctx,
            compression=None,               # Critical: never zlib-compress already encoded video/audio!
            process_request=self._process_request,
            max_size=8 * 1024 * 1024,
            write_limit=262_144,            # Tight 256KB write limit eliminates multi-second video queue bloat
            ping_interval=15,
            ping_timeout=15,
        )
        # Retrieve actual bound port (useful when port=0 in tests)
        bound_port = self.config.port
        for sock in self._ws_server.sockets:
            bound_port = sock.getsockname()[1]
            break
        self.config.port = bound_port
        self.udp.port = bound_port + 1 if self.udp.port != 0 else 0
        await self.udp.start()
        if self.config.device_id:
            self._lan_responder = LanDiscoveryResponder(self.config.device_id, bound_port, self.config.use_tls)
            self._lan_responder.start()
        return bound_port

    async def stop(self) -> None:
        self._stopping = True
        for decision in list(self._pending_approvals):
            decision.cancel()
        if self._lan_responder is not None:
            self._lan_responder.stop()
            self._lan_responder = None
        for sess in self.clients.values():
            self._close_mobile(sess)
        await self.udp.stop()
        for ws in list(self.clients.keys()):
            try:
                await ws.close(1001, "Server shutting down")
            except Exception:
                pass
        self.clients.clear()
        async with self._pipeline_lock:
            self._cancel_direct_timer()
            await self.video.stop()
            await self.audio.stop()
        await self.easytier.stop()
        if self._ws_server is not None:
            self._ws_server.close()
            await self._ws_server.wait_closed()
            self._ws_server = None
