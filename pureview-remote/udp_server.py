"""Zero-bloat native UDP media + control server running alongside HTTPS/WSS on UDP port (port+1)."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import logging
import os
import socket
import struct
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING

from cursor_win import WindowsCursorTracker
import session_path
from file_channel import disconnect_files
from mp4_parser import MediaSample, StreamInitInfo
from udp_proto import (
    C_AUTH,
    C_CHUNK_NACK,
    C_CTRL,
    C_DISCONNECT,
    C_HELLO,
    C_KEY_DOM,
    C_KEY_SCAN,
    C_MOUSE_ABS,
    C_MOUSE_BTN,
    C_MOUSE_REL,
    C_MOUSE_WHEEL,
    C_NACK,
    C_PING,
    CODEC_H264,
    CODEC_HEVC,
    MAGIC,
    S_AUTH_FAIL,
    S_AUTH_OK,
    S_AUTH_PENDING,
    S_AUDIO_PKT,
    S_CTRL_ACK,
    S_CTRL_JSON,
    S_CURSOR_SHAPE,
    S_HELLO_OK,
    S_PONG,
    S_VIDEO_CHUNK,
    S_VIDEO_CONFIG,
    REPAIR_WINDOW,
    avcc_to_annexb_headers,
    codec_name_to_id,
    disable_udp_connreset,
    hvcc_to_annexb_headers,
    mp4_sample_to_annexb,
    pack_video_chunks,
    unpack_chunk_nack,
)

if TYPE_CHECKING:
    from server import AuthChallenge, AuthGrant, PureViewServer

log = logging.getLogger("pureview.udp_server")
_MAX_CHALLENGES = 256
_MAX_PENDING = 32


@dataclass
class UdpClient:
    addr: tuple[str, int]
    client_name: str
    last_seen: float = field(default_factory=time.monotonic)
    audio_enabled: bool = True
    needs_keyframe: bool = True
    last_nack_time: float = 0.0
    seen_req_ids: set[int] = field(default_factory=set)
    grant: AuthGrant | None = field(default=None, repr=False)
    auth_retry_until: float = 0.0
    path: session_path.SessionPath | None = field(default=None, repr=False)
    last_rate_id: int = 0
    last_quality_id: int = 0
    last_video_id: int = 0
    monitor_count: int | None = None
    account_trust: bool = False
    files_nonce: str = field(default="", repr=False)
    files_version: int = 1
    files_ws: object | None = field(default=None, repr=False)


class _UdpPacer:
    """Pace UDP chunks without holding the GIL while waiting for their send deadlines."""

    @dataclass(slots=True)
    class _Frame:
        addrs: list[tuple[str, int]]
        chunks: list[bytes]
        key: bool
        fps: int
        expires: float

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: list[_UdpPacer._Frame] = []
        self._retx_queue: list[tuple[tuple[str, int], list[bytes]]] = []
        self._sock: socket.socket | None = None
        self._stop = False
        self._epoch = 0
        self._next_send = 0.0
        self._thread: threading.Thread | None = None

    def start(self, sock: socket.socket) -> None:
        self.stop()
        self._sock = sock
        self._next_send = 0.0
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="udp-pacer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._epoch += 1
            self._pending.clear()
            self._retx_queue.clear()
            self._cond.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._sock = None

    def clear_pending(self) -> None:
        with self._cond:
            # Also invalidate any frame or retransmission already dequeued.
            self._epoch += 1
            self._pending.clear()
            self._retx_queue.clear()

    def enqueue(self, addrs: list[tuple[str, int]], chunks: list[bytes], is_keyframe: bool, target_fps: int) -> None:
        with self._cond:
            # P-frames depend on their predecessors. Absorb a brief scheduling
            # stall or a large IDR without discarding its first three deltas.
            if is_keyframe:
                self._pending.clear()
                # on_video_frame discards the old GOP's repair cache here.
                # Its queued retransmits must not hold up the new reference.
                self._retx_queue.clear()
            elif self._pending and len(self._pending) >= 3 + int(self._pending[0].key):
                # Overload: preserve the front of the chain and replace its
                # tail with the latest frame. Never overwrite an unsent IDR.
                self._pending.pop()
            expires = time.perf_counter() + min(0.075, 3 / max(15, target_fps))
            self._pending.append(self._Frame(addrs, chunks, is_keyframe, target_fps, expires))
            self._cond.notify()

    def enqueue_retransmit(self, addr: tuple[str, int], chunks: list[bytes]) -> None:
        """High-priority selective NACK retransmission of missing chunks."""
        if not chunks:
            return
        with self._cond:
            if len(self._retx_queue) >= 4:
                self._retx_queue.pop(0)
            self._retx_queue.append((addr, chunks))
            self._cond.notify()

    def _pace_send(self, sock: socket.socket, addrs: list[tuple[str, int]], chunks: list[bytes],
                   gap: float, epoch: int, *, coalesce: bool = False) -> None:
        # Each chunk fans out to all viewers. Limit the number of datagrams per
        # wake, including parity and retransmits, even after a scheduler stall.
        if not addrs:
            return
        # Nondefault configurations can have more than four viewers. Spread
        # their sends across a chunk interval, preserving each viewer's rate.
        groups = [addrs[i:i + 4] for i in range(0, len(addrs), 4)]
        per_chunk = len(groups)
        limit = 4 // len(groups[0])
        gap /= per_chunk
        n = len(chunks) * per_chunk
        deadline = max(time.perf_counter(), self._next_send)
        i = 0
        while i < n:
            if self._stop or epoch != self._epoch:
                return
            # Send the first chunk immediately. Coalesce dense runs at the
            # last chunk's deadline. Never send the batch ahead of schedule.
            batch = min(3, limit, n - i) if coalesce and i and n > 8 else 1
            target = deadline + (batch - 1) * gap
            delay = target - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            now = time.perf_counter()
            # Small frames used to bypass pacing. Split them into bounded
            # bursts. Otherwise catch up only as far as the clock permits.
            due = limit if n <= 8 else batch + int(max(0, now - target) / gap)
            count = min(due, limit, n - i)
            deadline += count * gap
            if deadline <= now:
                deadline = now + gap  # Discard excess catch-up credit.
            for _ in range(count):
                chunk, group = divmod(i, per_chunk)
                for addr in groups[group]:
                    if self._stop or epoch != self._epoch:
                        return
                    try:
                        sock.sendto(chunks[chunk], addr)
                    except OSError:
                        pass
                i += 1
        self._next_send = deadline

    def _run(self) -> None:
        timer_raised = False
        if os.name == "nt":
            try:
                ctypes.windll.winmm.timeBeginPeriod(1)
                timer_raised = True
            except Exception:
                pass
        try:
            while True:
                retx_item = None
                frame_item = None
                with self._cond:
                    while not self._stop and not self._retx_queue and not self._pending:
                        self._cond.wait(timeout=0.5)
                    if self._stop:
                        return
                    epoch = self._epoch
                    if self._retx_queue:
                        retx_item = self._retx_queue.pop(0)
                    else:
                        # Bound queue age as well as depth. Keep an IDR even
                        # after a stall, and always leave the newest frame.
                        now = time.perf_counter()
                        while len(self._pending) > 1 and not self._pending[0].key and self._pending[0].expires < now:
                            self._pending.pop(0)
                        frame_item = self._pending.pop(0)

                sock = self._sock
                if sock is None:
                    continue

                if retx_item is not None:
                    addr, rchunks = retx_item
                    self._pace_send(sock, [addr], rchunks, 0.00018, epoch)
                    continue

                if frame_item is None:
                    continue
                n = max(1, len(frame_item.chunks))
                period = 1 / max(15, frame_item.fps)
                if frame_item.key:
                    # At 60 fps a 300 kB IDR at a fixed 190 µs would occupy
                    # over three frame periods. Allow 1.25 periods where possible.
                    gap = max(0.00007, min(0.00019, 1.25 * period / n))
                else:
                    # Retain normal pacing. The old 110 µs floor saturated
                    # near 76 Mbps of video once FEC packets were included.
                    ideal = 0.45 / max(30, frame_item.fps) / n
                    normal = max(0.00011, min(0.00022, ideal))
                    gap = max(0.000055, min(normal, 0.85 * period / n))
                self._pace_send(sock, frame_item.addrs, frame_item.chunks, gap, epoch,
                                coalesce=not frame_item.key or gap < 0.00019)
        finally:
            if timer_raised:
                try:
                    ctypes.windll.winmm.timeEndPeriod(1)
                except Exception:
                    pass


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, owner: "PureViewUdpServer") -> None:
        self.owner = owner

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.owner._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.owner.on_datagram(data, addr)


class PureViewUdpServer:
    """Serves 40+ Mbps zero-bloat native UDP video/audio/input for the non-browser desktop viewer."""

    def __init__(self, parent: "PureViewServer", port: int = 8444) -> None:
        self.parent = parent
        self.port = port
        self._transport: asyncio.DatagramTransport | None = None
        self._raw_sock: socket.socket | None = None
        self._pacer = _UdpPacer()
        self._gc_task: asyncio.Task | None = None
        self._cursor_task: asyncio.Task | None = None
        self._cursor_tracker = WindowsCursorTracker()
        self.clients: dict[tuple[str, int], UdpClient] = {}
        self._challenges: dict[tuple[str, int], AuthChallenge] = {}
        self._pending_auth: dict[tuple[str, int], AuthGrant] = {}
        self._denied_until: dict[tuple[str, int], float] = {}

        self._stream_gen: int = 0
        self._video_revision = 0
        self._frame_id: int = 0
        self._codec_id: int = CODEC_H264
        self._nal_len_size: int = 4
        self._annexb_headers: bytes = b""
        # Retain packet references only for the latest key and a short tail of
        # dependent frames. A new connection cannot replay another's frames.
        self._repair_cache: dict[int, tuple[float, list[UdpClient], list[bytes]]] = {}

    @property
    def client_count(self) -> int:
        return len(self.clients)

    def _drop_client(self, addr: tuple[str, int]) -> UdpClient | None:
        client = self.clients.pop(addr, None)
        if client and client.grant:
            disconnect_files(client)
            self.parent._release_account(client.grant)
        return client

    async def start(self) -> int:
        loop = asyncio.get_running_loop()
        raw_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        disable_udp_connreset(raw_sock)
        try:
            raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
            raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2 * 1024 * 1024)
        except Exception:
            pass
        raw_sock.bind((self.parent.config.host, self.port))
        raw_sock.setblocking(False)
        self._raw_sock = raw_sock
        self.port = raw_sock.getsockname()[1]

        transport, _ = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self),
            sock=raw_sock,
        )
        self._transport = transport
        self._pacer.start(raw_sock)
        self._gc_task = asyncio.create_task(self._cleanup_stale_clients(), name="udp-gc")
        self._cursor_task = asyncio.create_task(self._cursor_poll_loop(), name="udp-cursor")
        log.info("Native UDP low-latency server listening on UDP :%d", self.port)
        return self.port

    async def stop(self) -> None:
        for t in (self._gc_task, self._cursor_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._gc_task = None
        self._cursor_task = None
        self._pacer.stop()
        self._repair_cache.clear()
        for addr in list(self.clients):
            self._drop_client(addr)
        self._challenges.clear()
        self._pending_auth.clear()
        self._denied_until.clear()
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        self._raw_sock = None

    def _send(self, addr: tuple[str, int], payload: bytes) -> None:
        if self._transport is not None and not self._transport.is_closing():
            try:
                self._transport.sendto(payload, addr)
            except Exception:
                pass

    def _send_json(self, addr: tuple[str, int], ptype: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(addr, MAGIC + bytes([ptype]) + body)

    def _broadcast_json(self, ptype: int, obj: dict) -> None:
        if not self.clients:
            return
        pkt = MAGIC + bytes([ptype]) + json.dumps(obj, ensure_ascii=False).encode("utf-8")
        for addr in list(self.clients.keys()):
            self._send(addr, pkt)

    async def _cursor_poll_loop(self) -> None:
        """Broadcast compact hardware cursor shape changes (~30Hz poll, 0 bytes when unchanged)."""
        try:
            while True:
                await asyncio.sleep(0.033)
                if not self.clients or self.parent.video.config.draw_mouse:
                    continue
                cur = self._cursor_tracker.poll(force=False)
                if cur is not None:
                    pkt = MAGIC + bytes([S_CURSOR_SHAPE]) + cur.body
                    for addr in list(self.clients.keys()):
                        self._send(addr, pkt)
        except asyncio.CancelledError:
            pass

    async def _cleanup_stale_clients(self) -> None:
        try:
            while True:
                await asyncio.sleep(3.0)
                now = time.monotonic()
                self._challenges = {addr: c for addr, c in self._challenges.items() if now < c.expires}
                self._denied_until = {addr: until for addr, until in self._denied_until.items() if now < until}
                stale = [addr for addr, c in self.clients.items() if (now - c.last_seen) > 12.0]
                for addr in stale:
                    c = self._drop_client(addr)
                    if c:
                        log.info("Native UDP client timed out: %s (%s)", c.client_name, addr)
                        self.parent.input_ctrl.release_all()
                        if self.parent.on_event:
                            self.parent.on_event(f"原生远控窗口已断开：{c.client_name}")
                if stale:
                    await self.parent._maybe_stop_pipelines_if_idle()
        except asyncio.CancelledError:
            pass

    def clear_video_queue(self) -> None:
        self._pacer.clear_pending()
        self._repair_cache.clear()

    def notify_video_settings(self, update: dict) -> None:
        # A hot bitrate edit does not start a new stream. Order these
        # notifications against metadata replies as well as one another.
        self._video_revision += 1
        self._broadcast_json(S_CTRL_JSON, dict(update, stream_gen=self._stream_gen,
                                               video_revision=self._video_revision))

    def on_video_init(self, info: StreamInitInfo, runtime_meta: dict) -> None:
        self.clear_video_queue()
        self._stream_gen = (self._stream_gen + 1) & 0xFF
        self._video_revision += 1
        self._codec_id = codec_name_to_id(info.codec)
        if self._codec_id == CODEC_H264:
            self._annexb_headers, self._nal_len_size = avcc_to_annexb_headers(info.description)
        elif self._codec_id == CODEC_HEVC:
            self._annexb_headers, self._nal_len_size = hvcc_to_annexb_headers(info.description)
        else:
            self._annexb_headers, self._nal_len_size = b"", 4

        for c in self.clients.values():
            c.needs_keyframe = True
        self._broadcast_json(S_VIDEO_CONFIG, self._stream_metadata(info, runtime_meta))

    def _stream_metadata(self, info: StreamInitInfo, runtime_meta: dict) -> dict:
        return {
            "codec": info.codec,
            "codec_id": self._codec_id,
            "stream_gen": self._stream_gen,
            "video_revision": self._video_revision,
            "direct_quality": True,
            "quality_restore": True,
            "hdr_restore": True,
            "width": info.width,
            "height": info.height,
            "extradata_b64": base64.b64encode(info.description).decode("ascii") if info.description else "",
            "video_config": asdict(self.parent.video.config),
            "runtime": runtime_meta,
        }

    def _send_auth_state(self, addr: tuple[str, int]) -> None:
        state = self.parent._build_viewer_state()
        client = self.clients.get(addr)
        if client:
            # Restore can select only an output offered to this viewer.
            # Do not enumerate displays again on the input/event loop.
            client.monitor_count = len(state.get("monitors", ()))
        if client and client.path and addr[0] == "127.0.0.1":
            state = dict(state, path_key=client.path.key.hex())
        if client and client.files_nonce:
            state = dict(state, files_v=client.files_version)
        if client and client.account_trust:
            state = dict(state, account_trust=True)
        self._send_json(addr, S_AUTH_OK, state)
        self._send_video_config(addr)

    def _send_video_config(self, addr: tuple[str, int]) -> None:
        # Never replay the previous session's codec headers after a restart.
        video = self.parent.video
        if video.is_running and video.init_info is not None:
            meta = self._stream_metadata(video.init_info, self.parent._last_runtime_meta)
            self._send_json(addr, S_VIDEO_CONFIG, meta)

    def video_payload(self, sample: MediaSample) -> bytes:
        """Use the same in-band parameter sets for desktop and mobile decoders."""
        if not sample.annex_b and self._codec_id in (CODEC_H264, CODEC_HEVC):
            prefix = self._annexb_headers if sample.is_keyframe else b""
            return mp4_sample_to_annexb(sample.sample_data, self._nal_len_size, header_prefix=prefix)
        return sample.sample_data

    async def on_video_frame(self, sample: MediaSample, capture_ts_ms: int) -> bytes | None:
        """Return the elementary stream, if converted, for use by mobile viewers."""
        if not self.clients or self._transport is None:
            return None

        targets = [c for c in self.clients.values() if sample.is_keyframe or not c.needs_keyframe]
        if not targets:
            return None

        elem = self.video_payload(sample)

        fid = (self._frame_id + 1) & 0xFFFFFFFF
        chunks = pack_video_chunks(
            elem,
            frame_id=fid,
            is_keyframe=sample.is_keyframe,
            codec_id=self._codec_id,
            stream_gen=self._stream_gen,
            capture_ts_ms=capture_ts_ms,
        )
        if not chunks:
            return elem
        self._frame_id = fid

        # Data chunks are packed in index order with parity interleaved. Keep
        # the first (keyframe) entry until the next key replaces this GOP.
        if sample.is_keyframe:
            self._repair_cache.clear()
            for c in targets:
                c.needs_keyframe = False
        elif len(self._repair_cache) >= REPAIR_WINDOW + 1:
            del self._repair_cache[list(self._repair_cache)[1]]
        expires = time.monotonic() + (2.5 if sample.is_keyframe else 0.150)
        self._repair_cache[fid] = (expires, targets, [p for p in chunks if p[2] == S_VIDEO_CHUNK])

        # Pacing runs outside the event loop that handles input and PING.
        addrs = [c.addr for c in targets]
        self._pacer.enqueue(addrs, chunks, sample.is_keyframe, self.parent.video.config.fps)
        return elem

    def on_audio_packet(self, payload: bytes, ts_ms: int, is_opus: bool) -> None:
        if not self.clients or not payload or len(payload) > 1350:
            return
        flag = 1 if is_opus else 0
        pkt = MAGIC + bytes([S_AUDIO_PKT]) + struct.pack(">BI", flag, ts_ms & 0xFFFFFFFF) + payload
        for c in list(self.clients.values()):
            if c.audio_enabled:
                self._send(c.addr, pkt)

    def _access_state(self):
        cfg = self.parent.config
        return self.parent._auth_hash(dict(device=cfg.device_id, pin=cfg.pin, token=cfg.token_secret,
                                           password=cfg.password_public_key, unattended=cfg.unattended_active,
                                           approval=cfg.require_approval))

    def _handle_path(self, data, addr):
        # EasyTier no-TUN delivers locally. Never enable migration on a raw
        # LAN / Internet socket, for an unapproved client, or over another login.
        if (addr[0] != "127.0.0.1" or self.parent._stopping or addr in self._pending_auth
                or addr in self._challenges):
            return
        now = time.monotonic()
        for client in self.clients.values():
            path, grant = client.path, client.grant
            if (not path or not grant or now - client.last_seen > 12
                    or client.addr[0] != "127.0.0.1"
                    or self.clients.get(addr, client) is not client):
                continue
            if (path.access_state != self._access_state() or self.parent._account_revoked(grant) or
                    (grant.policy == "trusted" and not self.parent.config.is_trusted(grant.public_key))):
                client.path = None
                continue
            reply = path.handle(data, addr, now)
            if not reply:
                continue
            packet, move = reply
            if move:
                # No await: input, video, and control ACKs transfer together.
                del self.clients[client.addr]
                client.addr = addr
                client.last_seen = now
                client.auth_retry_until = 0
                self.clients[addr] = client
            self._send(addr, packet)
            return

    def on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < 3 or data[:2] != MAGIC:
            return
        ptype = data[2]
        if ptype in (0x30, 0x31):
            # This exchange proves a video return path only. Never add it to
            # the desktop client table, which is also allowed to send input.
            if len(data) in (59, 75):
                self.parent._mobile_datagram(data, addr)
            return
        body = data[3:]

        if ptype in (session_path.PROBE, session_path.COMMIT):
            self._handle_path(data, addr)
            return
        if ptype == C_HELLO:
            self._send(addr, MAGIC + bytes([S_HELLO_OK]))
            return

        if ptype == C_AUTH:
            asyncio.create_task(self._handle_auth(addr, body))
            return

        if ptype == C_DISCONNECT:
            self._challenges.pop(addr, None)
            self._pending_auth.pop(addr, None)
        client = self.clients.get(addr)
        if client is None:
            return
        if client.grant and self.parent._account_revoked(client.grant):
            self._revoke_account(client)
            return
        client.last_seen = time.monotonic()

        if ptype == C_PING and len(body) >= 8:
            client_ts_us = struct.unpack_from(">Q", body, 0)[0]
            fps_x10 = int(round(self.parent.video.measured_fps * 10))
            mbps = self.parent.video.live_bitrate
            self._send(addr, MAGIC + bytes([S_PONG]) + struct.pack(">QHH", client_ts_us, fps_x10 & 0xFFFF, mbps & 0xFFFF))
        elif ptype == C_MOUSE_ABS and len(body) >= 4:
            x_u16, y_u16 = struct.unpack_from(">HH", body, 0)
            self.parent.input_ctrl.move_abs(x_u16 / 65535.0, y_u16 / 65535.0, self.parent.video.active_monitor)
        elif ptype == C_MOUSE_REL and len(body) >= 4:
            dx, dy = struct.unpack_from(">hh", body, 0)
            self.parent.input_ctrl.move_rel(dx, dy)
        elif ptype == C_MOUSE_BTN and len(body) >= 2:
            self.parent.input_ctrl.mouse_button(int(body[0]), bool(body[1]))
        elif ptype == C_MOUSE_WHEEL and len(body) >= 4:
            dx, dy = struct.unpack_from(">hh", body, 0)
            self.parent.input_ctrl.mouse_wheel(dx, dy)
        elif ptype == C_KEY_SCAN and len(body) >= 4:
            scan, is_ext, down = struct.unpack_from(">HBB", body, 0)
            self.parent.input_ctrl.key_scancode(scan, bool(is_ext), bool(down))
        elif ptype == C_KEY_DOM and len(body) >= 2:
            down = bool(body[0])
            code = body[1:].decode("ascii", errors="ignore")
            self.parent.input_ctrl.key_event(code, down)
        elif ptype == C_NACK:
            # Legacy viewers may send this *after* recovering a new keyframe.
            # It has no way to force an IDR and would mute the entire next GOP.
            return
        elif ptype == C_CHUNK_NACK:
            parsed = unpack_chunk_nack(body)
            if parsed is None or client.last_seen - client.last_nack_time < 0.010:
                return
            req_fid, indices = parsed
            cached = self._repair_cache.get(req_fid)
            if cached is None:
                return
            expires, targets, packets = cached
            if client.last_seen >= expires or not any(c is client for c in targets):
                return
            retx = [packets[i] for i in indices if i < len(packets)]
            if retx:
                client.last_nack_time = client.last_seen
                self._pacer.enqueue_retransmit(addr, retx)
        elif ptype == C_DISCONNECT:
            self._drop_client(addr)
            self.parent.input_ctrl.release_all()
            if self.parent.on_event:
                self.parent.on_event(f"原生远控窗口已退出：{client.client_name}")
            asyncio.create_task(self.parent._maybe_stop_pipelines_if_idle())
        elif ptype == C_CTRL and len(body) >= 5:
            req_id = struct.unpack_from(">I", body, 0)[0]
            # Always ACK reliable control messages immediately
            self._send(addr, MAGIC + bytes([S_CTRL_ACK]) + struct.pack(">I", req_id))
            if req_id in client.seen_req_ids:
                return
            client.seen_req_ids.add(req_id)
            if len(client.seen_req_ids) > 128:
                client.seen_req_ids = set(list(client.seen_req_ids)[-64:])
            asyncio.create_task(self._handle_ctrl_json(client, body[4:], req_id))

    def _revoke_account(self, client: UdpClient) -> None:
        self._drop_client(client.addr)
        self.clear_video_queue()
        self.parent.input_ctrl.release_all()
        self._send_json(client.addr, S_AUTH_FAIL, {"reason": "被控端已关闭本次账号授权"})
        if self.parent.on_event:
            self.parent.on_event("已断开同账号远控连接")
        asyncio.create_task(self.parent._maybe_stop_pipelines_if_idle())

    def _reject_auth(self, addr: tuple[str, int], msg: dict | None = None) -> None:
        self.parent._record_auth_fail(addr[0])
        self._send_json(addr, S_AUTH_FAIL, self.parent._auth_failure(msg))

    def _retry_auth(self, addr: tuple[str, int], msg: dict) -> bool:
        pending = self._pending_auth.get(addr)
        client = self.clients.get(addr)
        grant = pending or (client.grant if client else None)
        if not grant:
            return False
        digest = self.parent._auth_hash(msg)
        if digest != grant.response_hash:
            # Ignore a delayed initial request. It must never receive AUTH_OK.
            if digest != grant.request_hash:
                self._reject_auth(addr)
        elif not self.parent._auth_still_valid(msg, grant):
            self._reject_auth(addr)
        elif pending:
            status = "正在启动远程画面" if grant.policy == "account" else "正在等待被控电脑确认连接"
            self._send_json(addr, S_AUTH_PENDING, {"message": status})
        elif client and time.monotonic() < client.auth_retry_until:
            # The original AUTH_OK may have been lost. Re-send it only to the
            # existing endpoint; an AUTH replay cannot keep a session alive.
            self._send_auth_state(addr)
        else:
            self._reject_auth(addr)
        return True

    async def _handle_auth(self, addr: tuple[str, int], body: bytes) -> None:
        if self.parent._stopping:
            return
        ip = addr[0]
        if not self.parent._check_rate_limit(ip):
            self._send_json(addr, S_AUTH_FAIL, {"reason": "尝试次数过多，请 1 分钟后再试"})
            return

        msg = self.parent._parse_auth(body)
        if not msg:
            self._reject_auth(addr)
            return
        if self._retry_auth(addr, msg):
            return
        if self._denied_until.get(addr, 0) > time.monotonic():
            self._send_json(addr, S_AUTH_FAIL, {"reason": "远端电脑拒绝了本次控制请求"})
            return

        # The challenge is keyed by both IP and port. Initial AUTH retries
        # return the same nonce without extending its lifetime.
        challenge = self._challenges.get(addr)
        if "proof_mode" in msg and "nonce" not in msg and "signature" not in msg:
            if (challenge is None or time.monotonic() >= challenge.expires
                    or self.parent._auth_hash(msg) != challenge.request_hash):
                challenge = self.parent._issue_challenge(ip, msg)
                if challenge is None:
                    self._reject_auth(addr, msg)
                    return
                if len(self._challenges) >= _MAX_CHALLENGES and addr not in self._challenges:
                    self._challenges.pop(next(iter(self._challenges)))
                self._challenges[addr] = challenge
            payload = challenge.payload()
            cfg = self.parent.config
            if (msg.get("files_v") == 1 and cfg.use_tls and cfg.cert_spki_pin and cfg.file_transfer_enabled):
                payload = dict(payload, files_pin=cfg.cert_spki_pin)
            self._send_json(addr, S_AUTH_PENDING, payload)
            return

        # Consume before verification, including on signature failure. There
        # is no await between consumption and reserving a pending approval.
        self._challenges.pop(addr, None)
        grant = self.parent._verify_auth(msg, challenge)
        if grant is None:
            self._reject_auth(addr, msg)
            return
        if len(self._pending_auth) >= _MAX_PENDING:
            self.parent._release_account(grant)
            self._send_json(addr, S_AUTH_FAIL, {"reason": "等待确认的连接过多，请稍后重试"})
            return

        client_name = "".join(c for c in str(msg.get("client_name") or "")[:48] if c.isprintable()).strip() or ip
        # Once registered, client_count guards the session until disconnect.
        if not self.parent.update_gate.enter():
            self.parent._release_account(grant)
            self._send_json(addr, S_AUTH_FAIL, {"reason": "被控端正在更新，请稍后重试"})
            return
        self._pending_auth[addr] = grant
        client = None
        try:
            if grant.policy == "approval":
                self._send_json(addr, S_AUTH_PENDING, {"message": "授权码已通过，正在等待被控电脑确认"})
                approved = await self.parent._request_approval(client_name, ip, public_key=grant.public_key)
                if self._pending_auth.get(addr) is not grant:
                    return
                if not approved:
                    if not self.parent._stopping:
                        self._denied_until[addr] = time.monotonic() + 2.0
                        self._send_json(addr, S_AUTH_FAIL, {"reason": "远端电脑拒绝了本次控制请求（或确认超时）"})
                    return
            if grant.resume:
                if not await self.parent._confirm_account(grant, msg, client_name):
                    self._reject_auth(addr, msg)
                    return
                if self._pending_auth.get(addr) is not grant:
                    return
            if not self.parent._auth_still_valid(msg, grant):
                self._send_json(addr, S_AUTH_FAIL, {"reason": "授权已失效，请重新连接"})
                return

            client = UdpClient(addr, client_name, audio_enabled=bool(msg.get("audio", True)), grant=grant)
            self.clients[addr] = client
            try:
                await self.parent._ensure_pipelines_started(single_cursor=bool(msg.get("single_cursor")))
            except Exception:
                log.exception("Unable to start native stream")
                self._send_json(addr, S_AUTH_FAIL, {"reason": "远端电脑无法启动画面传输"})
                return
            if self.clients.get(addr) is not client:
                return
            client.account_trust = grant.resume
            if grant.policy == "account" and not grant.resume and "trust_key" in msg:
                client.account_trust = await self.parent._confirm_account(grant, msg, client_name)
                if self.clients.get(addr) is not client:
                    return
            if not self.parent._auth_still_valid(msg, grant):
                self._send_json(addr, S_AUTH_FAIL, {"reason": "授权已失效，请重新连接"})
                return
            client.auth_retry_until = time.monotonic() + 12.0
            if (grant.public_key and challenge and msg.get("files_v") == 1
                    and self.parent.config.use_tls and self.parent.config.file_transfer_enabled):
                client.files_nonce = challenge.nonce
                client.files_version = 2 if msg.get("files_resume") is True else 1
            if addr[0] == "127.0.0.1" and msg.get("path_v") == 1 and grant.public_key:
                client.path = session_path.SessionPath(self._access_state())
        finally:
            self.parent.update_gate.leave()
            if self._pending_auth.get(addr) is grant:
                self._pending_auth.pop(addr)
            if not client:
                self.parent._release_account(grant)
            # Pipeline startup needs a registered client. Undo that reservation
            # on revocation, cancellation or failure without dropping a reconnect.
            if client and not client.auth_retry_until and self.clients.get(addr) is client:
                self._drop_client(addr)
                self.parent.input_ctrl.release_all()
                await self.parent._maybe_stop_pipelines_if_idle()

        if grant.policy == "account":
            self.parent._watch_account(grant, lambda: self.clients.get(client.addr) is client,
                                       lambda: self._revoke_account(client))
            if self.clients.get(addr) is not client:
                return
        log.info("Native UDP client authenticated: %s (%s)", client_name, addr)
        if self.parent.on_event:
            source = "同账号设备" if grant.policy == "account" else "原生远控窗口"
            self.parent.on_event(f"{source}已接入：{client_name}")

        self._send_auth_state(addr)
        if not self.parent.video.config.draw_mouse:
            cur = self._cursor_tracker.poll(force=True)
            if cur is not None:
                self._send(addr, MAGIC + bytes([S_CURSOR_SHAPE]) + cur.body)

    async def _handle_ctrl_json(self, client: UdpClient, raw: bytes, req_id: int | None = None) -> None:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        if (not isinstance(msg, dict) or self.clients.get(client.addr) is not client
                or client.grant and self.parent._account_revoked(client.grant)):
            return
        mtype = msg.get("type")
        if mtype == "get_video_config":
            self._send_video_config(client.addr)
        elif mtype == "request_keyframe":
            # Only the live session can request a new IDR. Rate-limited across
            # all viewers. Never pause the stream or restart FFmpeg for this.
            self.parent.video.request_idr()
        elif mtype == "direct_quality":
            # Only fresh samples may extend a temporary rate. Manual edits
            # supersede feedback, never the reverse, even with UDP reordering.
            if req_id is None or req_id <= client.last_quality_id:
                return
            client.last_quality_id = req_id
            if all(type(msg.get(k)) is int for k in ("stream_gen", "base", "mbps")):
                await self.parent.direct_quality(client, req_id, msg["stream_gen"], msg["base"], msg["mbps"])
        elif mtype == "set_video":
            # A delayed automatic profile must never undo a subsequent F8
            # edit, including an edit that changed no bitrate field.
            restore = "restore_gen" in msg
            if restore and (req_id is None or req_id <= client.last_video_id):
                return
            if req_id is not None:
                client.last_video_id = max(client.last_video_id, req_id)
                client.last_quality_id = max(client.last_quality_id, req_id)
            # Reliable controls are numbered in send order, but a retry may
            # arrive after the user has already selected another rate.
            if not restore and req_id is not None and type(msg.get("bitrate_mbps")) is int:
                if req_id < client.last_rate_id:
                    msg.pop("bitrate_mbps")
                    if msg.keys() <= {"type", "persist"}:
                        return
                else:
                    client.last_rate_id = req_id
            try:
                if restore:
                    await self.parent.apply_video_settings(msg, persist=False, udp_client=client, restore_id=req_id)
                else:
                    await self.parent.apply_video_settings(
                        msg, persist=bool(msg.get("persist", True)), udp_client=client)
            except (TypeError, ValueError, OverflowError, OSError):
                log.exception("Unable to apply native video settings")
                self._send_json(client.addr, S_CTRL_JSON, {
                    "type": "notice", "level": "warn", "message": "画质配置未能保存，请检查参数和文件权限",
                })
        elif mtype == "set_audio":
            msg["codec"] = "opus"
            try:
                ac = await self.parent.apply_audio_settings(msg)
                client.audio_enabled = ac.enabled
            except (TypeError, ValueError, OverflowError, OSError):
                log.exception("Unable to apply native audio settings")
                self._send_json(client.addr, S_CTRL_JSON, {
                    "type": "notice", "level": "warn", "message": "音频配置未能保存，请检查参数和文件权限",
                })
        elif mtype == "set_client_audio":
            client.audio_enabled = bool(msg.get("enabled", True))
            if client.audio_enabled:
                self.parent._schedule_audio()
        elif mtype == "combo":
            codes = [str(c) for c in (msg.get("codes") or []) if isinstance(c, str)]
            if codes:
                self.parent.input_ctrl.key_combo(codes)
        elif mtype == "text":
            txt = str(msg.get("text", ""))
            if txt:
                self.parent.input_ctrl.type_text(txt)
        elif mtype == "release_all":
            self.parent.input_ctrl.release_all()
        elif mtype == "clipboard_set":
            ok = self.parent.input_ctrl.set_clipboard_text(str(msg.get("text", "")))
            self._send_json(client.addr, S_CTRL_JSON, {"type": "clipboard_ack", "ok": ok})
        elif mtype == "clipboard_get":
            txt = self.parent.input_ctrl.get_clipboard_text()
            self._send_json(client.addr, S_CTRL_JSON, {"type": "clipboard", "text": txt})
        elif mtype == "action":
            if msg.get("action") == "lock":
                self.parent.input_ctrl.lock_workstation()
