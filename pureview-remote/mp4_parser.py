"""Zero-buffer ISO BMFF (fMP4) stream parser for WebCodecs and MSE dual-mode streaming."""

from __future__ import annotations

import asyncio
import base64
import struct
from dataclasses import dataclass
from typing import Iterator

_CONTAINER_BOXES = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"moof", b"traf"}
_VISUAL_SAMPLE_ENTRIES = {b"avc1", b"avc3", b"hvc1", b"hev1", b"av01"}
_AUDIO_SAMPLE_ENTRIES = {b"Opus", b"mp4a"}


@dataclass
class StreamInitInfo:
    media_type: str              # "video" | "audio"
    codec: str                   # WebCodecs RFC 6381 codec string e.g. avc1.640033 / hvc1.1.6.L150.90 / av01.0.12M.08 / opus
    mime_type: str               # MSE MIME e.g. video/mp4; codecs="avc1.640033"
    description: bytes           # avcC / hvcC / av1C / dOps box payload
    width: int
    height: int
    timescale: int
    init_segment: bytes          # raw ftyp + moov for MSE fallback

    def to_meta_dict(self) -> dict:
        return {
            "media_type": self.media_type,
            "codec": self.codec,
            "mime_type": self.mime_type,
            "description_b64": base64.b64encode(self.description).decode("ascii") if self.description else "",
            "init_b64": base64.b64encode(self.init_segment).decode("ascii"),
            "width": self.width,
            "height": self.height,
            "timescale": self.timescale,
        }


@dataclass
class MediaSample:
    is_keyframe: bool
    timestamp_us: int
    sample_data: bytes           # raw elementary sample from mdat (for WebCodecs)
    raw_fragment: bytes          # raw moof + mdat (for MSE fallback)
    annex_b: bool = False        # native NVENC writes in-band headers for UDP


def iter_boxes(buf: bytes, start: int = 0, end: int | None = None) -> Iterator[tuple[bytes, bytes, bytes]]:
    end = len(buf) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, btype = struct.unpack_from(">I4s", buf, pos)
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
            hdr = 8
        else:
            hdr = 8
        if size < hdr or pos + size > end:
            break
        yield btype, buf[pos + hdr : pos + size], buf[pos : pos + size]
        pos += size


def find_box(buf: bytes, target: bytes) -> bytes | None:
    for btype, payload, _raw in iter_boxes(buf):
        if btype == target:
            return payload
        if btype in _CONTAINER_BOXES:
            res = find_box(payload, target)
            if res is not None:
                return res
        elif btype == b"stsd":
            if len(payload) > 8:
                res = find_box(payload[8:], target)
                if res is not None:
                    return res
        elif btype in _VISUAL_SAMPLE_ENTRIES:
            if len(payload) > 78:
                res = find_box(payload[78:], target)
                if res is not None:
                    return res
        elif btype in _AUDIO_SAMPLE_ENTRIES:
            if len(payload) > 28:
                res = find_box(payload[28:], target)
                if res is not None:
                    return res
    return None


def _reverse_bits_32(val: int) -> int:
    res = 0
    for i in range(32):
        if (val >> i) & 1:
            res |= 1 << (31 - i)
    return res


def build_h264_codec_string(avcc: bytes) -> str:
    if len(avcc) >= 4:
        return f"avc1.{avcc[1]:02x}{avcc[2]:02x}{avcc[3]:02x}"
    return "avc1.640033"


