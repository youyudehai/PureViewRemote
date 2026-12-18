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
    CODEC_AV1,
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
    VIDEO_CHUNK_HDR,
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


class _UdpPacer:
    """Pace UDP chunks without holding the GIL while waiting for their send deadlines."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._pending: tuple[list[tuple[str, int]], list[bytes], bool, int] | None = None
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
            self._pending = None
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
            self._pending = None
            self._retx_queue.clear()

    def enqueue(self, addrs: list[tuple[str, int]], chunks: list[bytes], is_keyframe: bool, target_fps: int) -> None:
        with self._cond:
            # Always keep at most 1 waiting frame; never let a delta frame overwrite an unsent keyframe
            if self._pending is not None and self._pending[2] and not is_keyframe:
                return
            self._pending = (addrs, chunks, is_keyframe, target_fps)
            self._cond.notify()

    def enqueue_retransmit(self, addr: tuple[str, int], chunks: list[bytes]) -> None:
        """High-priority selective NACK retransmission of missing keyframe chunks."""
        if not chunks:
            return
        with self._cond:
            if len(self._retx_queue) >= 4:
                self._retx_queue.pop(0)
            self._retx_queue.append((addr, chunks))
            self._cond.notify()

    def _pace_send(self, sock: socket.socket, addrs: list[tuple[str, int]], chunks: list[bytes],
                   gap: float, epoch: int, *, delta: bool = False) -> None:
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
            # Send the first chunk immediately. Coalesce deltas at the *last*
            # chunk's deadline. Keyframes and NACKs retain per-chunk timing.
            batch = min(3, limit, n - i) if delta and i and n > 8 else 1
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
                    while not self._stop and not self._retx_queue and self._pending is None:
                        self._cond.wait(timeout=0.5)
                    if self._stop:
                        return
                    epoch = self._epoch
                    if self._retx_queue:
                        retx_item = self._retx_queue.pop(0)
                    else:
                        frame_item = self._pending
                        self._pending = None

                sock = self._sock
                if sock is None:
                    continue

                if retx_item is not None:
                    addr, rchunks = retx_item
                    self._pace_send(sock, [addr], rchunks, 0.00018, epoch)
                    continue

                if frame_item is None:
                    continue
                addrs, chunks, is_key, target_fps = frame_item
                n = len(chunks)
                if is_key:
                    gap = 0.00019
                else:
                    # Preserve the original 45% frame budget and 110–220 µs limits.
                    ideal = (0.45 / max(30, target_fps)) / max(1, n)
                    gap = max(0.00011, min(0.00022, ideal))
                self._pace_send(sock, addrs, chunks, gap, epoch, delta=not is_key)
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
        self._frame_id: int = 0
        self._codec_id: int = CODEC_H264
        self._nal_len_size: int = 4
        self._annexb_headers: bytes = b""
        self._last_nack_restart: float = 0.0
        # Selective 1-RTT Keyframe Chunk NACK cache (latest keyframe only)
        self._kf_cache_fid: int = 0
        self._kf_cache_chunks: dict[int, bytes] = {}

    @property
    def client_count(self) -> int:
        return len(self.clients)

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
        self.clients.clear()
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
                    c = self.clients.pop(addr, None)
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
        self._kf_cache_chunks.clear()
        self._kf_cache_fid = 0

    def notify_video_settings(self, update: dict) -> None:
        self._broadcast_json(S_CTRL_JSON, update)

    def on_video_init(self, info: StreamInitInfo, runtime_meta: dict) -> None:
        self.clear_video_queue()
        self._stream_gen = (self._stream_gen + 1) & 0xFF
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
            "width": info.width,
            "height": info.height,
            "extradata_b64": base64.b64encode(info.description).decode("ascii") if info.description else "",
            "video_config": asdict(self.parent.video.config),
            "runtime": runtime_meta,
        }

    def _send_auth_state(self, addr: tuple[str, int]) -> None:
        self._send_json(addr, S_AUTH_OK, self.parent._build_viewer_state())
        # Never replay the previous session's codec headers after a restart.
        video = self.parent.video
        if video.is_running and video.init_info is not None:
            meta = self._stream_metadata(video.init_info, self.parent._last_runtime_meta)
            self._send_json(addr, S_VIDEO_CONFIG, meta)

    async def on_video_frame(self, sample: MediaSample, capture_ts_ms: int) -> None:
        if not self.clients or self._transport is None:
            return

        targets = [c for c in list(self.clients.values()) if (not c.needs_keyframe) or sample.is_keyframe]
        if not targets:
            return

        if sample.is_keyframe:
            for c in targets:
                c.needs_keyframe = False

        # Convert length-prefixed AVC/HEVC from either muxer to Annex-B. AV1 uses raw OBU.
        if self._codec_id in (CODEC_H264, CODEC_HEVC):
            prefix = self._annexb_headers if sample.is_keyframe else b""
            elem = mp4_sample_to_annexb(sample.sample_data, self._nal_len_size, header_prefix=prefix)
        else:
            elem = sample.sample_data

        self._frame_id = (self._frame_id + 1) & 0xFFFFFFFF
        chunks = pack_video_chunks(
            elem,
            frame_id=self._frame_id,
            is_keyframe=sample.is_keyframe,
            codec_id=self._codec_id,
            stream_gen=self._stream_gen,
            capture_ts_ms=capture_ts_ms,
        )
        if not chunks:
            return

        # Cache latest keyframe's data chunks so C_CHUNK_NACK can retransmit lost chunks in 1 RTT!
        if sample.is_keyframe:
            kmap: dict[int, bytes] = {}
            for pkt in chunks:
                if len(pkt) >= VIDEO_CHUNK_HDR.size and pkt[2] == S_VIDEO_CHUNK:
                    idx = struct.unpack_from(">H", pkt, 9)[0]
                    kmap[idx] = pkt
            self._kf_cache_fid = self._frame_id
            self._kf_cache_chunks = kmap

        # Pacing runs outside the event loop that handles input and PING.
        addrs = [c.addr for c in targets]
        self._pacer.enqueue(addrs, chunks, sample.is_keyframe, self.parent.video.config.fps)

    def on_audio_packet(self, payload: bytes, ts_ms: int, is_opus: bool) -> None:
        if not self.clients or not payload or len(payload) > 1350:
            return
        flag = 1 if is_opus else 0
        pkt = MAGIC + bytes([S_AUDIO_PKT]) + struct.pack(">BI", flag, ts_ms & 0xFFFFFFFF) + payload
        for c in list(self.clients.values()):
            if c.audio_enabled:
                self._send(c.addr, pkt)

    def on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < 3 or data[:2] != MAGIC:
            return
        ptype = data[2]
        body = data[3:]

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
        client.last_seen = time.monotonic()

        if ptype == C_PING and len(body) >= 8:
            client_ts_us = struct.unpack_from(">Q", body, 0)[0]
            fps_x10 = int(round(self.parent.video.measured_fps * 10))
            mbps = int(self.parent.video.config.bitrate_mbps)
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
            client.needs_keyframe = True
        elif ptype == C_CHUNK_NACK:
            parsed = unpack_chunk_nack(body)
            if parsed is not None:
                req_fid, indices = parsed
                if req_fid == self._kf_cache_fid and self._kf_cache_chunks:
                    retx = [self._kf_cache_chunks[i] for i in indices if i in self._kf_cache_chunks]
                    if retx:
                        self._pacer.enqueue_retransmit(addr, retx)
        elif ptype == C_DISCONNECT:
            self.clients.pop(addr, None)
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
            asyncio.create_task(self._handle_ctrl_json(client, body[4:]))

    def _reject_auth(self, addr: tuple[str, int]) -> None:
        self.parent._record_auth_fail(addr[0])
        self._send_json(addr, S_AUTH_FAIL, {"reason": "连接凭据无效或已过期"})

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
            self._send_json(addr, S_AUTH_PENDING, {"message": "正在等待被控电脑确认连接"})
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
                    self._reject_auth(addr)
                    return
                if len(self._challenges) >= _MAX_CHALLENGES and addr not in self._challenges:
                    self._challenges.pop(next(iter(self._challenges)))
                self._challenges[addr] = challenge
            self._send_json(addr, S_AUTH_PENDING, challenge.payload())
            return

        # Consume before verification, including on signature failure. There
        # is no await between consumption and reserving a pending approval.
        self._challenges.pop(addr, None)
        grant = self.parent._verify_auth(msg, challenge)
        if grant is None:
            self._reject_auth(addr)
            return
        if len(self._pending_auth) >= _MAX_PENDING:
            self._send_json(addr, S_AUTH_FAIL, {"reason": "等待确认的连接过多，请稍后重试"})
            return

        client_name = "".join(c for c in str(msg.get("client_name") or "")[:48] if c.isprintable()).strip() or ip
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
            if not self.parent._auth_still_valid(msg, grant):
                self._send_json(addr, S_AUTH_FAIL, {"reason": "授权已失效，请重新连接"})
                return
            client.auth_retry_until = time.monotonic() + 12.0
        finally:
            if self._pending_auth.get(addr) is grant:
                self._pending_auth.pop(addr)
            # Pipeline startup needs a registered client. Undo that reservation
            # on revocation, cancellation or failure without dropping a reconnect.
            if client and not client.auth_retry_until and self.clients.get(addr) is client:
                self.clients.pop(addr)
                self.parent.input_ctrl.release_all()
                await self.parent._maybe_stop_pipelines_if_idle()

        log.info("Native UDP client authenticated: %s (%s)", client_name, addr)
        if self.parent.on_event:
            self.parent.on_event(f"原生远控窗口已接入：{client_name}")

        self._send_auth_state(addr)
        if not self.parent.video.config.draw_mouse:
            cur = self._cursor_tracker.poll(force=True)
            if cur is not None:
                self._send(addr, MAGIC + bytes([S_CURSOR_SHAPE]) + cur.body)

    async def _handle_ctrl_json(self, client: UdpClient, raw: bytes) -> None:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        mtype = msg.get("type")
        if mtype == "set_video":
            # Native viewers handle congestion separately from browser ABR.
            if "hdr_mode" not in msg and msg.get("persist") is not False:
                msg["auto_bitrate"] = False
            try:
                await self.parent.apply_video_settings(msg, persist=bool(msg.get("persist", True)))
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
