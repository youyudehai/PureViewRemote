"""Zero-bloat native UDP binary protocol, Annex-B converter, MTU chunker, and SDL2->XT scancode map."""

from __future__ import annotations

import ctypes
import os
import socket
import struct
from dataclasses import dataclass

MAGIC = b"PV"


def disable_udp_connreset(sock: socket.socket) -> None:
    """Disable Windows Winsock SIO_UDP_CONNRESET (10054) on connectionless UDP sockets."""
    if os.name != "nt":
        return
    try:
        SIO_UDP_CONNRESET = 0x9800000C
        flag = ctypes.c_int(0)
        bytes_returned = ctypes.c_ulong(0)
        ctypes.windll.ws2_32.WSAIoctl(
            sock.fileno(),
            SIO_UDP_CONNRESET,
            ctypes.byref(flag),
            ctypes.sizeof(flag),
            None,
            0,
            ctypes.byref(bytes_returned),
            None,
            None,
        )
    except Exception:
        pass

# Client -> Server packet types
C_AUTH = 0x01
C_PING = 0x02
C_CTRL = 0x03
C_DISCONNECT = 0x04
C_HELLO = 0x05
C_MOUSE_ABS = 0x10
C_MOUSE_REL = 0x11
C_MOUSE_BTN = 0x12
C_MOUSE_WHEEL = 0x13
C_KEY_SCAN = 0x15
C_KEY_DOM = 0x16
C_NACK = 0x17
C_CHUNK_NACK = 0x18

# Server -> Client packet types
S_AUTH_PENDING = 0x81
S_AUTH_OK = 0x82
S_AUTH_FAIL = 0x83
S_PONG = 0x84
S_CTRL_ACK = 0x85
S_CTRL_JSON = 0x86
S_HELLO_OK = 0x87
S_VIDEO_CONFIG = 0x90
S_VIDEO_CHUNK = 0x91
S_AUDIO_PKT = 0x92
S_VIDEO_FEC = 0x93
S_CURSOR_SHAPE = 0x94

# MTU-safe payload per UDP datagram (1180 + 20 hdr = 1200B, avoids IP fragmentation over PPPoE / EasyTier / VPN)
MAX_CHUNK_PAYLOAD = 1180
FEC_GROUP_SIZE = 8

# Codec IDs packed into video chunk flags
CODEC_H264 = 0
CODEC_HEVC = 1
CODEC_AV1 = 2


def codec_name_to_id(codec_str: str) -> int:
    low = (codec_str or "").lower()
    if low.startswith(("hvc", "hev", "h265")):
        return CODEC_HEVC
    if low.startswith("av01") or low == "av1":
        return CODEC_AV1
    return CODEC_H264


def codec_id_to_pyav(codec_id: int) -> str:
    if codec_id == CODEC_HEVC:
        return "hevc"
    if codec_id == CODEC_AV1:
        return "libdav1d"
    return "h264"


# ---------------------------------------------------------------------------
# MP4 AVCC / HVCC -> Annex-B conversion (so every keyframe is 100% self-contained)
# ---------------------------------------------------------------------------
def avcc_to_annexb_headers(avcc: bytes) -> tuple[bytes, int]:
    """Extract Annex-B SPS+PPS bytes and NAL length_size (usually 4) from avcC config record."""
    if len(avcc) < 7:
        return b"", 4
    length_size = (avcc[4] & 0x03) + 1
    out = bytearray()
    pos = 5
    num_sps = avcc[pos] & 0x1F
    pos += 1
    for _ in range(num_sps):
        if pos + 2 > len(avcc):
            break
        nlen = struct.unpack_from(">H", avcc, pos)[0]
        pos += 2
        if pos + nlen <= len(avcc):
            out += b"\x00\x00\x00\x01" + avcc[pos : pos + nlen]
        pos += nlen
    if pos < len(avcc):
        num_pps = avcc[pos]
        pos += 1
        for _ in range(num_pps):
            if pos + 2 > len(avcc):
                break
            nlen = struct.unpack_from(">H", avcc, pos)[0]
            pos += 2
            if pos + nlen <= len(avcc):
                out += b"\x00\x00\x00\x01" + avcc[pos : pos + nlen]
            pos += nlen
    return bytes(out), length_size


