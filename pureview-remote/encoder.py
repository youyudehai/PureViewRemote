"""Hardware-accelerated NVENC zero-copy desktop capture & streaming pipeline."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
from typing import Awaitable, Callable

from config import VideoConfig
from monitors import MonitorInfo, detect_gpu_info, list_monitors
from mp4_parser import MediaSample, StreamInitInfo, parse_init_segment, parse_moof_mdat, read_mp4_box
from paths import get_ffmpeg_exe

log = logging.getLogger("pureview.encoder")

OnInitCallback = Callable[[StreamInitInfo, dict], Awaitable[None]]
OnFrameCallback = Callable[[MediaSample, int], Awaitable[None]]
OnErrorCallback = Callable[[str], Awaitable[None]]


class VideoEncoderPipeline:
    """Captures Windows desktop via DXGI Desktop Duplication (ddagrab) -> NVENC fMP4 stream."""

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
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._running = False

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

    def _build_command(self, backend: str, enc_name: str, mon: MonitorInfo) -> list[str]:
        cfg = self.config
        target_w = cfg.width if cfg.width > 0 else mon.width
        target_h = cfg.height if cfg.height > 0 else mon.height
        # Keep even dimensions required by H.264/HEVC/AV1
        target_w = max(320, target_w - (target_w % 2))
        target_h = max(240, target_h - (target_h % 2))
        need_scale = (target_w != mon.width) or (target_h != mon.height)
        is_nvenc = enc_name.endswith("_nvenc")
        use_444 = cfg.chroma == "444" and enc_name in ("h264_nvenc", "hevc_nvenc", "libx264")
        dm = "1" if cfg.draw_mouse else "0"

        cmd: list[str] = [
            self._ffmpeg,
            "-hide_banner",
            "-loglevel", "warning",
            "-fflags", "+nobuffer+genpts+flush_packets",
            "-flags", "+low_delay",
        ]

        if backend == "ddagrab":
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
                cmd += ["-profile:v", "rext" if use_444 else "main", "-tag:v", "hvc1"]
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

        cmd += [
            "-an",
            "-flush_packets", "1",
            "-f", "mp4",
            "-movflags", "+empty_moov+default_base_moof+frag_every_frame+skip_trailer",
            "pipe:1",
        ]
        return cmd

    async def start(self) -> None:
        if self._running:
            return
        self._stop_event.clear()
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="video-encoder")

    async def stop(self) -> None:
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
        self.init_info = None

    async def restart(self, new_config: VideoConfig | None = None) -> None:
        if new_config is not None:
            self.config = new_config.sanitize()
        was_running = self._running
        await self.stop()
        if was_running:
            await self.start()

    async def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
            except ProcessLookupError:
                pass

    async def _run_loop(self) -> None:
        """Runs FFmpeg with automatic ddagrab -> gdigrab fallback and crash recovery."""
        mon = self.get_monitor()
        self.active_monitor = mon
        # A cold capability probe launches several subprocesses. Keep controls responsive.
        enc_name, enc_label = await asyncio.to_thread(self._select_encoder)

        if self.config.capture_backend == "testsrc":
            backends = ["testsrc"]
        elif self.config.capture_backend == "gdigrab":
            backends = ["gdigrab"]
        elif self.config.capture_backend == "ddagrab":
            backends = ["ddagrab", "gdigrab"]
        else:
            backends = ["ddagrab", "gdigrab"]

        backend_idx = 0
        consecutive_failures = 0

        while not self._stop_event.is_set():
            backend = backends[min(backend_idx, len(backends) - 1)]
            cmd = self._build_command(backend, enc_name, mon)
            self.active_backend = backend
            self.active_encoder = enc_label
            log.info("Starting video pipeline [%s -> %s] %s", backend, enc_name, mon.name)

            stderr_lines: list[str] = []
            got_frame = False
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=16 * 1024 * 1024,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self._proc = proc

                async def _drain_stderr() -> None:
                    assert proc.stderr is not None
                    while True:
                        line = await proc.stderr.readline()
                        if not line:
                            break
                        text = line.decode(errors="ignore").strip()
                        if text:
                            stderr_lines.append(text)
                            if len(stderr_lines) > 25:
                                stderr_lines.pop(0)

                stderr_task = asyncio.create_task(_drain_stderr())

                assert proc.stdout is not None
                ftyp_raw: bytes | None = None
                moov_raw: bytes | None = None
                pending_moof: bytes | None = None
                init_sent = False

                while not self._stop_event.is_set():
                    box = await read_mp4_box(proc.stdout)
                    if box is None:
                        break
                    btype, raw = box

                    if btype == b"ftyp":
                        ftyp_raw = raw
                    elif btype == b"moov":
                        moov_raw = raw
                        if ftyp_raw is not None:
                            info = parse_init_segment(ftyp_raw, moov_raw)
                            self.init_info = info
                            init_sent = True
                            runtime_meta = {
                                "backend": backend,
                                "encoder": enc_label,
                                "monitor": mon.to_dict(),
                                "fps_target": self.config.fps,
                                "bitrate_mbps": self.config.bitrate_mbps,
                                "chroma": self.config.chroma,
                                "preset": self.config.preset,
                            }
                            await self.on_init(info, runtime_meta)
                    elif btype == b"moof":
                        pending_moof = raw
                    elif btype == b"mdat" and pending_moof is not None and init_sent and self.init_info is not None:
                        sample = parse_moof_mdat(pending_moof, raw, self.init_info.timescale)
                        pending_moof = None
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

                await stderr_task
                rc = await proc.wait()
                self._proc = None

                if self._stop_event.is_set():
                    break

                err_summary = " | ".join(stderr_lines[-3:]) if stderr_lines else f"exit code {rc}"
                log.warning("Video pipeline [%s] stopped (got_frame=%s): %s", backend, got_frame, err_summary)

                if not got_frame and backend_idx + 1 < len(backends):
                    backend_idx += 1
                    log.info("Falling back to capture backend: %s", backends[backend_idx])
                    continue

                # If NVENC failed without frames, try CPU x264 fallback
                if not got_frame and enc_name != "libx264":
                    enc_name, enc_label = "libx264", "H.264 x264 (CPU 回退)"
                    log.warning("NVENC failed; falling back to libx264")
                    continue

                consecutive_failures += 1
                if self.on_error:
                    await self.on_error(f"采集管线重启中 ({backend}): {err_summary}")
                await asyncio.sleep(min(3.0, 0.5 * consecutive_failures))
                # Re-enumerate monitors in case resolution or display mode changed (e.g. fullscreen game!)
                mon = self.get_monitor()
                self.active_monitor = mon
            except asyncio.CancelledError:
                await self._kill_proc()
                raise
            except Exception as exc:
                log.exception("Unexpected encoder loop error: %s", exc)
                await self._kill_proc()
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(1.0)
