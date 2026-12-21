"""Exercise the local NVENC worker interface without starting capture or using a GPU."""
import asyncio
import struct
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import encoder
import native_encode as nv
from config import VideoConfig
from display_hdr import HdrInfo
from monitors import MonitorInfo


def nal(*values):
    return b"".join(b"\0\0\0\1" + bytes([v, 1]) for v in values)


H264 = nal(0x67, 0x68, 0x65)
HEVC = nal(64, 66, 68, 38)


def envelope(data, flags=1, pts=0):
    return struct.pack("<4sIQI", b"PVN1", len(data), pts, flags) + data


def pipe(*chunks):
    reader = asyncio.StreamReader()
    for chunk in chunks:
        reader.feed_data(chunk)
    return reader


def process():
    worker = Mock(returncode=None, stdout=pipe(), stderr=pipe(), wait=AsyncMock())
    worker.stdin.drain = AsyncMock()

    def finish():
        worker.returncode = 0
        worker.stdout.feed_eof()
        worker.stderr.feed_eof()

    worker.terminate.side_effect = finish
    return worker


class NativeEncodeTests(unittest.IsolatedAsyncioTestCase):
    def test_native_hdr_is_optional_and_never_uses_software_or_web_paths(self):
        cfg = VideoConfig(codec="hevc")
        for mode in ("off", "sdr"):
            cfg = replace(cfg, hdr_mode=mode)
            self.assertTrue(nv.compatible(cfg, "hevc_nvenc", True))
            self.assertTrue(nv.compatible(replace(cfg, codec="h264"), "h264_nvenc", True))
            self.assertFalse(nv.compatible(cfg, "hevc_nvenc", False))
            for edits in (dict(chroma="444"), dict(hdr_mode="software"), dict(draw_mouse=True),
                          dict(capture_backend="gdigrab"), dict(capture_backend="testsrc"), dict(codec="av1")):
                edit = replace(cfg, **edits)
                self.assertFalse(nv.compatible(edit, edit.codec + "_nvenc", True))
            self.assertFalse(nv.compatible(cfg, "libx264", True))
            self.assertFalse(nv.compatible(cfg, "h264_nvenc", True))

    def test_hdr_reference_white_and_scaling_are_validated(self):
        mon = MonitorInfo(0, "test", "Screen", 0, 0, 3840, 2160, 60, True)
        def command(white):
            return nv.command(Path("worker"), VideoConfig(hdr_mode="sdr"), mon, (2560, 1440), white_nits=white)
        self.assertEqual(command(203.625)[-2:], ["--hdr-white", "203625"])
        self.assertEqual(command(40)[-1], "40000")
        self.assertEqual(command(10_000)[-1], "10000000")
        self.assertEqual(command(200)[3:7], ["--width", "2560", "--height", "1440"])
        for value in (0, 39, 10001, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                command(value)

    def test_native_hq_passes_preset_and_preserves_full_resolution_frame_rate_and_gop(self):
        mon = MonitorInfo(0, "test", "Screen", 0, 0, 3840, 2160, 60, True)
        for codec in ("h264", "hevc"):
            for hdr in ("off", "sdr"):
                with self.subTest(codec=codec, hdr=hdr):
                    cfg = VideoConfig(codec=codec, hdr_mode=hdr, preset="hq",
                                      bitrate_mbps=36, fps=60, gop_seconds=2)
                    self.assertTrue(nv.compatible(cfg, codec + "_nvenc", native_only=True))
                    args = nv.command(Path("worker"), cfg, mon, (3840, 2160), white_nits=203)
                    self.assertEqual(args[3:17], [
                        "--width", "3840", "--height", "2160", "--fps", "60",
                        "--mbps", "36", "--codec", codec, "--preset", "hq", "--gop", "120"])

    def test_office_is_only_for_native_size_4k_hevc_hq_and_keeps_explicit_gop(self):
        def command(cfg, w=3840, h=2160):
            mon = MonitorInfo(0, "test", "Screen", 0, 0, w, h, 60, True)
            return nv.command(Path("worker"), cfg, mon, (w, h), white_nits=203)

        for hdr in ("off", "sdr"):
            cfg = VideoConfig(codec="hevc", preset="hq", hdr_mode=hdr, fps=60, bitrate_mbps=30)
            for dimensions in ((3840, 2160), (2160, 3840), (3200, 1800)):
                args = command(cfg, *dimensions)
                self.assertEqual(args[15:18], ["--gop", "120", "--office"])
                self.assertEqual(args[18:], ["--hdr-white", "203000"] if hdr == "sdr" else [])
            self.assertEqual(cfg.gop_seconds, 1)
            self.assertEqual(command(replace(cfg, fps=30))[16], "60")
            self.assertEqual(command(replace(cfg, gop_seconds=4))[16], "240")
            smaller = command(cfg, 2560, 1440)
            self.assertEqual(smaller[16], "60")
            self.assertNotIn("--office", smaller)
            for edits in (dict(codec="h264"), dict(preset="balanced"), dict(preset="ull"),
                          dict(width=3840, height=2160)):
                args = command(replace(cfg, **edits))
                self.assertEqual(args[16], "60")
                self.assertNotIn("--office", args)

    def setup_host(self, mode="off", white=187.25):
        monitor = MonitorInfo(0, "test", "Synthetic", 0, 0, 3840, 2160, 60, True)
        for attr, value in (("get_ffmpeg_exe", "unused"), ("get_nvenc_helper", Path(__file__)),
                            ("get_hdr_helper", Path(__file__)), ("list_monitors", [monitor]),
                            ("detect_gpu_info", {"nvenc": {"hevc": True}})):
            self.enterContext(patch.object(encoder, attr, return_value=value))
        self.probe = self.enterContext(patch.object(encoder, "get_hdr_info", return_value=HdrInfo(True, white)))
        cfg = VideoConfig(codec="hevc", hdr_mode=mode, bitrate_mbps=10)
        self.frames = asyncio.Queue()
        video = encoder.VideoEncoderPipeline(
            cfg, AsyncMock(), AsyncMock(side_effect=lambda sample, _: self.frames.put_nowait(sample)))
        video.native_only = True
        self.addAsyncCleanup(video.stop)
        return video

    async def test_live_hdr_host_starts_unconverted_then_tone_maps_at_4k_and_changes_rate(self):
        video = self.setup_host()
        workers = [process() for _ in range(3)]
        for worker in workers:
            worker.stdout.feed_data(envelope(HEVC))
            worker.stdin.write.side_effect = worker.stderr.feed_data
        with patch.object(asyncio, "create_subprocess_exec", side_effect=workers) as spawn:
            await video.start()
            await asyncio.wait_for(self.frames.get(), 3)
            meta = video.on_init.await_args.args[1]
            self.assertTrue(meta["hdr_detected"] and meta["hot_bitrate"])
            self.assertEqual(meta["backend"], "nvenc_d3d11")
            self.assertNotIn("--hdr-white", spawn.call_args.args)
            self.probe.return_value = HdrInfo(True, 210.625)
            await video.restart(replace(video.config, hdr_mode="sdr"))
            self.assertTrue((await asyncio.wait_for(self.frames.get(), 3)).annex_b)
            args = spawn.call_args.args
            self.assertEqual(args[-2:], ("--hdr-white", "210625"))
            self.assertEqual(args[3:9], ("--width", "3840", "--height", "2160", "--fps", "60"))
            meta = video.on_init.await_args.args[1]
            self.assertTrue(meta["native_nvenc"] and meta["hot_bitrate"])
            self.assertFalse(meta["hdr_fallback"])
            self.assertEqual(meta["backend"], "hdr_gpu")
            self.assertEqual(video.config.hdr_mode, "sdr")
            task = video._task
            for rate in (12, 10, 20, 15):
                await video.restart(replace(video.config, bitrate_mbps=rate))
                self.assertIs(video._task, task)
                self.assertEqual(video.config.bitrate_mbps, rate)
                self.assertEqual(video.config.hdr_mode, "sdr")
                self.assertEqual(video.on_init.await_count, 2)
                self.assertEqual(spawn.await_count, 2)
            self.assertEqual(workers[1].stdin.write.call_count, 4)
            self.assertTrue(video.request_idr())
            workers[1].stdout.feed_data(envelope(HEVC, pts=100000))
            self.assertTrue((await asyncio.wait_for(self.frames.get(), 3)).is_keyframe)
            self.assertEqual(self.probe.call_count, 2)
            await video.restart(replace(video.config, hdr_mode="off"))
            await asyncio.wait_for(self.frames.get(), 3)
            self.assertNotIn("--hdr-white", spawn.call_args.args)
            self.assertTrue(video.hot_bitrate)
            self.assertTrue(video.on_init.await_args.args[1]["hdr_detected"])
            await video.stop()
            for worker in workers:
                worker.terminate.assert_called_once()

    async def test_bad_native_hdr_frame_uses_existing_hdr_gpu_pipeline_without_false_success(self):
        video = self.setup_host("sdr", white=0)
        broken, fallback = process(), process()
        broken.stdout.feed_data(envelope(nal(38)))
        info = nv.StreamInitInfo("video", "hvc1", "video/x-flv", b"", 3840, 2160, 1000, b"")

        async def frames(*args):
            yield info, nv.MediaSample(True, 0, b"key", b"")
            await asyncio.Future()

        with (patch.object(asyncio, "create_subprocess_exec", return_value=broken) as spawn,
              patch.object(video, "_spawn", return_value=fallback) as cold,
              patch.object(encoder, "read_flv_samples", frames), self.assertLogs(encoder.log, "WARNING")):
            await video.start()
            self.assertFalse((await asyncio.wait_for(self.frames.get(), 3)).annex_b)
            self.assertEqual(spawn.call_args.args[-2:], ("--hdr-white", "203000"))
            broken.terminate.assert_called_once()
            self.assertIn("--capture", cold.call_args.args[1])
            video.on_init.assert_awaited_once()
            meta = video.on_init.await_args.args[1]
            self.assertEqual(meta["backend"], "hdr_gpu")
            self.assertFalse(meta["hot_bitrate"] or meta["native_nvenc"] or meta["hdr_fallback"])
            self.assertEqual(video.config.hdr_mode, "sdr")

    async def test_access_units_preserve_start_codes_and_time(self):
        for codec, data in (("h264", H264), ("hevc", HEVC)):
            stream = nv.samples(pipe(envelope(data), envelope(nal(2), 0, 16666)), codec, 3840, 2160)
            info, key = await anext(stream)
            same, delta = await anext(stream)
            self.assertIs(same, info)
            self.assertEqual(info.width, 3840)
            self.assertTrue(key.annex_b and key.is_keyframe and delta.annex_b)
            self.assertEqual(key.sample_data, data)
            self.assertFalse(delta.is_keyframe)
            self.assertEqual(delta.timestamp_us, 16666)

    async def test_malformed_or_out_of_order_is_rejected_without_allocation(self):
        for data in (envelope(H264, 0), envelope(H264, 2), envelope(HEVC), envelope(nal(0x65)),
                     envelope(nal(0x65, 0x67, 0x68)), envelope(b"xxxxx"), envelope(b""),
                     struct.pack("<4sIQI", b"PVN1", 2**32 - 1, 0, 1), b"BAD!" + envelope(H264)[4:]):
            with self.assertRaises(ValueError):
                await anext(nv.samples(pipe(data), "h264", 320, 240))
        stream = nv.samples(pipe(envelope(H264) * 2), "h264", 320, 240)
        await anext(stream)
        with self.assertRaises(ValueError):
            await anext(stream)

    async def test_no_false_ack_and_bounded_keyframe_requests(self):
        proc = process()
        session = nv.NativeSession(proc)
        self.addAsyncCleanup(session.close)
        self.assertFalse(await session.set_bitrate(121))
        self.assertTrue(session.request_idr())
        self.assertFalse(session.request_idr())
        proc.stdin.write.assert_called_once_with(b"idr\n")
        with patch.object(nv, "_RATE_TIMEOUT", 0.04):
            proc.stdin.write.side_effect = lambda _: proc.stderr.feed_data(b"rate 99\n")
            self.assertFalse(await session.set_bitrate(10))
        proc.stdin.write.side_effect = lambda _: proc.stderr.feed_eof()
        self.assertFalse(await session.set_bitrate(11))
        self.assertFalse(session.alive)

    async def test_shutdown_is_bounded_even_when_driver_ignores_both_signals(self):
        worker = process()
        worker.terminate.side_effect = None

        async def stuck():
            await asyncio.Future()

        worker.wait.side_effect = stuck
        with patch.object(nv, "_EXIT_TIMEOUT", .03), self.assertLogs(nv.log, "WARNING"):
            await asyncio.wait_for(nv.terminate_worker(worker), .7)
        worker.terminate.assert_called_once()
        worker.kill.assert_called_once()
        self.assertEqual(worker.wait.await_count, 2)

    async def test_rate_refusal_preserves_last_confirmed_value_and_accepts_next_edit(self):
        proc = process()
        session = nv.NativeSession(proc)
        self.addAsyncCleanup(session.close)
        proc.stdin.write.side_effect = proc.stderr.feed_data
        self.assertTrue(await session.set_bitrate(30))
        proc.stdin.write.side_effect = lambda _: proc.stderr.feed_data(b"rate_failed 48\r\n")
        # A matching rejection should return immediately, before the normal
        # missing-ack deadline forces the fallback path.
        with patch.object(nv, "_RATE_TIMEOUT", 5):
            self.assertFalse(await asyncio.wait_for(session.set_bitrate(48), 1))
        self.assertTrue(session.alive)
        self.assertEqual(session.confirmed_mbps, 30)
        proc.stdin.write.side_effect = lambda data: proc.stderr.feed_data(b"rate_failed 48\n" + data)
        self.assertTrue(await session.set_bitrate(32))
        self.assertEqual(session.confirmed_mbps, 32)
        proc.terminate.assert_not_called()

    async def test_rate_edit_keeps_native_session_failed_edit_falls_back(self):
        proc = process()
        proc.stdout.feed_data(envelope(HEVC))
        ready = asyncio.Event()

        async def frame(*_):
            ready.set()

        monitor = MonitorInfo(0, "test", "Synthetic", 0, 0, 3840, 2160, 60, True)
        config = VideoConfig(codec="hevc", bitrate_mbps=10)
        with (
            patch.object(encoder, "get_ffmpeg_exe", return_value="unused"),
            patch.object(encoder, "get_nvenc_helper", return_value=Path(__file__)),
            patch.object(encoder, "list_monitors", return_value=[monitor]),
            patch.object(encoder, "detect_gpu_info", return_value={"nvenc": {"hevc": True}}),
            patch.object(encoder, "get_hdr_info", return_value=encoder.HdrInfo()),
            patch.object(asyncio, "create_subprocess_exec", new=AsyncMock(return_value=proc)) as launch,
        ):
            on_init = AsyncMock()
            video = encoder.VideoEncoderPipeline(config, on_init, frame)
            video.native_only = True
            try:
                await video.start()
                await asyncio.wait_for(ready.wait(), 3)
                self.assertTrue(video.hot_bitrate)
                self.assertTrue(on_init.await_args.args[1]["hot_bitrate"])
                proc.stdin.write.side_effect = proc.stderr.feed_data
                task = video._task
                await video.restart(replace(config, bitrate_mbps=12))
                self.assertIs(video._task, task)
                self.assertEqual(video.config.bitrate_mbps, 12)
                launch.assert_awaited_once()
                on_init.assert_awaited_once()
                proc.stdin.write.assert_called_once_with(b"rate 12\n")
                self.assertTrue(video.request_idr())
                with (patch.object(video, "start", new=AsyncMock()) as fallback,
                      patch.object(video._native, "set_bitrate", return_value=False)):
                    await video.restart(replace(config, bitrate_mbps=14))
                    self.assertTrue(video._native_failed)
                    fallback.assert_awaited_once()
                    self.assertFalse(video.hot_bitrate)
                    self.assertEqual(video.config.bitrate_mbps, 14)
                    proc.terminate.assert_called_once()
            finally:
                await video.stop()
            self.assertFalse(video._native_failed)
