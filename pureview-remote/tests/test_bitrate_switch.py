"""Rate-only FFmpeg handoff tests using synthetic images and private local pipes."""

import asyncio
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import av
import imageio_ffmpeg

import encoder
from config import VideoConfig
from monitors import MonitorInfo
from udp_proto import avcc_to_annexb_headers, mp4_sample_to_annexb


class BitrateSwitchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.monitor = MonitorInfo(0, "test", "Synthetic", 0, 0, 320, 240, 60, True)
        self.enterContext(patch.object(encoder, "get_ffmpeg_exe", return_value=imageio_ffmpeg.get_ffmpeg_exe()))
        self.enterContext(patch.object(encoder, "list_monitors", return_value=[self.monitor]))
        self.enterContext(patch.object(encoder, "detect_gpu_info", return_value={"nvenc": {}}))
        self.config = VideoConfig(capture_backend="testsrc", width=320, height=240, fps=30, bitrate_mbps=3)
        self.updated = replace(self.config, bitrate_mbps=4)

    async def _verify_handoff(self, native):
        inits = []
        frames = asyncio.Queue()

        async def on_init(info, meta):
            inits.append((info, meta))

        async def on_frame(sample, stamp):
            frames.put_nowait((inits[-1][0], sample))

        pipeline = encoder.VideoEncoderPipeline(self.config, on_init, on_frame)
        pipeline.native_only = native
        try:
            async with asyncio.timeout(12):
                await pipeline.start()
                old_info, old_key = await frames.get()
                self.assertTrue(old_key.is_keyframe)
                self.assertEqual(bool(old_info.init_segment), not native)
                original_task, original_process = pipeline._task, pipeline._proc
                await pipeline.restart(self.updated)
                self.assertIs(pipeline._task, original_task, "unexpected cold restart")
                self.assertIsNot(pipeline._proc, original_process)
                self.assertEqual(pipeline.config.bitrate_mbps, 4)
                info, key = await frames.get()
                while info is old_info:
                    info, key = await frames.get()
                self.assertEqual([meta["bitrate_mbps"] for _, meta in inits], [3, 4])
                self.assertTrue(key.is_keyframe)
                self.assertEqual(bool(info.init_segment), not native)
                self.assertEqual(info.codec, old_info.codec)
                self.assertEqual(bool(key.raw_fragment), not native)
                headers, length_size = avcc_to_annexb_headers(info.description)
                decoder = av.CodecContext.create("h264", "r")
                decoder.thread_count = 1
                next_info, delta = await frames.get()
                self.assertIs(next_info, info)
                self.assertFalse(delta.is_keyframe)
                for sample in (key, delta):
                    data = mp4_sample_to_annexb(sample.sample_data, length_size,
                                               headers if sample.is_keyframe else b"")
                    decoded = decoder.decode(av.Packet(data))
                    self.assertEqual([(f.width, f.height) for f in decoded], [(320, 240)])
                await original_process.wait()
                self.assertIs(pipeline._task, original_task)
                self.assertFalse(original_task.done())
        finally:
            await asyncio.wait_for(pipeline.stop(), timeout=5)

    async def test_flv_warm_handoff(self):
        await self._verify_handoff(native=True)

    async def test_fmp4_warm_handoff(self):
        await self._verify_handoff(native=False)

    async def test_stop_during_warm_failure_never_restarts_capture(self):
        pipeline = encoder.VideoEncoderPipeline(self.config, AsyncMock(), AsyncMock())
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_failure(config):
            entered.set()
            await release.wait()
            return False

        pipeline._warm_switch = delayed_failure
        pipeline._run_loop = AsyncMock()
        async with asyncio.timeout(3):
            await pipeline.start()
            edit = asyncio.create_task(pipeline.restart(self.updated))
            await entered.wait()
            await pipeline.stop()
            release.set()
            await edit
        self.assertFalse(pipeline.is_running)
        self.assertIsNone(pipeline._task)
        self.assertEqual(pipeline.config.bitrate_mbps, 3)
        pipeline._run_loop.assert_awaited_once()

    def _warm_fixture(self):
        pipeline = encoder.VideoEncoderPipeline(self.config, AsyncMock(), AsyncMock())
        pipeline.active_monitor = self.monitor
        pipeline.active_backend = "testsrc"
        pipeline._active_codec = "libx264"
        pipeline.init_info = Mock()
        old = pipeline._proc = Mock(returncode=None)
        candidate = Mock(returncode=None, wait=AsyncMock(), stdout=asyncio.StreamReader())
        return pipeline, old, candidate

    async def test_cancel_while_waiting_for_first_key_only_reaps_candidate(self):
        pipeline, old, candidate = self._warm_fixture()
        reading = asyncio.Event()

        async def pending(reader):
            reading.set()
            yield await reader.read()

        with (patch.object(asyncio, "create_subprocess_exec", return_value=candidate),
              patch.object(encoder, "_read_mp4_samples", pending)):
            async with asyncio.timeout(3):
                edit = asyncio.create_task(pipeline._warm_switch(self.updated))
                await reading.wait()
                edit.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await edit
        candidate.terminate.assert_called_once()
        candidate.wait.assert_awaited_once()
        self.assertIs(pipeline._proc, old)
        old.terminate.assert_not_called()
        self.assertIsNone(pipeline._handoff)

    async def test_bad_candidate_is_reaped_and_old_stream_survives(self):
        pipeline, old, candidate = self._warm_fixture()
        candidate.stdout.feed_eof()
        with (patch.object(asyncio, "create_subprocess_exec", return_value=candidate) as spawn,
              self.assertLogs("pureview.encoder", level="WARNING")):
            self.assertFalse(await pipeline._warm_switch(self.updated))
            self.assertFalse(await pipeline._warm_switch(self.updated))
        spawn.assert_awaited_once()
        candidate.terminate.assert_called_once()
        candidate.wait.assert_awaited_once()
        self.assertIs(pipeline._proc, old)
        old.terminate.assert_not_called()
        self.assertIsNone(pipeline._handoff)
        self.assertEqual(pipeline.config.bitrate_mbps, 3)