def hvcc_to_annexb_headers(hvcc: bytes) -> tuple[bytes, int]:
    """Extract Annex-B VPS+SPS+PPS bytes and NAL length_size (usually 4) from hvcC config record."""
    if len(hvcc) < 23:
        return b"", 4
    length_size = (hvcc[21] & 0x03) + 1
    num_arrays = hvcc[22]
    pos = 23
    out = bytearray()
    for _ in range(num_arrays):
        if pos + 3 > len(hvcc):
            break
        _nal_type = hvcc[pos] & 0x3F
        num_nalus = struct.unpack_from(">H", hvcc, pos + 1)[0]
        pos += 3
        for _ in range(num_nalus):
            if pos + 2 > len(hvcc):
                break
            nlen = struct.unpack_from(">H", hvcc, pos)[0]
            pos += 2
            if pos + nlen <= len(hvcc):
                out += b"\x00\x00\x00\x01" + hvcc[pos : pos + nlen]
            pos += nlen
    return bytes(out), length_size


def mp4_sample_to_annexb(sample: bytes, length_size: int = 4, header_prefix: bytes = b"") -> bytes:
    """Convert MP4 length-prefixed NALU sample (from mdat) into Annex-B byte stream."""
    out = bytearray(header_prefix)
    pos = 0
    total = len(sample)
    while pos + length_size <= total:
        if length_size == 4:
            nlen = struct.unpack_from(">I", sample, pos)[0]
        elif length_size == 2:
            nlen = struct.unpack_from(">H", sample, pos)[0]
        elif length_size == 1:
            nlen = sample[pos]
        else:
            nlen = int.from_bytes(sample[pos : pos + length_size], "big")
        pos += length_size
        if nlen <= 0 or pos + nlen > total:
            break
        out += b"\x00\x00\x00\x01"
        out += sample[pos : pos + nlen]
        pos += nlen
    return bytes(out)


# ---------------------------------------------------------------------------
# Video Frame Chunking, Lightweight XOR FEC (1-of-8), & Zero-Lag Reassembly
# ---------------------------------------------------------------------------
# Data Chunk Header: 'PV'(2) + 0x91(1) + flags(1) + gen(1) + frame_id(4) + idx(2) + total(2) + cap_ms(4) = 17 bytes
VIDEO_CHUNK_HDR = struct.Struct(">2sBBB I HH I")
# XOR FEC Header:    'PV'(2) + 0x93(1) + flags(1) + gen(1) + frame_id(4) + grp_start(2) + grp_len(1) + total(2) + cap_ms(4) + xor_len(2) = 20 bytes
VIDEO_FEC_HDR = struct.Struct(">2sBBB I HBH I H")


def _xor_fixed_blocks(blocks: list[bytes], width: int = MAX_CHUNK_PAYLOAD) -> bytes:
    """Fast C-level arbitrary-precision int XOR across fixed-width byte blocks."""
    acc = 0
    for b in blocks:
        if len(b) < width:
            b = b + bytes(width - len(b))
        acc ^= int.from_bytes(b, "little")
    return acc.to_bytes(width, "little")


