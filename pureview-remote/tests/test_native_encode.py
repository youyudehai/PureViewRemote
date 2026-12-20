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
    def test_eligible_only_for_sdr_nvenc_native_sessions(self):
        cfg = VideoConfig(codec="hevc")
        self.assertTrue(nv.compatible(cfg, "hevc_nvenc", True, False))
        self.assertFalse(nv.compatible(cfg, "hevc_nvenc", False, False))
        self.assertFalse(nv.compatible(cfg, "hevc_nvenc", True, True))
        for edits in (dict(chroma="444"), dict(hdr_mode="sdr"), dict(draw_mouse=True),
                      dict(capture_backend="gdigrab"), dict(codec="av1")):
            edit = replace(cfg, **edits)
            self.assertFalse(nv.compatible(edit, edit.codec + "_nvenc", True, False))
        self.assertFalse(nv.compatible(cfg, "libx264", True, False))
        self.assertFalse(nv.compatible(cfg, "h264_nvenc", True, False))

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
