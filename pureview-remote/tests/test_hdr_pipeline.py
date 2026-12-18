"""Exercise color pipeline selection, FFmpeg tags, raw pipes and fallback offline."""
import asyncio
import io
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import av

import encoder
from config import AppConfig, VideoConfig
from display_hdr import HdrInfo
from monitors import MonitorInfo
from paths import get_hdr_helper

MON = MonitorInfo(1, r"\\.\DISPLAY2", "Synthetic", -1280, 0, 1280, 720, 60, False)


def pipeline(**kwargs):
    return encoder.VideoEncoderPipeline(VideoConfig(**kwargs), AsyncMock(), AsyncMock())


class HdrSettingsTests(unittest.TestCase):
    def test_hdr_is_off_by_default_and_session_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = AppConfig.load(path)
            self.assertEqual(cfg.video.hdr_mode, "off")
            for setting in ("sdr", "software", "off", "invalid"):
                cfg.video.hdr_mode = setting
                cfg.save(path)
                actual = AppConfig.load(path).video.hdr_mode
                self.assertEqual(actual, "off")

    def test_detected_hdr_does_not_enable_conversion(self):
        p = pipeline()
        self.assertEqual(p._backends(), ["ddagrab", "gdigrab"])
        cmd = p._build_command("ddagrab", "hevc_nvenc", MON)
        self.assertNotIn("hwdownload", " ".join(cmd))
        self.assertNotIn("-color_trc", cmd)
        with patch.object(encoder, "get_hdr_info", return_value=HdrInfo(True, 200)) as probe:
            asyncio.run(p._read_hdr(MON))
            probe.assert_called_once_with(MON.device)
        self.assertTrue(p._hdr_info.enabled)
        self.assertEqual(p._backends(), ["ddagrab", "gdigrab"])
        p.config.capture_backend = "testsrc"
        p.config.hdr_mode = "sdr"
        self.assertEqual(p._backends(), ["testsrc"])
        with patch.object(encoder, "get_hdr_info") as probe:
            asyncio.run(p._read_hdr(MON))
            probe.assert_not_called()
        self.assertFalse(p._hdr_info.enabled)

    def test_gpu_uses_the_selected_display_white_level_and_even_output_size(self):
        p = pipeline(hdr_mode="sdr", width=963, height=541, fps=30, chroma="444", draw_mouse=True)
        p._hdr_info = HdrInfo(True, 180)
        with patch.object(encoder, "get_hdr_helper", return_value=Path(__file__)):
            self.assertEqual(p._backends(), ["hdr_gpu", "ddagrab", "gdigrab"])
            self.assertEqual(p._capture_command("hevc_nvenc", MON)[1:],
                             ["--capture", MON.device, "962", "540", "30", "444", "180.000", "1"])
        for codec, pix in (("hevc_nvenc", "yuv444p"), ("av1_nvenc", "yuv420p"), ("libx264", "yuv444p")):
            cmd = p._build_command("hdr_gpu", codec, MON)
            self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], pix)
            self.assertEqual(cmd[cmd.index("-video_size") + 1], "962x540")
            self.assertEqual(cmd[cmd.index("-colorspace") + 1], "bt709")
            self.assertEqual(cmd[cmd.index("-color_range") + 1], "tv")

    def test_cpu_conversion_needs_explicit_selection_and_half_float_input(self):
        p = pipeline(hdr_mode="sdr")
        with patch.object(encoder, "get_hdr_helper", return_value=Path("missing-helper")):
            self.assertEqual(p._backends(), ["ddagrab", "gdigrab"])
            p.config.hdr_mode = "software"
            self.assertEqual(p._backends(), ["hdr_software", "ddagrab", "gdigrab"])
        cmd = p._build_command("hdr_software", "h264_nvenc", MON)
        source = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("output_idx=1", source)
        self.assertIn("output_fmt=16bit:allow_fallback=0,hwdownload,format=rgbaf16le", source)


class HdrPipeTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_probe_per_display_and_session_with_explicit_refresh(self):
        p = pipeline(width=320, height=240, fps=30)
        other = replace(MON, index=0, device=r"\\.\DISPLAY1")
        monitors = [other, MON]
        p.get_monitor = lambda: monitors[p.config.monitor_index]
        p._select_encoder = lambda: ("libx264", "x264")
        # Exercise the real restart and init callbacks with synthetic pixels.
        build = p._build_command
        p._build_command = lambda _, name, mon: build("testsrc", name, mon)
        inits = asyncio.Queue()
        p.on_init = AsyncMock(side_effect=lambda _, meta: inits.put_nowait(meta))
        event_thread = threading.get_ident()
        calls = []

        def detect(device):
            calls.append((device, threading.get_ident()))
            return HdrInfo(device == MON.device, 160 + 10 * len(calls))

        with patch.object(encoder, "get_hdr_info", side_effect=detect):
            try:
                async with asyncio.timeout(20):
                    await p.start()
                    first = await inits.get()
                    self.assertFalse(first["hdr_detected"])
                    await p.restart(replace(p.config, monitor_index=1))
                    meta = await inits.get()
                    self.assertTrue(meta["hdr_detected"])
                    self.assertEqual(meta["hdr_white_nits"], 180.0)
                    self.assertIsInstance(meta["hdr_white_nits"], float)
                    self.assertEqual(meta["backend"], "ddagrab")
                    self.assertFalse(meta["hdr_fallback"])
                    await p.restart(replace(p.config, bitrate_mbps=7))
                    self.assertEqual((await inits.get())["hdr_white_nits"], 180.0)
                    await p.restart(replace(p.config, hdr_mode="software"))
                    enabled = await inits.get()
                    self.assertEqual(enabled["hdr_white_nits"], 190.0)
                    self.assertEqual(enabled["backend"], "hdr_software")
                    await p.stop()
                    self.assertEqual(p.config.hdr_mode, "off")
                    await p.start()
                    again = await inits.get()
                    self.assertEqual(again["hdr_white_nits"], 200.0)
                    self.assertEqual(again["backend"], "ddagrab")
            finally:
                await p.stop()
        self.assertEqual([d for d, _ in calls], [other.device, MON.device, MON.device, MON.device])
        self.assertTrue(all(t != event_thread for _, t in calls))

    async def test_display_probe_failure_keeps_default_capture(self):
        p = pipeline()
        with patch.object(encoder, "get_hdr_info", side_effect=OSError), self.assertLogs(encoder.log, "WARNING"):
            await p._read_hdr(MON)
        self.assertFalse(p._hdr_info.enabled)
        self.assertEqual(p._backends(), ["ddagrab", "gdigrab"])

    async def _decode(self, child, size):
        p = pipeline(width=320, height=240, fps=30, bitrate_mbps=2)
        cmd = p._build_command("hdr_gpu", "libx264", MON)
        cmd[cmd.index("-video_size") + 1] = size
        try:
            proc = await p._spawn(cmd, child)
            data, errors = await asyncio.wait_for(proc.communicate(), timeout=25)
            self.assertEqual(proc.returncode, 0, errors.decode(errors="replace"))
            self.assertEqual(await p._capture_proc.wait(), 0)
            with av.open(io.BytesIO(data), format="mp4") as container:
                frame = next(container.decode(video=0))
                self.assertEqual(frame.colorspace, 1)
                self.assertEqual(frame.color_range, 1)
                self.assertEqual(frame.color_trc, 1)
                self.assertEqual(frame.color_primaries, 1)
                return frame
        finally:
            await p._kill_proc()
            self.assertIsNone(p._capture_proc)
            self.assertIsNone(p._proc)

    async def test_real_child_to_encoder_pipe_and_color_metadata(self):
        source = [sys.executable, "-c",
                  "import sys; sys.stdout.buffer.write((bytes([100])*76800+bytes([128])*38400)*8)"]
        frame = await self._decode(source, "320x240")
        self.assertAlmostEqual(bytes(frame.planes[0])[10], 100, delta=2)

    @unittest.skipUnless(os.name == "nt", "Windows D3D11 WARP shader")
    async def test_warp_to_x264_to_decoder_preserves_highlights(self):
        frame = await self._decode([str(get_hdr_helper()), "--test-stream"], "18x6")
        levels = list(bytes(frame.planes[0])[:12:2])
        self.assertEqual(levels, sorted(set(levels)))
        self.assertAlmostEqual(levels[0], 16, delta=3)
        self.assertAlmostEqual(levels[3], 212, delta=4)

    async def test_missing_capture_executable_releases_pipe(self):
        p = pipeline(hdr_mode="sdr")
        with self.assertRaises(FileNotFoundError):
            await p._spawn([sys.executable, "-c", "pass"], ["missing_hdr_capture_0714.exe"])
        self.assertIsNone(p._capture_proc)
        self.assertIsNone(p._proc)

    async def test_hdr_failure_restores_default_without_trying_software(self):
        await self._verify_fallback("raise SystemExit(1)")

    async def test_headers_and_empty_frame_do_not_announce_hdr_success(self):
        # The first process emits headers but never a real sample. Only the
        # subsequent normal stream may publish init and active backend state.
        parse = encoder.parse_init_segment
        fake_info = encoder.StreamInitInfo("video", "avc1", "", b"", 320, 240, 90000, b"")

        def parse_or_stub(ftyp, moov):
            return fake_info if len(ftyp) == 8 else parse(ftyp, moov)

        with patch.object(encoder, "parse_init_segment", side_effect=parse_or_stub):
            await self._verify_fallback(
                "import struct,sys; sys.stdout.buffer.write(b''.join("
                "struct.pack('>I4s', 8, box) for box in (b'ftyp',b'moov',b'moof',b'mdat')))"
            )

    async def test_hung_driver_times_out_and_releases_capture(self):
        with patch.object(encoder, "_HDR_STARTUP_TIMEOUT", 0.25), self.assertLogs(encoder.log, "ERROR"):
            await self._verify_fallback("import time; time.sleep(30)")

    async def _verify_fallback(self, failure):
        p = pipeline(hdr_mode="sdr", fps=30, width=320, height=240)
        p.get_monitor = lambda: MON
        p._select_encoder = lambda: ("libx264", "x264")
        p._hdr_info = HdrInfo(True, 203)
        p._hdr_device = MON.device
        actual = p._build_command
        tried = []
        first = asyncio.Event()

        def build(backend, name, monitor):
            tried.append(backend)
            if backend.startswith("hdr_"):
                return [sys.executable, "-c", failure]
            return actual("testsrc", name, monitor)

        p._build_command = build
        p._capture_command = lambda *args: [sys.executable, "-c", "import time; time.sleep(30)"]
        p.on_frame = AsyncMock(side_effect=lambda *_: first.set())
        with patch.object(encoder, "get_hdr_helper", return_value=Path(__file__)):
            try:
                await p.start()
                await asyncio.wait_for(first.wait(), timeout=12)
                self.assertEqual(tried, ["hdr_gpu", "ddagrab"])
                p.on_init.assert_awaited_once()
                meta = p.on_init.await_args.args[1]
                self.assertTrue(meta["hdr_detected"])
                self.assertTrue(meta["hdr_fallback"])
                self.assertEqual(meta["backend"], "ddagrab")
                self.assertEqual(p.active_backend, "ddagrab")
                self.assertEqual(p.config.hdr_mode, "off")
                self.assertIsNone(p._capture_proc)
            finally:
                await p.stop()