def build_hevc_codec_string(hvcc: bytes, sample_tag: str = "hvc1") -> str:
    """Build exact ISO/IEC 14496-15 HEVC codec string from hvcC payload."""
    if len(hvcc) < 13:
        return f"{sample_tag}.1.6.L150.90"
    b1 = hvcc[1]
    profile_space = ("", "A", "B", "C")[(b1 >> 6) & 0x03]
    tier = "H" if ((b1 >> 5) & 0x01) else "L"
    profile_idc = b1 & 0x1F
    compat_raw = struct.unpack_from(">I", hvcc, 2)[0]
    compat_rev = _reverse_bits_32(compat_raw)
    level_idc = hvcc[12]

    constraints = list(hvcc[6:12])
    while len(constraints) > 1 and constraints[-1] == 0:
        constraints.pop()
    c_str = ".".join(f"{c:02X}" for c in constraints)
    return f"{sample_tag}.{profile_space}{profile_idc}.{compat_rev:x}.{tier}{level_idc}.{c_str}"


def build_av1_codec_string(av1c: bytes) -> str:
    """Build exact AV1 ISO BMFF codec string from av1C payload."""
    if len(av1c) < 4:
        return "av01.0.12M.08"
    seq_profile = (av1c[1] >> 5) & 0x07
    seq_level_idx = av1c[1] & 0x1F
    seq_tier = "H" if ((av1c[2] >> 7) & 0x01) else "M"
    high_bitdepth = (av1c[2] >> 6) & 0x01
    twelve_bit = (av1c[2] >> 5) & 0x01
    bit_depth = 12 if (high_bitdepth and twelve_bit) else (10 if high_bitdepth else 8)
    return f"av01.{seq_profile}.{seq_level_idx:02d}{seq_tier}.{bit_depth:02d}"


def parse_init_segment(ftyp_raw: bytes, moov_raw: bytes) -> StreamInitInfo:
    """Extract codec string, description record, dimensions, and timescale from ftyp+moov."""
    init_seg = ftyp_raw + moov_raw

    # Timescale from mdhd
    timescale = 90000
    mdhd = find_box(moov_raw, b"mdhd")
    if mdhd and len(mdhd) >= 16:
        ver = mdhd[0]
        if ver == 1 and len(mdhd) >= 24:
            timescale = struct.unpack_from(">I", mdhd, 20)[0] or 90000
        elif ver == 0 and len(mdhd) >= 16:
            timescale = struct.unpack_from(">I", mdhd, 12)[0] or 90000

    # Dimensions from visual sample entry inside stsd
    width, height = 0, 0
    sample_entry_tag = b""
    stsd = find_box(moov_raw, b"stsd")
    if stsd and len(stsd) > 8:
        for btype, payload, _ in iter_boxes(stsd[8:]):
            sample_entry_tag = btype
            if btype in _VISUAL_SAMPLE_ENTRIES and len(payload) >= 28:
                width, height = struct.unpack_from(">HH", payload, 24)
            break

    # Detect codec config box
    avcc = find_box(moov_raw, b"avcC")
    if avcc is not None:
        codec = build_h264_codec_string(avcc)
        return StreamInitInfo("video", codec, f'video/mp4; codecs="{codec}"', avcc, width, height, timescale, init_seg)

    hvcc = find_box(moov_raw, b"hvcC")
    if hvcc is not None:
        tag = sample_entry_tag.decode("ascii", errors="ignore") if sample_entry_tag in (b"hvc1", b"hev1") else "hvc1"
        codec = build_hevc_codec_string(hvcc, tag)
        return StreamInitInfo("video", codec, f'video/mp4; codecs="{codec}"', hvcc, width, height, timescale, init_seg)

    av1c = find_box(moov_raw, b"av1C")
    if av1c is not None:
        codec = build_av1_codec_string(av1c)
        return StreamInitInfo("video", codec, f'video/mp4; codecs="{codec}"', av1c, width, height, timescale, init_seg)

    dops = find_box(moov_raw, b"dOps")
    if dops is not None or sample_entry_tag == b"Opus":
        return StreamInitInfo("audio", "opus", 'audio/mp4; codecs="opus"', dops or b"", 0, 0, timescale, init_seg)

    return StreamInitInfo("video", "avc1.640033", 'video/mp4; codecs="avc1.640033"', b"", width, height, timescale, init_seg)