def pack_video_chunks(
    frame_bytes: bytes,
    frame_id: int,
    is_keyframe: bool,
    codec_id: int,
    stream_gen: int,
    capture_ts_ms: int,
    enable_fec: bool = True,
) -> list[bytes]:
    """Chunk a frame and INTERLEAVE 1 XOR FEC parity packet immediately after each FEC_GROUP_SIZE block.

    Interleaving ensures tail burst drops never wipe out earlier blocks' FEC protection.
    """
    total_len = len(frame_bytes)
    if total_len == 0:
        return []
    n_chunks = (total_len + MAX_CHUNK_PAYLOAD - 1) // MAX_CHUNK_PAYLOAD
    if n_chunks > 65535:
        return []
    flags = (1 if is_keyframe else 0) | ((codec_id & 0x03) << 1)
    gen_b = stream_gen & 0xFF
    fid_u32 = frame_id & 0xFFFFFFFF
    cap_u32 = capture_ts_ms & 0xFFFFFFFF

    raw_chunks: list[bytes] = [
        frame_bytes[idx * MAX_CHUNK_PAYLOAD : (idx + 1) * MAX_CHUNK_PAYLOAD]
        for idx in range(n_chunks)
    ]

    out: list[bytes] = []
    for grp_start in range(0, n_chunks, FEC_GROUP_SIZE):
        grp_end = min(n_chunks, grp_start + FEC_GROUP_SIZE)
        for idx in range(grp_start, grp_end):
            hdr = VIDEO_CHUNK_HDR.pack(MAGIC, S_VIDEO_CHUNK, flags, gen_b, fid_u32, idx, n_chunks, cap_u32)
            out.append(hdr + raw_chunks[idx])

        if enable_fec and n_chunks >= 2:
            f_start = grp_start
            grp = raw_chunks[grp_start:grp_end]
            if len(grp) < 2:
                if f_start > 0:
                    f_start -= 1
                    grp = raw_chunks[f_start : f_start + 2]
                else:
                    continue
            xor_len = 0
            for c in grp:
                xor_len ^= len(c)
            parity = _xor_fixed_blocks(grp, MAX_CHUNK_PAYLOAD)
            fhdr = VIDEO_FEC_HDR.pack(
                MAGIC, S_VIDEO_FEC, flags, gen_b, fid_u32, f_start, len(grp), n_chunks, cap_u32, xor_len & 0xFFFF
            )
            out.append(fhdr + parity)
    return out


def pack_chunk_nack(frame_id: int, missing_indices: list[int]) -> bytes:
    """Build C_CHUNK_NACK packet asking server to retransmit up to 48 missing chunks of an incomplete keyframe."""
    sel = missing_indices[:48]
    buf = bytearray(MAGIC + bytes([C_CHUNK_NACK]) + struct.pack(">IH", frame_id & 0xFFFFFFFF, len(sel)))
    for idx in sel:
        buf += struct.pack(">H", idx & 0xFFFF)
    return bytes(buf)


def unpack_chunk_nack(body: bytes) -> tuple[int, list[int]] | None:
    if len(body) < 6:
        return None
    fid, cnt = struct.unpack_from(">IH", body, 0)
    if cnt == 0 or len(body) < 6 + cnt * 2:
        return None
    indices = [struct.unpack_from(">H", body, 6 + i * 2)[0] for i in range(cnt)]
    return fid, indices


@dataclass
class AssembledFrame:
    frame_id: int
    is_keyframe: bool
    codec_id: int
    stream_gen: int
    capture_ts_ms: int
    data: bytes


