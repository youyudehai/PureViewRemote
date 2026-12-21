"""Hardware-accelerated NVENC zero-copy desktop capture & streaming pipeline."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Awaitable, Callable

import native_encode
from config import VideoConfig
from display_hdr import HdrInfo, get_hdr_info
from flv_parser import read_flv_samples
from hdr_software import software_hdr_args
from monitors import MonitorInfo, detect_gpu_info, list_monitors
from mp4_parser import MediaSample, StreamInitInfo, parse_init_segment, parse_moof_mdat, read_mp4_box
from paths import get_ffmpeg_exe, get_hdr_helper, get_nvenc_helper

log = logging.getLogger("pureview.encoder")
_HDR_STARTUP_TIMEOUT = 8.0
_FLV_TIMEOUT = 8.0
_NATIVE_TIMEOUT = 3.0
_WARM_TIMEOUT = 2.0

OnInitCallback = Callable[[StreamInitInfo, dict], Awaitable[None]]
OnFrameCallback = Callable[[MediaSample, int], Awaitable[None]]
OnErrorCallback = Callable[[str], Awaitable[None]]


@dataclass
class _Handoff:
    old: asyncio.subprocess.Process
    new: asyncio.subprocess.Process
    config: VideoConfig
    first: tuple[StreamInitInfo, MediaSample]
    remaining: AsyncIterator[tuple[StreamInitInfo, MediaSample]]
    accepted: asyncio.Future


def _compatible_rate_stream(old: StreamInitInfo, new: StreamInitInfo) -> bool:
    if bool(old.init_segment) != bool(new.init_segment) or old.mime_type != new.mime_type:
        return False
    if old.codec == new.codec:
        return True
    # A bitrate change can raise the AVC/HEVC level without changing the
    # profile. Native FLV parsing validates fresh parameter sets and the
    # receiver gets them with a new generation and keyframe. Keep the browser
    # container's stricter codec check.
    if old.mime_type != "video/x-flv" or old.init_segment:
        return False
    for tag, level_index in (("avc1.", 3), ("hvc1.", 12)):
        if old.codec.startswith(tag) and new.codec.startswith(tag):
            # avcC and hvcC carry the profile, tier and compatibility flags
            # before level_idc. Those fields must remain identical.
            return (min(len(old.description), len(new.description)) > level_index
                    and old.description[:level_index] == new.description[:level_index])
    return False


async def _read_mp4_samples(reader: asyncio.StreamReader) -> AsyncIterator[tuple[StreamInitInfo, MediaSample]]:
    ftyp_raw = None
    info = None
    pending_moof = None
    while (box := await read_mp4_box(reader)) is not None:
        btype, raw = box
        if btype == b"ftyp":
            ftyp_raw = raw
        elif btype == b"moov" and ftyp_raw is not None:
            info = parse_init_segment(ftyp_raw, raw)
        elif btype == b"moof":
            pending_moof = raw
        elif btype == b"mdat" and pending_moof is not None and info is not None:
            sample = parse_moof_mdat(pending_moof, raw, info.timescale)
            pending_moof = None
            if sample.sample_data:
                yield info, sample


class VideoEncoderPipeline:
    """Capture and encode once for native and web viewers."""

    def __init__(
        self,
        config: VideoConfig,
        on_init: OnInitCallback,
        on_frame: OnFrameCallback,
        on_error: OnErrorCallback | None = None,
    ) -> None:
        self.config = config.sanitize()
        self.on_init = on_init
        self.on_frame = on_frame
        self.on_error = on_error

        self._ffmpeg = get_ffmpeg_exe()
        self._proc: asyncio.subprocess.Process | None = None
        self._capture_proc: asyncio.subprocess.Process | None = None
        self._hdr_info = HdrInfo()
        self._hdr_device: str | None = None
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._running = False
        self.native_only = False
        self._flv_failed = False
        self._native: native_encode.NativeSession | None = None
        self._native_failed = False
        self._handoff: _Handoff | None = None
        self._retiring: asyncio.Task | None = None
        self._active_codec = ""
        self._warm_retry_after = 0.0
        self._session_id = 0

        self.init_info: StreamInitInfo | None = None
        self.active_backend: str = ""
        self.active_encoder: str = ""
        self.active_monitor: MonitorInfo | None = None
        self.frame_count: int = 0
        self.bytes_sent: int = 0
        self._last_fps_time: float = time.perf_counter()
        self._last_fps_frames: int = 0
        self.measured_fps: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def hot_bitrate(self) -> bool:
        return (self._native is not None and self._native.alive
                and self.active_backend in ("nvenc_d3d11", "hdr_gpu"))

    def request_idr(self) -> bool:
        return self.hot_bitrate and self._native.request_idr()

    @property
    def live_bitrate(self) -> int:
        if self.hot_bitrate and self._native.confirmed_mbps is not None:
            return self._native.confirmed_mbps
        return self.config.bitrate_mbps

    async def set_temporary_rate(self, mbps: int) -> bool:
        """Change only this worker. No config write, encoder restart or forced IDR."""
        session = self._native
        if not self.hot_bitrate or (session.adaptive_failed and mbps != self.config.bitrate_mbps):
            return False
        if self.live_bitrate == mbps:
            return True
        applied = await session.set_bitrate(mbps)
        if session is not self._native or not self.hot_bitrate:
            return False
        if not applied:
            # Even a timed-out command could have reached the driver. Make one
            # bounded attempt to restore the profile and stop probing this worker.
            session.adaptive_failed = True
            await session.set_bitrate(self.config.bitrate_mbps)
            log.warning("Native bitrate feedback disabled until the next stream")
        return applied

    def get_monitor(self) -> MonitorInfo:
        monitors = list_monitors()
        idx = self.config.monitor_index
        if idx >= len(monitors):
            idx = 0
        return monitors[idx]

    def _select_encoder(self) -> tuple[str, str]:
        """Return (ffmpeg_encoder_name, label) with automatic CPU fallback if no NVENC."""
        gpu = detect_gpu_info()
        nvenc = gpu.get("nvenc", {})
        want = self.config.codec
        if want == "av1" and nvenc.get("av1"):
            return "av1_nvenc", "AV1 NVENC (RTX 硬编)"
        if want == "hevc" and nvenc.get("hevc"):
            return "hevc_nvenc", "HEVC NVENC (RTX 硬编)"
        if want == "h264" and nvenc.get("h264"):
            return "h264_nvenc", "H.264 NVENC (RTX 硬编)"
        # Fallback if requested NVENC codec unavailable
        if nvenc.get("h264"):
            return "h264_nvenc", "H.264 NVENC (RTX 硬编)"
        return "libx264", "H.264 x264 (CPU 软编)"

    def _dimensions(self, mon: MonitorInfo) -> tuple[int, int]:
        w, h = self.config.width or mon.width, self.config.height or mon.height
        return max(320, w - w % 2), max(240, h - h % 2)

    def _backends(self) -> list[str]:
        if self.config.capture_backend == "testsrc":
            return ["testsrc"]
        choices = ["gdigrab"] if self.config.capture_backend == "gdigrab" else ["ddagrab", "gdigrab"]
        # Only a viewer action starts conversion. Never silently enable the CPU path.
        if self.config.hdr_mode == "sdr" and get_hdr_helper().is_file():
            choices.insert(0, "hdr_gpu")
        elif self.config.hdr_mode == "software":
            choices.insert(0, "hdr_software")
        return choices

    def _capture_command(self, enc_name: str, mon: MonitorInfo) -> list[str]:
        w, h = self._dimensions(mon)
        chroma = "420" if enc_name == "av1_nvenc" else self.config.chroma
        return [
            str(get_hdr_helper()), "--capture", mon.device, str(w), str(h), str(self.config.fps),
            chroma, f"{self._hdr_info.sdr_white_nits:.3f}", "1" if self.config.draw_mouse else "0",
        ]

    def _use_flv(self, enc_name: str) -> bool:
        return (self.native_only and not self._flv_failed and self.config.codec != "av1"
                and enc_name in ("h264_nvenc", "hevc_nvenc", "libx264", "libx265"))

    def _build_command(self, backend: str, enc_name: str, mon: MonitorInfo,
                       *, rate_override: int | None = None) -> list[str]:
        cfg = self.config if rate_override is None else replace(self.config, bitrate_mbps=rate_override)
        target_w, target_h = self._dimensions(mon)
        need_scale = (target_w != mon.width) or (target_h != mon.height)
        is_nvenc = enc_name.endswith("_nvenc")
        use_flv = self._use_flv(enc_name)
        use_444 = cfg.chroma == "444" and enc_name in ("h264_nvenc", "hevc_nvenc", "libx264")
        dm = "1" if cfg.draw_mouse else "0"

        cmd: list[str] = [
            self._ffmpeg,
            "-hide_banner",
            "-loglevel", "warning",
            "-fflags", "+nobuffer+genpts+flush_packets",
            "-flags", "+low_delay",
        ]

        if backend == "hdr_gpu":
            cmd += [
                "-f", "rawvideo", "-pix_fmt", "yuv444p" if use_444 else "yuv420p",
                "-video_size", f"{target_w}x{target_h}", "-framerate", str(cfg.fps),
                "-probesize", "32", "-analyzeduration", "0", "-i", "pipe:0",
                "-vf", "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            ]
        elif backend == "hdr_software":
            cmd += ["-init_hw_device", "d3d11va=d3d", "-filter_hw_device", "d3d"]
            source = (
                f"ddagrab=output_idx={mon.index}:framerate={cfg.fps}:draw_mouse={dm}:dup_frames=1"
                ":output_fmt=16bit:allow_fallback=0,hwdownload,format=rgbaf16le"
            )
            cmd += software_hdr_args(source, target_w, target_h, use_444, self._hdr_info.sdr_white_nits)
        elif backend == "ddagrab":
            cmd += ["-init_hw_device", "d3d11va=d3d", "-filter_hw_device", "d3d"]
            fchain = [f"ddagrab=output_idx={mon.index}:framerate={cfg.fps}:draw_mouse={dm}:dup_frames=1"]
            if need_scale:
                fchain.append(f"hwdownload,format=bgra,scale={target_w}:{target_h}:flags=fast_bilinear")
                if not is_nvenc:
                    fchain.append("format=yuv444p" if use_444 else "format=yuv420p")
            elif not is_nvenc:
                pix = "yuv444p" if use_444 else "yuv420p"
                fchain.append(f"hwdownload,format=bgra,format={pix}")
            # Else (native resolution + NVENC, both 4:2:0 and 4:4:4):
            # 100% zero-copy D3D11 VRAM surface straight into NVENC!
            cmd += ["-filter_complex", ",".join(fchain)]
        elif backend == "gdigrab":
            cmd += [
                "-f", "gdigrab",
                "-framerate", str(cfg.fps),
                "-draw_mouse", dm,
                "-offset_x", str(mon.x),
                "-offset_y", str(mon.y),
                "-video_size", f"{mon.width}x{mon.height}",
                "-i", "desktop",
            ]
            vf: list[str] = []
            if need_scale:
                vf.append(f"scale={target_w}:{target_h}:flags=lanczos")
            if not is_nvenc:
                vf.append("format=yuv444p" if use_444 else "format=yuv420p")
            elif use_444:
                vf.append("format=bgra")
            else:
                vf.append("format=nv12")
            if vf:
                cmd += ["-vf", ",".join(vf)]
        elif backend == "testsrc":
            # Synthetic native-resolution test source for sandbox / offline end-to-end tests
            cmd += [
                "-re",
                "-f", "lavfi",
                "-i", f"testsrc2=s={target_w}x{target_h}:r={cfg.fps}",
            ]
            if use_444:
                cmd += ["-vf", "format=yuv444p"]
            else:
                cmd += ["-vf", "format=yuv420p"]
        else:
            raise ValueError(f"Unknown capture backend: {backend}")

        # Encoder parameters tuned for ultra-low-latency tight-CBR streaming (prevents keyframe TCP spikes)
        gop = max(cfg.fps, cfg.fps * cfg.gop_seconds)
        bitrate_k = cfg.bitrate_mbps * 1000
        bufsize_k = max(500, bitrate_k // 10)  # 100ms tight VBV buffer for silky even pacing

        if backend in ("hdr_gpu", "hdr_software"):
            cmd += ["-color_primaries", "bt709", "-color_trc", "bt709",
                    "-colorspace", "bt709", "-color_range", "tv"]
        cmd += ["-c:v", enc_name]
        if is_nvenc:
            preset_map = {"ull": ("p1", "ull"), "balanced": ("p3", "ull"), "hq": ("p5", "ll")}
            nv_preset, nv_tune = preset_map.get(cfg.preset, ("p1", "ull"))
            cmd += [
                "-preset", nv_preset,
                "-tune", nv_tune,
                "-delay", "0",
                "-rc-lookahead", "0",
                "-zerolatency", "1",
                "-bf", "0",
                "-rc", "cbr",
                "-b:v", f"{bitrate_k}k",
                "-maxrate", f"{bitrate_k}k",
                "-bufsize", f"{bufsize_k}k",
                "-ldkfs", "3",
                "-g", str(gop),
                "-forced-idr", "1",
            ]
            if enc_name == "h264_nvenc":
                cmd += ["-profile:v", "high444p" if use_444 else "high"]
            elif enc_name == "hevc_nvenc":
                cmd += ["-profile:v", "rext" if use_444 else "main"]
                if not use_flv:
                    cmd += ["-tag:v", "hvc1"]
        else:
            cmd += [
                "-preset", "ultrafast",
                "-tune", "zerolatency",
                "-bf", "0",
                "-b:v", f"{bitrate_k}k",
                "-maxrate", f"{bitrate_k}k",
                "-bufsize", f"{bufsize_k}k",
                "-g", str(gop),
            ]
            if use_444:
                cmd += ["-profile:v", "high444"]

        cmd += ["-an", "-flush_packets", "1"]
        if use_flv:
            # With fMP4, FFmpeg closes the fragment when the NEXT packet arrives.
            # FLV can write each complete H.264/HEVC frame immediately.
            cmd += ["-f", "flv", "-flvflags", "no_duration_filesize", "pipe:1"]
        else:
            cmd += ["-f", "mp4", "-movflags",
                    "+empty_moov+default_base_moof+frag_every_frame+skip_trailer", "pipe:1"]
        return cmd

    async def start(self) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="video-encoder")

    async def stop(self) -> None:
        """End the viewing session. A later connection must probe its own display."""
        self._session_id += 1
        await self._stop_stream()
        self.native_only = False
        self._flv_failed = False
        self._native_failed = False
        self._warm_retry_after = 0.0
        self._hdr_device = None
        self._hdr_info = HdrInfo()
        self.config.hdr_mode = "off"

    async def _stop_stream(self) -> None:
        self._running = False
        self._stop_event.set()
        await self._kill_proc()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._retiring is not None:
            await self._retiring
            self._retiring = None
        self.init_info = None
        self.active_backend = ""
        self.active_encoder = ""

    async def restart(self, new_config: VideoConfig | None = None) -> None:
        was_running = self._running
        session_id = self._session_id
        if was_running and new_config is not None:
            new_config = new_config.sanitize()
            bitrate = new_config.bitrate_mbps
            if (bitrate != self.config.bitrate_mbps and
                    replace(self.config, bitrate_mbps=bitrate, auto_bitrate=new_config.auto_bitrate) == new_config):
                if self.hot_bitrate:
                    session = self._native
                    applied = await session.set_bitrate(bitrate)
                    if session_id != self._session_id:
                        return
                    if applied and self._native is session and session.alive:
                        self.config = new_config
                        return
                    # Never advertise a change that wasn't acknowledged by the driver.
                    self._native_failed = True
                elif await self._warm_switch(new_config):
                    return
        if session_id != self._session_id:
            return
        await self._stop_stream()
        if session_id != self._session_id:
            return
        if new_config is not None:
            new_config = new_config.sanitize()
            # Re-read reference white on explicit activation. Keep the probe
            # through bitrate, codec and resolution changes in this session.
            if new_config.hdr_mode != "off" and new_config.hdr_mode != self.config.hdr_mode:
                self._hdr_device = None
            if (new_config.hdr_mode != self.config.hdr_mode or
                    new_config.monitor_index != self.config.monitor_index):
                # FP16 and BGRA use different duplication interfaces. Failure of
                # either one must not disable the other or another display.
                self._native_failed = False
            self.config = new_config
        if was_running:
            await self.start()

    async def _warm_switch(self, cfg: VideoConfig) -> bool:
        """Start one compatible replacement while the previous FFmpeg still streams.

        Only for a rate-only edit. No copying of capture handles or sharing
        stderr readers between processes. The stream owner commits at a frame
        boundary, after independently verifying the new init and key frame.
        """
        if self._retiring is not None:
            # Retirement has its own bounded shutdown. A cold restart would
            # wait for the very same worker, but stop the current live stream
            # first. Keep it serving frames while the old GPU session drains.
            await asyncio.shield(self._retiring)
            self._retiring = None
        old, monitor = self._proc, self.active_monitor
        if (not old or old.returncode is not None or monitor is None or not self.init_info
                or self.active_backend not in ("ddagrab", "gdigrab", "testsrc")
                or not self._active_codec or self._handoff is not None
                or time.monotonic() < self._warm_retry_after):
            return False

        candidate = ticket = None
        try:
            cmd = self._build_command(self.active_backend, self._active_codec, monitor,
                                      rate_override=cfg.bitrate_mbps)
            async with asyncio.timeout(_WARM_TIMEOUT):
                candidate = await asyncio.create_subprocess_exec(
                    *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                dims = self._dimensions(monitor)
                source = (read_flv_samples(candidate.stdout, *dims) if self._use_flv(self._active_codec)
                          else _read_mp4_samples(candidate.stdout))
                first = await anext(source)
                info, sample = first
                if (not sample.is_keyframe or not sample.sample_data or (info.width, info.height) != dims
                        or self._proc is not old or self.init_info is None
                        or not _compatible_rate_stream(self.init_info, info)):
                    raise ValueError("Replacement stream did not start on a compatible keyframe")
                ticket = _Handoff(old, candidate, cfg, first, source, asyncio.get_running_loop().create_future())
                self._handoff = ticket
                async with asyncio.timeout(0.25):
                    await ticket.accepted
                return True
        except Exception as exc:
            self._warm_retry_after = time.monotonic() + 60
            log.warning("Cannot overlap FFmpeg rate change (%s), using regular restart", type(exc).__name__)
            return False
        finally:
            # The stream owner sets self._proc and resolves the ticket atomically.
            if ticket is self._handoff:
                self._handoff = None
            if candidate is not None and self._proc is not candidate:
                await self._terminate(candidate)

    _terminate = staticmethod(native_encode.terminate_worker)

    async def _kill_proc(self) -> None:
        encoder, capture = self._proc, self._capture_proc
        self._proc = self._capture_proc = None
        await asyncio.gather(self._terminate(encoder), self._terminate(capture))

    async def _spawn(self, cmd: list[str], capture_cmd: list[str] | None):
        # A bounded OS pipe keeps full video frames out of Python. Close both
        # parent descriptors even on startup failure, so FFmpeg sees EOF.
        read_fd, write_fd = os.pipe() if capture_cmd else (None, None)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            if capture_cmd:
                self._capture_proc = await asyncio.create_subprocess_exec(
                    *capture_cmd, stdout=write_fd, stderr=asyncio.subprocess.PIPE, creationflags=flags,
                )
            self._proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=read_fd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024, creationflags=flags,
            )
            return self._proc
        finally:
            for fd in (read_fd, write_fd):
                if fd is not None:
                    os.close(fd)

    async def _read_hdr(self, mon: MonitorInfo) -> None:
        """Probe once per selected display, independently of the conversion switch."""
        if self.config.capture_backend == "testsrc" or not mon.device:
            self._hdr_device = None
            self._hdr_info = HdrInfo()
        elif self._hdr_device != mon.device:
            try:
                self._hdr_info = await asyncio.to_thread(get_hdr_info, mon.device)
                if not 40 <= self._hdr_info.sdr_white_nits <= 10_000:
                    self._hdr_info = HdrInfo(enabled=self._hdr_info.enabled)
            except Exception:
                # A missing Windows display API must not block normal capture.
                log.warning("Could not query display HDR state", exc_info=True)
                self._hdr_info = HdrInfo()
            self._hdr_device = mon.device

    async def _publish_init(self, info: StreamInitInfo, backend: str, enc_label: str, mon: MonitorInfo) -> None:
        self.init_info = info
        self.active_backend = backend
        self.active_encoder = enc_label
        fallback = self.config.hdr_mode != "off" and not backend.startswith("hdr_")
        if fallback:
            # Don't retry a failed conversion on unrelated settings changes.
            self.config.hdr_mode = "off"
        await self.on_init(info, {
            "backend": backend,
            "hdr_fallback": fallback,
            "hdr_detected": self._hdr_info.enabled,
            "hdr_white_nits": float(self._hdr_info.sdr_white_nits),
            "encoder": enc_label,
            "native_nvenc": self._native is not None,
            "hot_bitrate": self.hot_bitrate,
            "monitor": mon.to_dict(),
            "fps_target": self.config.fps,
            "bitrate_mbps": self.config.bitrate_mbps,
            "chroma": self.config.chroma,
            "preset": self.config.preset,
        })

    async def _run_loop(self) -> None:
        """Try the native GPU path before the equivalent FFmpeg fallback chain."""
        mon = self.get_monitor()
        self.active_monitor = mon
        # A cold capability probe launches several subprocesses. Keep controls responsive.
        (enc_name, enc_label), _ = await asyncio.gather(
            asyncio.to_thread(self._select_encoder), self._read_hdr(mon),
        )
        backends = self._backends()
        backend_idx = 0
        consecutive_failures = 0

        while not self._stop_event.is_set():
            backend = backends[min(backend_idx, len(backends) - 1)]
            helper = get_nvenc_helper()
            direct = (not self._native_failed and backend_idx == 0 and bool(mon.device)
                      and native_encode.compatible(self.config, enc_name, self.native_only)
                      and helper.is_file())
            if direct:
                # Keep hdr_gpu on the wire so older viewers also identify the
                # actual conversion. Only a valid first IDR publishes success.
                backend = "hdr_gpu" if self.config.hdr_mode == "sdr" else "nvenc_d3d11"
            self.init_info = None
            self.active_backend = ""
            self.active_encoder = ""
            use_flv = not direct and self._use_flv(enc_name)
            self._active_codec = enc_name
            log.info("Starting video pipeline [%s -> %s -> %s] %s", backend, enc_name,
                     "Annex B" if direct else "FLV" if use_flv else "fMP4", mon.name)

            stderr_lines: list[str] = []
            got_frame = False
            tasks = []
            try:
                async def drain(stream) -> None:
                    while line := await stream.readline():
                        text = line.decode(errors="ignore").strip()
                        if text:
                            stderr_lines.append(text)
                            if len(stderr_lines) > 25:
                                stderr_lines.pop(0)

                if direct:
                    cmd = native_encode.command(helper, self.config, mon, self._dimensions(mon),
                                                white_nits=self._hdr_info.sdr_white_nits)
                    self._native = await native_encode.NativeSession.launch(cmd)
                    proc = self._native.proc
                    samples = native_encode.samples(proc.stdout, self.config.codec, *self._dimensions(mon))
                else:
                    cmd = self._build_command(backend, enc_name, mon)
                    capture_cmd = self._capture_command(enc_name, mon) if backend == "hdr_gpu" else None
                    proc = await self._spawn(cmd, capture_cmd)
                    tasks.append(asyncio.create_task(drain(proc.stderr)))
                    if self._capture_proc:
                        tasks.append(asyncio.create_task(drain(self._capture_proc.stderr)))
                    samples = (read_flv_samples(proc.stdout, *self._dimensions(mon)) if use_flv
                               else _read_mp4_samples(proc.stdout))

                while not self._stop_event.is_set():
                    # Bound the time to a complete sample, including init and
                    # metadata. A hung native muxer must also fall back.
                    ticket = self._handoff
                    if (ticket and ticket.old is proc and not ticket.accepted.done()
                            and ticket.new.returncode is None):
                        # Swap ownership without awaiting termination of the old
                        # producer or allowing a late frame from it to escape.
                        self._handoff = None
                        self._retiring = asyncio.create_task(self._terminate(proc), name="retire-ffmpeg")
                        self._proc = proc = ticket.new
                        self.config = ticket.config
                        samples, item = ticket.remaining, ticket.first
                        tasks = [task for task in tasks if not task.done()]
                        tasks.append(asyncio.create_task(drain(proc.stderr)))
                        ticket.accepted.set_result(True)
                    elif direct:
                        async with asyncio.timeout(_NATIVE_TIMEOUT):
                            item = await anext(samples)
                    elif use_flv or (not got_frame and backend.startswith("hdr_")):
                        async with asyncio.timeout(_FLV_TIMEOUT if use_flv else _HDR_STARTUP_TIMEOUT):
                            item = await anext(samples, None)
                    else:
                        item = await anext(samples, None)
                    if item is None:
                        if use_flv:
                            raise EOFError("FLV pipe ended")
                        break
                    info, sample = item
                    # Headers alone do not prove capture succeeded.
                    if self.init_info is not info:
                        await self._publish_init(info, backend, enc_label, mon)
                    got_frame = True
                    consecutive_failures = 0
                    self.frame_count += 1
                    self.bytes_sent += len(sample.sample_data)

                    now = time.perf_counter()
                    dt = now - self._last_fps_time
                    if dt >= 1.0:
                        self.measured_fps = round((self.frame_count - self._last_fps_frames) / dt, 1)
                        self._last_fps_time = now
                        self._last_fps_frames = self.frame_count

                    capture_ts_ms = int(time.time() * 1000) & 0xFFFFFFFF
                    await self.on_frame(sample, capture_ts_ms)

                # An EOF on the media pipe does not guarantee process exit.
                await self._kill_proc()
                rc = proc.returncode

                if self._stop_event.is_set():
                    break

                err_summary = " | ".join(stderr_lines[-4:]) if stderr_lines else f"exit code {rc}"
                log.warning("Video pipeline [%s] stopped (got_frame=%s): %s", backend, got_frame, err_summary)

                if not got_frame and backend_idx + 1 < len(backends):
                    backend_idx += 1
                    log.info("Falling back to capture backend: %s", backends[backend_idx])
                    continue

                # If NVENC failed without frames, try CPU x264 fallback
                if not got_frame and enc_name != "libx264":
                    enc_name, enc_label = "libx264", "H.264 x264 (CPU 回退)"
                    backend_idx = 0
                    log.warning("NVENC failed; falling back to libx264")
                    continue

                consecutive_failures += 1
                if self.on_error:
                    await self.on_error(f"采集管线重启中 ({backend}): {err_summary}")
                await asyncio.sleep(min(3.0, 0.5 * consecutive_failures))
                # Re-enumerate monitors in case resolution or display mode changed (e.g. fullscreen game!)
                mon = self.get_monitor()
                self.active_monitor = mon
                await self._read_hdr(mon)
                backends = self._backends()
                backend_idx = 0
            except asyncio.CancelledError:
                await self._kill_proc()
                raise
            except Exception as exc:
                await self._kill_proc()
                if self._stop_event.is_set():
                    break
                if direct:
                    self._native_failed = True
                    log.warning("D3D11/NVENC unavailable (%s). Falling back to FFmpeg.", type(exc).__name__)
                    continue
                if use_flv:
                    # Try this same capture backend, colors and encoder with
                    # the original mux before considering any other change.
                    self._flv_failed = True
                    log.warning("Native FLV pipe failed (%r); retrying fMP4: %s",
                                exc, " | ".join(stderr_lines[-3:]))
                    continue
                log.exception("Unexpected encoder loop error: %s", exc)
                if not got_frame and backend_idx + 1 < len(backends):
                    backend_idx += 1
                    continue
                await asyncio.sleep(1.0)
            finally:
                if self._native is not None:
                    native, self._native = self._native, None
                    await native.close()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
