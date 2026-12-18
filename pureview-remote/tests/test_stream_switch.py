"""Decode real x264 output across a live settings change without using the desktop or network."""

import asyncio
import unittest
from dataclasses import replace
from unittest.mock import patch

import av
import imageio_ffmpeg

import encoder
from config import VideoConfig
from monitors import MonitorInfo
from udp_proto import avcc_to_annexb_headers, mp4_sample_to_annexb


class StreamSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolution_change_resumes_with_decodable_keyframe(self):
        monitor = MonitorInfo(0, "test", "Synthetic", 0, 0, 640, 360, 60, True)
        initial = VideoConfig(capture_backend="testsrc", width=640, height=360, fps=30, bitrate_mbps=3)
        changed = replace(initial, width=960, height=540, bitrate_mbps=5)
        samples = asyncio.Queue()
        current_init = None

        async def on_init(info, _meta):
            nonlocal current_init
            current_init = info

        async def on_frame(sample, _ts_ms):
            samples.put_nowait((current_init, sample))

        async def verify_stream(config, previous_init=None):
            # One last frame can arrive from the old FFmpeg process during stop().
            info, key = await samples.get()
            while previous_init is not None and info is previous_init:
                info, key = await samples.get()
            expected = (config.width, config.height)
            self.assertEqual((info.width, info.height), expected)
            self.assertTrue(key.is_keyframe)
            headers, length_size = avcc_to_annexb_headers(info.description)
            decoder = av.CodecContext.create("h264", "r")
            decoder.thread_count = 1

            def decode(sample):
                data = mp4_sample_to_annexb(sample.sample_data, length_size, headers if sample.is_keyframe else b"")
                frames = decoder.decode(av.Packet(data))
                self.assertEqual([(f.width, f.height) for f in frames], [expected])

            decode(key)
            first_frame = asyncio.get_running_loop().time()
            next_info, delta = await samples.get()
            self.assertIs(next_info, info)
            self.assertFalse(delta.is_keyframe)
            decode(delta)
            return info, first_frame

        with (
            patch.object(encoder, "get_ffmpeg_exe", return_value=imageio_ffmpeg.get_ffmpeg_exe()),
            patch.object(encoder, "list_monitors", return_value=[monitor]),
            patch.object(encoder, "detect_gpu_info", return_value={"nvenc": {}}),
        ):
            pipeline = encoder.VideoEncoderPipeline(initial, on_init, on_frame)
            try:
                async with asyncio.timeout(12):
                    await pipeline.start()
                    old_init, _ = await verify_stream(initial)
                    start = asyncio.get_running_loop().time()
                    await pipeline.restart(changed)
                    _, first_frame = await verify_stream(changed, old_init)
                    print(f"Local x264 restart to first decoded frame: {(first_frame - start) * 1000:.1f} ms")
            finally:
                await asyncio.wait_for(pipeline.stop(), timeout=5)
            self.assertFalse(pipeline.is_running)