class FrameReassembler:
    """Zero-lag UDP frame reassembler with protected keyframe slot, interleaved XOR FEC, and selective Chunk NACK."""

    def __init__(self) -> None:
        # fid -> [flags, gen, cap_ms, total, got, parts, fec_list, created_ts, last_rx_ts]
        self._frames: dict[int, list] = {}
        self._stream_gen: int | None = None
        # Dedicated protected slot for the newest incomplete keyframe (NEVER evicted by arriving delta frames!)
        self._kf_fid: int = 0
        self._kf_entry: list | None = None
        self.waiting_keyframe: bool = True
        self.highest_completed_id: int = 0
        self.highest_seen_id: int = 0
        self.incomplete_drops: int = 0
        self.fec_recoveries: int = 0

    def accept_generation(self, gen: int) -> bool:
        """Ignore late UDP packets from an old encoder, including 255 -> 0 wrap."""
        if self._stream_gen == gen:
            return True
        if self._stream_gen is not None and ((gen - self._stream_gen) & 0xFF) >= 128:
            return False
        self.reset()
        self._stream_gen = gen
        return True

    def reset(self) -> None:
        self._stream_gen = None
        self.waiting_keyframe = True
        self._frames.clear()
        self._kf_fid = 0
        self._kf_entry = None
        self.highest_completed_id = 0
        self.highest_seen_id = 0

    def get_keyframe_progress(self) -> tuple[int, int, int] | None:
        """Return (frame_id, received_chunks, total_chunks) for the in-progress keyframe, if any."""
        if self._kf_entry is None:
            return None
        return self._kf_fid, self._kf_entry[4], self._kf_entry[3]

    def get_missing_keyframe_chunks(self, min_idle_s: float = 0.045, max_count: int = 48) -> tuple[int, list[int]] | None:
        """Return missing chunk indices for the in-progress keyframe so the viewer can request 1-RTT selective NACK."""
        import time as _time
        entry = self._kf_entry
        if entry is None:
            return None
        now = _time.monotonic()
        # Expire ancient incomplete keyframe (> 2.5s)
        if (now - entry[7]) > 2.5:
            self._kf_entry = None
            self._kf_fid = 0
            return None
        # Request NACK once chunks have arrived and either burst paused (>= min_idle_s) or keyframe age > 80ms
        if (now - entry[8]) < min_idle_s and (now - entry[7]) < 0.08:
            return None
        parts: list[bytes | None] = entry[5]
        missing = [i for i, p in enumerate(parts) if p is None]
        if not missing:
            return None
        return self._kf_fid, missing[:max_count]

    def _get_or_create(self, fid: int, flags: int, gen: int, cap_ms: int, total: int) -> list | None:
        import time as _time
        now = _time.monotonic()
        is_key = bool(flags & 1)

        if is_key:
            if self._kf_entry is not None and self._kf_fid == fid:
                self._kf_entry[8] = now
                return self._kf_entry
            if self._kf_entry is not None and fid < self._kf_fid and (self._kf_fid - fid) < 10000:
                return None  # Ignore older keyframe once newer keyframe has started
            if self._kf_entry is not None:
                self.incomplete_drops += 1
            entry = [flags, gen, cap_ms, total, 0, [None] * total, [], now, now]
            self._kf_fid = fid
            self._kf_entry = entry
            return entry

        # While waiting for a keyframe, ignore delta frames completely so they never pollute buffers or drop keyframes
        if self.waiting_keyframe:
            return None

        entry = self._frames.get(fid)
        if entry is None:
            if len(self._frames) >= 3:
                oldest = min(self._frames.keys())
                if oldest < fid:
                    self._frames.pop(oldest, None)
                    self.incomplete_drops += 1
            entry = [flags, gen, cap_ms, total, 0, [None] * total, [], now, now]
            self._frames[fid] = entry
        else:
            entry[8] = now
        return entry

    def _try_fec_recover(self, entry: list) -> None:
        total: int = entry[3]
        parts: list[bytes | None] = entry[5]
        fecs: list[tuple[int, int, int, bytes]] = entry[6]
        if not fecs or entry[4] >= total:
            return
        progressed = True
        while progressed and entry[4] < total:
            progressed = False
            remaining_fecs = []
            for grp_start, grp_len, xor_len, parity in fecs:
                missing_idx = -1
                missing_cnt = 0
                for idx in range(grp_start, min(total, grp_start + grp_len)):
                    if parts[idx] is None:
                        missing_idx = idx
                        missing_cnt += 1
                        if missing_cnt > 1:
                            break
                if missing_cnt == 0:
                    continue
                if missing_cnt == 1 and missing_idx >= 0:
                    present_blocks = [parity]
                    rec_len = xor_len
                    for idx in range(grp_start, min(total, grp_start + grp_len)):
                        if idx != missing_idx:
                            blk = parts[idx]
                            assert blk is not None
                            present_blocks.append(blk)
                            rec_len ^= len(blk)
                    width = len(parity)
                    if 0 <= rec_len <= width:
                        recovered = _xor_fixed_blocks(present_blocks, width)[:rec_len]
                        parts[missing_idx] = recovered
                        entry[4] += 1
                        self.fec_recoveries += 1
                        progressed = True
                else:
                    remaining_fecs.append((grp_start, grp_len, xor_len, parity))
            fecs = remaining_fecs
            entry[6] = fecs

    def _complete_entry(self, fid: int, entry: list) -> AssembledFrame:
        is_key = bool(entry[0] & 1)
        parts = entry[5]
        if is_key and self._kf_fid == fid:
            self._kf_entry = None
            self._kf_fid = 0
            self.waiting_keyframe = False
        else:
            self._frames.pop(fid, None)
        if fid > self.highest_completed_id or (self.highest_completed_id - fid) >= 10000:
            self.highest_completed_id = fid
        self._prune_older(fid)
        return AssembledFrame(
            frame_id=fid,
            is_keyframe=is_key,
            codec_id=(entry[0] >> 1) & 0x03,
            stream_gen=entry[1],
            capture_ts_ms=entry[2],
            data=b"".join(p for p in parts if p is not None),
        )

    def feed(self, datagram: bytes) -> AssembledFrame | None:
        if len(datagram) < 3 or datagram[:2] != MAGIC:
            return None
        ptype = datagram[2]

        if ptype == S_VIDEO_CHUNK:
            if len(datagram) < VIDEO_CHUNK_HDR.size:
                return None
            _magic, _pt, flags, gen, fid, idx, total, cap_ms = VIDEO_CHUNK_HDR.unpack_from(datagram, 0)
            if total == 0 or idx >= total:
                return None
            if not self.accept_generation(gen):
                return None
            if fid <= self.highest_completed_id and (self.highest_completed_id - fid) < 10000:
                return None
            if fid > self.highest_seen_id:
                self.highest_seen_id = fid

            is_key = bool(flags & 1)
            if not is_key and self.waiting_keyframe:
                return None

            payload = datagram[VIDEO_CHUNK_HDR.size :]
            if total == 1:
                if is_key:
                    self.waiting_keyframe = False
                self.highest_completed_id = fid
                self._prune_older(fid)
                return AssembledFrame(
                    frame_id=fid,
                    is_keyframe=is_key,
                    codec_id=(flags >> 1) & 0x03,
                    stream_gen=gen,
                    capture_ts_ms=cap_ms,
                    data=payload,
                )

            entry = self._get_or_create(fid, flags, gen, cap_ms, total)
            if entry is None or entry[3] != total:
                return None
            parts = entry[5]
            if parts[idx] is None:
                parts[idx] = payload
                entry[4] += 1
                self._try_fec_recover(entry)
                if entry[4] >= total:
                    return self._complete_entry(fid, entry)
            return None

        if ptype == S_VIDEO_FEC:
            if len(datagram) <= VIDEO_FEC_HDR.size:
                return None
            _magic, _pt, flags, gen, fid, grp_start, grp_len, total, cap_ms, xor_len = VIDEO_FEC_HDR.unpack_from(datagram, 0)
            if total < 2 or grp_len < 2 or grp_start + grp_len > total:
                return None
            if not self.accept_generation(gen):
                return None
            if fid <= self.highest_completed_id and (self.highest_completed_id - fid) < 10000:
                return None
            if fid > self.highest_seen_id:
                self.highest_seen_id = fid

            if not (flags & 1) and self.waiting_keyframe:
                return None

            parity = datagram[VIDEO_FEC_HDR.size :]
            entry = self._get_or_create(fid, flags, gen, cap_ms, total)
            if entry is None or entry[3] != total:
                return None
            entry[6].append((grp_start, grp_len, xor_len, parity))
            self._try_fec_recover(entry)
            if entry[4] >= total:
                return self._complete_entry(fid, entry)
            return None

        return None

    def _prune_older(self, fid: int) -> None:
        # Prune older delta frames only; protected keyframe slot is never killed by delta frames!
        for k in [k for k in self._frames.keys() if k < fid]:
            self._frames.pop(k, None)
            self.incomplete_drops += 1


