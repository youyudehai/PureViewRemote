"""Ephemeral encrypted video path belonging to one already-authorized WSS viewer.

Only the host event loop calls this object. The pacer thread sees ciphertext
and one confirmed destination, never keys, controls or an unauthenticated peer.
"""
from __future__ import annotations

import hmac
import secrets
import struct
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from udp_proto import CODEC_H264, CODEC_HEVC, MAGIC, S_VIDEO_CHUNK, pack_video_chunks

_HELLO = MAGIC + b"\x30"
_CHALLENGE = MAGIC + b"\xb0"
_CONFIRM = MAGIC + b"\x31"
_CHALLENGE_TTL = 2.0
_HANDSHAKE_TTL = 10.0
_MIN_INTERVAL = 0.2
_AAD = struct.Struct(">BBII")
_VIDEO = struct.Struct(">BBIIQ")
_MAX_FID = 0xFFFFFFFF
_MAX_REPAIR_CHUNKS = 12
_MAX_STORED_CHUNKS = 2560  # <= 3 MiB of ciphertext payload per active session


class MobileVideo:
    """One non-migrating UDP path. A reconnect requires a new WSS offer."""

    def __init__(self, pacer):
        self.id = secrets.token_bytes(8)
        self._key = secrets.token_bytes(32)
        self._proof = secrets.token_bytes(32)
        self._cipher = AESGCM(self._key)
        self._pacer = pacer
        self._started = False
        self._addr = None
        self._until = None
        self._next_challenge = float("-inf")
        # Keep nonce tombstones for the entire short negotiation. An earlier
        # reply may still arrive while a fresh probe is already in flight.
        self._challenges: dict[bytes, tuple[tuple[str, int], bytes, float]] = {}
        self._fid = 0
        self.last_id = 0
        self._cache: dict[int, tuple[float, list[bytes], int]] = {}
        self._stored = 0
        self._next_repair = float("-inf")
        self._stream = None
        self._need_key = True

    def __getstate__(self):
        raise TypeError("Mobile video sessions cannot be persisted")

    @property
    def offer(self) -> dict[str, str]:
        """Return only to the owning, authenticated WSS connection."""
        if self._cipher is None:
            raise RuntimeError("Mobile video session closed")
        return {"type": "mobile_offer", "id": self.id.hex(),
                "key": self._key.hex(), "proof": self._proof.hex()}

    @property
    def ready(self) -> bool:
        return self._addr is not None

    def start(self, raw_socket) -> None:
        if self._cipher is not None and not self._started and raw_socket is not None:
            self._pacer.start(raw_socket)
            self._started = True

    def close(self) -> None:
        self._addr = None
        self._reset_cache()
        self._challenges.clear()
        self._key = self._proof = b""
        self._cipher = None
        if self._started:
            self._started = False
            self._pacer.stop()  # The socket is shared and belongs to the server.

    def handle(self, packet: bytes, addr: tuple[str, int], now: float) -> bytes | None:
        """Check a UDP path proof. Only valid, fresh probes elicit a reply."""
        if (self._cipher is None or self.ready or len(packet) not in (59, 75)
                or packet[3:11] != self.id or (self._until is not None and now >= self._until)):
            return None
        hello = packet[:3] == _HELLO and len(packet) == 59
        confirm = packet[:3] == _CONFIRM and len(packet) == 75
        if not hello and not confirm:
            return None
        nonce = packet[11:27]
        if hello and (now < self._next_challenge or nonce in self._challenges):
            return None
        if not hmac.compare_digest(hmac.digest(self._proof, packet[:-32], "sha256"), packet[-32:]):
            return None
        if hello:
            if self._until is None:
                self._until = now + _HANDSHAKE_TTL
            self._next_challenge = now + _MIN_INTERVAL
            challenge = secrets.token_bytes(16)
            self._challenges[nonce] = addr, challenge, now + _CHALLENGE_TTL
            reply = _CHALLENGE + self.id + nonce + challenge
            return reply + hmac.digest(self._proof, reply, "sha256")

        pending = self._challenges.get(nonce)
        if (pending and pending[0] == addr and now < pending[2]
                and hmac.compare_digest(packet[27:43], pending[1])):
            self._addr = addr
            self._challenges.clear()
        return None

    def _reset_cache(self) -> None:
        self._cache.clear()
        self._stored = 0

    def _remember(self, fid: int, chunks: list[bytes], keyframe: bool) -> None:
        # Retain references to the original wire bytes. No re-encryption,
        # parity retransmission or cross-GOP repairs.
        if keyframe:
            self._reset_cache()
        if len(chunks) > _MAX_STORED_CHUNKS:
            return
        data = [chunk for chunk in chunks if chunk[2] == S_VIDEO_CHUNK]
        now = time.monotonic()
        for old in tuple(self._cache):
            expires, packets, _ = self._cache[old]
            if expires <= now or len(self._cache) >= 12 or self._stored + len(data) > _MAX_STORED_CHUNKS:
                del self._cache[old]
                self._stored -= len(packets)
        self._cache[fid] = (now + (0.8 if keyframe else 0.16), data, 0)
        self._stored += len(data)

    def repair(self, fid, parts, generation: int) -> None:
        """Only called for the owning WSS. Never use an address supplied by the requester."""
        if (not self.ready or not self._started or self._stream is None or self._stream[0] != generation
                or type(fid) is not int or fid not in self._cache or not isinstance(parts, list)
                or len(parts) > _MAX_REPAIR_CHUNKS):
            return
        now = time.monotonic()
        expires, packets, tries = self._cache[fid]
        if now < self._next_repair or now >= expires or tries >= 2:
            return
        # An empty list denotes a completely lost *small* frame, including
        # single-packet deltas with no XOR parity.
        if not parts:
            if len(packets) > _MAX_REPAIR_CHUNKS:
                return
            selected = packets
        elif (any(type(i) is not int or not 0 <= i < len(packets) for i in parts)
              or len(set(parts)) != len(parts)):
            return
        else:
            selected = [packets[i] for i in parts]
        self._next_repair = now + 0.04
        self._cache[fid] = expires, packets, tries + 1
        self._pacer.enqueue_retransmit(self._addr, selected)

    def send(self, data: bytes, keyframe: bool, codec_id: int, generation: int,
             capture_ms: int, pts_us: int, fps: int) -> bool:
        """Queue only authenticated ciphertext. Never wrap the per-key nonce."""
        if not self.ready or not self._started:
            return False
        if self._fid >= _MAX_FID:
            self.close()
            return False
        stream = (generation, codec_id)
        if stream != self._stream:
            self._reset_cache()
            if self._stream is not None:
                self._pacer.clear_pending()
            self._stream = stream
            self._need_key = True
        if self._need_key and not keyframe:
            return False
        if (codec_id not in (CODEC_H264, CODEC_HEVC)
                or not data.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01"))
                or len(data) <= (3 if data[2] == 1 else 4)
                or not 0 <= pts_us < 1 << 64):
            self._need_key = True
            return False

        # Reserve the counter before encryption. Even a failed send must never
        # reuse a nonce. Generation changes affect the decoder, not the key.
        self._fid += 1
        fid = self._fid
        key = int(bool(keyframe))
        flags = key | (codec_id << 1)
        gen = generation & 0xFF
        cap = capture_ms & 0xFFFFFFFF
        aad = _AAD.pack(flags, gen, fid, cap)
        plain = _VIDEO.pack(1, key, fid, cap, pts_us) + data
        self._need_key = True
        ciphertext = self._cipher.encrypt(fid.to_bytes(12, "big"), plain, aad)
        chunks = pack_video_chunks(ciphertext, fid, bool(key), codec_id, gen, cap)
        if not chunks:
            return False
        self._pacer.enqueue([self._addr], chunks, bool(key), fps)
        self.last_id = fid
        self._remember(fid, chunks, bool(key))
        self._need_key = False
        return True
