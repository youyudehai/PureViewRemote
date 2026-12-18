"""Read FFmpeg's local video-only FLV pipe, one encoded frame per tag.

AVC and Enhanced FLV HEVC carry the same decoder configuration records and
length-prefixed NAL units as MP4. Only the pipe framing differs. Native viewers
still receive the usual Annex-B access units from the UDP server.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from mp4_parser import MediaSample, StreamInitInfo, build_h264_codec_string, build_hevc_codec_string
from udp_proto import avcc_to_annexb_headers, hvcc_to_annexb_headers


def _config(description: bytes, hevc: bool) -> tuple[str, int]:
    if not description or description[0] != 1:
        raise ValueError("Invalid FLV decoder configuration")
    if hevc:
        headers, length_size = hvcc_to_annexb_headers(description)
        required = {32, 33, 34}  # VPS, SPS, PPS
        codec = build_hevc_codec_string(description)
    else:
        headers, length_size = avcc_to_annexb_headers(description)
        required = {7, 8}  # SPS, PPS
        codec = build_h264_codec_string(description)
    for nal in headers.split(b"\x00\x00\x00\x01"):
        if nal:
            nal_type = ((nal[0] >> 1) & 63) if hevc else (nal[0] & 31)
            required.discard(nal_type)
    if required or length_size not in (1, 2, 4):
        raise ValueError("Incomplete FLV parameter sets")
    return codec, length_size


def _check_sample(data: bytes, length_size: int) -> None:
    # The common Annex-B converter accepts truncated input. Reject malformed
    # tags here so the pipeline can switch containers instead of sending them.
    pos = 0
    while pos + length_size <= len(data):
        size = int.from_bytes(data[pos:pos + length_size], "big")
        if not size:
            raise ValueError("Empty FLV NAL unit")
        pos += length_size + size
    if not data or pos != len(data):
        raise ValueError("Truncated FLV access unit")


async def read_flv_samples(
    reader: asyncio.StreamReader, width: int, height: int,
) -> AsyncIterator[tuple[StreamInitInfo, MediaSample]]:
    """Yield complete samples without reading any part of the following frame."""
    header = await reader.readexactly(9)
    offset = int.from_bytes(header[5:], "big")
    if header[:5] != b"FLV\x01\x01" or not 9 <= offset <= 4096:
        raise ValueError("Expected video-only FLV")
    if offset > 9:
        await reader.readexactly(offset - 9)
    if await reader.readexactly(4) != bytes(4):
        raise ValueError("Invalid first FLV tag offset")

    info = None
    length_size = 0
    first = True
    while True:
        try:
            tag = await reader.readexactly(11)
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                raise
            return
        size = int.from_bytes(tag[1:4], "big")  # unsigned 24-bit, at most 16 MiB
        data = await reader.readexactly(size)
        previous = int.from_bytes(await reader.readexactly(4), "big")
        if previous != 11 + size or tag[8:] != bytes(3):
            raise ValueError("Invalid FLV tag boundary")
        if tag[0] == 18:  # AMF metadata
            continue
        if tag[0] != 9 or size < 5:
            raise ValueError("Invalid FLV video tag")
        dts = (tag[7] << 24) | int.from_bytes(tag[4:7], "big")
        frame_type = (data[0] >> 4) & 7
        hevc = bool(data[0] & 0x80)
        if hevc:
            if data[1:5] != b"hvc1":
                raise ValueError("Unsupported Enhanced FLV codec")
            packet_type = data[0] & 15
            if packet_type == 4:  # Enhanced FLV color metadata
                continue
        else:
            if (data[0] & 15) != 7:
                raise ValueError("Unsupported FLV codec")
            packet_type = data[1]

        if packet_type == 0:  # SequenceStart
            description = data[5:]
            codec, length_size = _config(description, hevc)
            info = StreamInitInfo("video", codec, "video/x-flv", description, width, height, 1000, b"")
            first = True
            continue
        if packet_type == 2:  # SequenceEnd
            return
        if info is None or hevc != info.codec.startswith("hvc1"):
            raise ValueError("FLV frame has no matching configuration")
        if frame_type not in (1, 2) or (first and frame_type != 1):
            raise ValueError("Expected FLV keyframe")
        if packet_type == 1:  # CodedFrames, signed composition time offset
            start = 8 if hevc else 5
            cts = int.from_bytes(data[start - 3:start], "big", signed=True)
        elif hevc and packet_type == 3:  # CodedFramesX, DTS == PTS
            start, cts = 5, 0
        else:
            raise ValueError("Unsupported FLV video packet")
        sample = data[start:]
        _check_sample(sample, length_size)
        first = False
        yield info, MediaSample(frame_type == 1, (dts + cts) * 1000, sample, b"")