# ---------------------------------------------------------------------------
# SDL2 USB HID Scancode -> Windows XT Hardware Scancode (scan, is_extended)
# Direct hardware scancodes guarantee 100% DirectInput/RawInput game support.
# ---------------------------------------------------------------------------
SDL_SCANCODE_TO_XT: dict[int, tuple[int, bool]] = {
    4: (0x1E, False),   # A
    5: (0x30, False),   # B
    6: (0x2E, False),   # C
    7: (0x20, False),   # D
    8: (0x12, False),   # E
    9: (0x21, False),   # F
    10: (0x22, False),  # G
    11: (0x23, False),  # H
    12: (0x17, False),  # I
    13: (0x24, False),  # J
    14: (0x25, False),  # K
    15: (0x26, False),  # L
    16: (0x32, False),  # M
    17: (0x31, False),  # N
    18: (0x18, False),  # O
    19: (0x19, False),  # P
    20: (0x10, False),  # Q
    21: (0x13, False),  # R
    22: (0x1F, False),  # S
    23: (0x14, False),  # T
    24: (0x16, False),  # U
    25: (0x2F, False),  # V
    26: (0x11, False),  # W
    27: (0x2D, False),  # X
    28: (0x15, False),  # Y
    29: (0x2C, False),  # Z
    30: (0x02, False),  # 1
    31: (0x03, False),  # 2
    32: (0x04, False),  # 3
    33: (0x05, False),  # 4
    34: (0x06, False),  # 5
    35: (0x07, False),  # 6
    36: (0x08, False),  # 7
    37: (0x09, False),  # 8
    38: (0x0A, False),  # 9
    39: (0x0B, False),  # 0
    40: (0x1C, False),  # Return
    41: (0x01, False),  # Escape
    42: (0x0E, False),  # Backspace
    43: (0x0F, False),  # Tab
    44: (0x39, False),  # Space
    45: (0x0C, False),  # Minus
    46: (0x0D, False),  # Equals
    47: (0x1A, False),  # LeftBracket
    48: (0x1B, False),  # RightBracket
    49: (0x2B, False),  # Backslash
    51: (0x27, False),  # Semicolon
    52: (0x28, False),  # Apostrophe
    53: (0x29, False),  # Grave
    54: (0x33, False),  # Comma
    55: (0x34, False),  # Period
    56: (0x35, False),  # Slash
    57: (0x3A, False),  # CapsLock
    58: (0x3B, False),  # F1
    59: (0x3C, False),  # F2
    60: (0x3D, False),  # F3
    61: (0x3E, False),  # F4
    62: (0x3F, False),  # F5
    63: (0x40, False),  # F6
    64: (0x41, False),  # F7
    65: (0x42, False),  # F8
    66: (0x43, False),  # F9
    67: (0x44, False),  # F10
    68: (0x57, False),  # F11
    69: (0x58, False),  # F12
    70: (0x37, True),   # PrintScreen
    71: (0x46, False),  # ScrollLock
    73: (0x52, True),   # Insert
    74: (0x47, True),   # Home
    75: (0x49, True),   # PageUp
    76: (0x53, True),   # Delete
    77: (0x4F, True),   # End
    78: (0x51, True),   # PageDown
    79: (0x4D, True),   # Right
    80: (0x4B, True),   # Left
    81: (0x50, True),   # Down
    82: (0x48, True),   # Up
    83: (0x45, True),   # NumLock
    84: (0x35, True),   # KP_Divide
    85: (0x37, False),  # KP_Multiply
    86: (0x4A, False),  # KP_Minus
    87: (0x4E, False),  # KP_Plus
    88: (0x1C, True),   # KP_Enter
    89: (0x4F, False),  # KP_1
    90: (0x50, False),  # KP_2
    91: (0x51, False),  # KP_3
    92: (0x4B, False),  # KP_4
    93: (0x4C, False),  # KP_5
    94: (0x4D, False),  # KP_6
    95: (0x47, False),  # KP_7
    96: (0x48, False),  # KP_8
    97: (0x49, False),  # KP_9
    98: (0x52, False),  # KP_0
    99: (0x53, False),  # KP_Period
    101: (0x5D, True),  # Application / Menu
    224: (0x1D, False), # LCtrl
    225: (0x2A, False), # LShift
    226: (0x38, False), # LAlt
    227: (0x5B, True),  # LGui (Win)
    228: (0x1D, True),  # RCtrl
    229: (0x36, True),  # RShift
    230: (0x38, True),  # RAlt
    231: (0x5C, True),  # RGui (Win)
}