def parse_moof_mdat(moof_raw: bytes, mdat_raw: bytes, timescale: int) -> MediaSample:
    """Extract keyframe flag, timestamp (microseconds), and elementary sample bytes."""
    # Parse baseMediaDecodeTime from tfdt
    decode_time = 0
    tfdt = find_box(moof_raw, b"tfdt")
    if tfdt and len(tfdt) >= 8:
        ver = tfdt[0]
        if ver == 1 and len(tfdt) >= 12:
            decode_time = struct.unpack_from(">Q", tfdt, 4)[0]
        elif ver == 0 and len(tfdt) >= 8:
            decode_time = struct.unpack_from(">I", tfdt, 4)[0]

    ts_us = int((decode_time * 1_000_000) // max(1, timescale))

    # Determine sample_flags from trun (first_sample_flags / per-sample flags) or tfhd default_sample_flags
    sample_flags: int | None = None
    trun = find_box(moof_raw, b"trun")
    if trun and len(trun) >= 8:
        ver_flags = struct.unpack_from(">I", trun, 0)[0]
        flags = ver_flags & 0xFFFFFF
        off = 8
        if flags & 0x000001:
            off += 4  # data_offset
        if (flags & 0x000004) and off + 4 <= len(trun):
            sample_flags = struct.unpack_from(">I", trun, off)[0]
            off += 4
        if sample_flags is None:
            if flags & 0x000100:
                off += 4
            if flags & 0x000200:
                off += 4
            if (flags & 0x000400) and off + 4 <= len(trun):
                sample_flags = struct.unpack_from(">I", trun, off)[0]

    if sample_flags is None:
        tfhd = find_box(moof_raw, b"tfhd")
        if tfhd and len(tfhd) >= 8:
            tflags = struct.unpack_from(">I", tfhd, 0)[0] & 0xFFFFFF
            off = 8
            if tflags & 0x000001:
                off += 8  # base_data_offset
            if tflags & 0x000002:
                off += 4  # sample_description_index
            if tflags & 0x000008:
                off += 4  # default_sample_duration
            if tflags & 0x000010:
                off += 4  # default_sample_size
            if (tflags & 0x000020) and off + 4 <= len(tfhd):
                sample_flags = struct.unpack_from(">I", tfhd, off)[0]

    # ISO 14496-12: bit 16 (0x00010000) = sample_is_non_sync_sample
    is_keyframe = True if sample_flags is None else ((sample_flags & 0x00010000) == 0)

    # Strip mdat box header (8 bytes normal or 16 bytes extended size)
    size_field = struct.unpack_from(">I", mdat_raw, 0)[0]
    mdat_hdr = 16 if size_field == 1 else 8
    sample_data = mdat_raw[mdat_hdr:]

    return MediaSample(
        is_keyframe=is_keyframe,
        timestamp_us=ts_us,
        sample_data=sample_data,
        raw_fragment=moof_raw + mdat_raw,
    )


async def read_mp4_box(reader: asyncio.StreamReader) -> tuple[bytes, bytes] | None:
    """Read one complete MP4 top-level box from an asyncio StreamReader. Returns (box_type, raw_box)."""
    try:
        hdr = await reader.readexactly(8)
    except asyncio.IncompleteReadError:
        return None
    size, btype = struct.unpack(">I4s", hdr)
    if size == 1:
        try:
            ext = await reader.readexactly(8)
        except asyncio.IncompleteReadError:
            return None
        size = struct.unpack(">Q", ext)[0]
        body_len = size - 16
        if body_len < 0:
            return None
        try:
            body = await reader.readexactly(body_len) if body_len else b""
        except asyncio.IncompleteReadError:
            return None
        return btype, hdr + ext + body
    if size < 8:
        return None
    body_len = size - 8
    try:
        body = await reader.readexactly(body_len) if body_len else b""
    except asyncio.IncompleteReadError:
        return None
    return btype, hdr + body
