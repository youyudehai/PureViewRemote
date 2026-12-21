"""Private, length-framed pipe between the local D3D11 helper and the UDP host.

Only a configured, packaged helper can be launched. No command-line or media
bytes from a client are passed directly to the process.
"""
from __future__ import annotations

import asyncio
import logging
import re
import struct
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path

from config import VideoConfig
from monitors import MonitorInfo
from mp4_parser import MediaSample, StreamInitInfo

_HEADER = struct.Struct("<4sIQI")
_MAX_FRAME = 16 * 1024 * 1024
_START_CODE = re.compile(rb"\x00\x00\x01")
_RATE_TIMEOUT = 1.2
_EXIT_TIMEOUT = 1.5
log = logging.getLogger("pureview.encoder")


def compatible(cfg: VideoConfig, enc_name: str, native_only: bool) -> bool:
    # HDR being enabled in Windows doesn't imply the viewer wants tone mapping.
    # The off path negotiates BGRA, the explicitly selected GPU path requires FP16.
    return (native_only and cfg.capture_backend in ("auto", "ddagrab")
            and cfg.hdr_mode in ("off", "sdr") and not cfg.draw_mouse
            and cfg.chroma == "420" and cfg.codec in ("h264", "hevc")
            and enc_name == cfg.codec + "_nvenc")


def command(helper: Path, cfg: VideoConfig, monitor: MonitorInfo,
            dimensions: tuple[int, int], *, white_nits: float) -> list[str]:
    # The desktop Office profile streams the original monitor. Mobile tiers
    # specify an explicit output size and retain their short recovery GOP.
    office = (cfg.codec == "hevc" and cfg.preset == "hq" and not cfg.width and not cfg.height
              and dimensions[0] * dimensions[1] >= 3200 * 1800)
    # Reduce periodic full-screen refreshes without changing the saved
    # configuration or delaying an explicit recovery IDR.
    seconds = 2 if office and cfg.gop_seconds == 1 else cfg.gop_seconds
    args = [str(helper), "--device", monitor.device, "--width", str(dimensions[0]),
            "--height", str(dimensions[1]), "--fps", str(cfg.fps), "--mbps", str(cfg.bitrate_mbps),
            "--codec", cfg.codec, "--preset", cfg.preset, "--gop", str(cfg.fps * seconds)]
    if office:
        args.append("--office")
    if cfg.hdr_mode == "sdr":
        # Milli-nits avoid locale-sensitive decimal parsing in the C++ helper.
        if not 40 <= white_nits <= 10_000:
            raise ValueError("Invalid reference white")
        args += ["--hdr-white", str(round(white_nits * 1000))]
    return args


def _has_headers(data: bytes, hevc: bool) -> bool:
    # Annex B parameter sets must precede the IDR for a fresh decoder.
    required = {32, 33, 34} if hevc else {7, 8}
    for match in _START_CODE.finditer(data):
        if match.end() >= len(data):
            return False
        byte = data[match.end()]
        kind = ((byte >> 1) & 0x3f) if hevc else (byte & 0x1f)
        if kind in ((19, 20) if hevc else (5,)):
            return not required
        required.discard(kind)
    return False


async def samples(reader: asyncio.StreamReader, codec: str, width: int,
                  height: int) -> AsyncIterator[tuple[StreamInitInfo, MediaSample]]:
    hevc = codec == "hevc"
    info = StreamInitInfo("video", "hvc1" if hevc else "avc1", "video/annexb",
                          b"", width, height, 1_000_000, b"")
    previous = -1
    while True:
        magic, length, pts, flags = _HEADER.unpack(await reader.readexactly(_HEADER.size))
        if (magic != b"PVN1" or not 4 < length <= _MAX_FRAME or pts <= previous
                or flags not in (0, 1) or (previous < 0 and not flags)):
            raise ValueError("Invalid NVENC frame envelope")
        data = await reader.readexactly(length)
        if not data.startswith((b"\0\0\1", b"\0\0\0\1")) or (flags and not _has_headers(data, hevc)):
            raise ValueError("Missing Annex B start code or random access headers")
        previous = pts
        yield info, MediaSample(bool(flags), pts, data, b"", annex_b=True)


async def _discard(stream: asyncio.StreamReader) -> None:
    try:
        while await stream.read(64 * 1024):
            pass
    except (OSError, RuntimeError):
        # The regular stderr logger or frame reader may still own this pipe.
        pass


async def terminate_worker(proc: asyncio.subprocess.Process | None) -> None:
    """Reap a replaced encoder without waiting forever on a paused video pipe."""
    if proc is None:
        return
    # asyncio can defer wait() until all pipes have disconnected. A retired
    # FFmpeg instance no longer has a frame consumer to resume a full pipe.
    drains = [asyncio.create_task(_discard(stream)) for stream in (proc.stdout, proc.stderr)
              if isinstance(stream, asyncio.StreamReader)]
    try:
        for stop in (proc.terminate, proc.kill):
            if proc.returncode is None:
                try:
                    stop()
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    log.warning("Cannot signal video worker: %s", exc)
            try:
                async with asyncio.timeout(_EXIT_TIMEOUT):
                    await proc.wait()
                return
            except (TimeoutError, OSError):
                pass
        log.warning("Video worker did not finish shutdown in time")
    finally:
        if drains:
            # An already-exited process can still have unread buffered output.
            _, pending = await asyncio.wait(drains, timeout=.05)
            for task in pending:
                task.cancel()
            await asyncio.gather(*drains, return_exceptions=True)


class NativeSession:
    """All operations run on the encoder's event loop, one rate request at a time."""

    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self._pending = None
        self.confirmed_mbps: int | None = None
        self.adaptive_failed = False
        self._last_request = -float("inf")
        self._reader = asyncio.create_task(self._read_status(), name="nvenc-status")

    @classmethod
    async def launch(cls, cmd: list[str]) -> NativeSession:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=_MAX_FRAME,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return cls(proc)

    @property
    def alive(self):
        return self.proc.returncode is None and not self._reader.done()

    async def _read_status(self):
        try:
            while line := await self.proc.stderr.readline():
                if self._pending is None:
                    continue
                wanted, done = self._pending
                if not done.done():
                    if line.strip() == wanted:
                        done.set_result(True)
                    elif line.strip() == wanted.replace(b"rate ", b"rate_failed ", 1):
                        done.set_result(False)
        finally:
            if self._pending is not None:
                _, done = self._pending
                if not done.done():
                    done.set_result(False)

    async def set_bitrate(self, mbps: int) -> bool:
        if self._pending or not self.alive or not 2 <= mbps <= 120:
            return False
        expected = f"rate {mbps}".encode("ascii")
        future = asyncio.get_running_loop().create_future()
        self._pending = (expected, future)
        try:
            async with asyncio.timeout(_RATE_TIMEOUT):
                self.proc.stdin.write(expected + b"\n")
                await self.proc.stdin.drain()
                if await future:
                    self.confirmed_mbps = mbps
                    return True
                return False
        except (OSError, RuntimeError, TimeoutError):
            return False
        finally:
            self._pending = None

    def request_idr(self) -> bool:
        now = time.monotonic()
        if not self.alive or now - self._last_request < 0.5:
            return False
        try:
            self.proc.stdin.write(b"idr\n")
        except (RuntimeError, OSError):
            return False
        self._last_request = now
        return True

    async def close(self):
        self._reader.cancel()
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except (OSError, RuntimeError):
                pass
        await asyncio.gather(self._reader, return_exceptions=True)
        await terminate_worker(self.proc)
