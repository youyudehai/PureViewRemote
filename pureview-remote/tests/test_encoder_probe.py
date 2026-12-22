"""Startup capability probing with simulated subprocesses only."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import Mock, patch

from config import VideoConfig
import encoder
import monitors


class CodecProbeTests(unittest.TestCase):
    def setUp(self):
        for cached in (monitors._probe_nvenc, monitors.detect_gpu_info):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        self.enterContext(patch.object(monitors, "get_ffmpeg_exe", return_value="fixture"))
        self.enterContext(patch.object(encoder, "get_ffmpeg_exe", return_value="fixture"))

    def pipeline(self, codec):
        return encoder.VideoEncoderPipeline(VideoConfig(codec=codec), Mock(), Mock())

    def test_cold_video_does_not_wait_for_gpu_name_or_unrelated_codecs(self):
        entered, release = Event(), Event()
        calls = []

        def probe(cmd, **_):
            if cmd[0] == "nvidia-smi":
                entered.set()
                release.wait(5)
                return Mock(returncode=0, stdout="RTX\n")
            calls.append(cmd[cmd.index("-c:v") + 1])
            return Mock(returncode=0)

        with patch.object(monitors.subprocess, "run", side_effect=probe), ThreadPoolExecutor(2) as pool:
            summary = pool.submit(monitors.detect_gpu_info)
            try:
                self.assertTrue(entered.wait(3))
                stream = pool.submit(self.pipeline("hevc")._select_encoder)
                self.assertEqual(stream.result(timeout=2)[0], "hevc_nvenc")
                self.assertEqual(calls, ["hevc_nvenc"])
            finally:
                release.set()
            self.assertEqual(summary.result()["gpu_name"], "RTX")
            self.assertCountEqual(calls, ["h264_nvenc", "hevc_nvenc", "av1_nvenc"])

    def test_concurrent_cold_misses_share_one_probe_and_preserve_fallback(self):
        entered, release = Event(), Event()
        calls = []

        def probe(cmd, **_):
            name = cmd[cmd.index("-c:v") + 1]
            calls.append(name)
            if name == "hevc_nvenc":
                entered.set()
                release.wait(5)
                return Mock(returncode=1)
            return Mock(returncode=0)

        with patch.object(monitors.subprocess, "run", side_effect=probe), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.pipeline("hevc")._select_encoder)
            try:
                self.assertTrue(entered.wait(3))
                second = pool.submit(self.pipeline("hevc")._select_encoder)
            finally:
                release.set()
            self.assertEqual(first.result()[0], "h264_nvenc")
            self.assertEqual(second.result(), first.result())
            self.assertEqual(calls, ["hevc_nvenc", "h264_nvenc"])

    def test_probe_failure_still_selects_cpu(self):
        with patch.object(monitors.subprocess, "run", side_effect=OSError) as probe:
            self.assertEqual(self.pipeline("av1")._select_encoder()[0], "libx264")
            self.assertEqual(self.pipeline("h264")._select_encoder()[0], "libx264")
            self.assertEqual(probe.call_count, 2)
