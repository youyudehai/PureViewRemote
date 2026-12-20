"""Native encoder pipe checks with local synthetic pixels only."""

import asyncio
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import av

import encoder
import native_encode
from config import VideoConfig
from flv_parser import read_flv_samples
from monitors import MonitorInfo
from udp_proto import FrameReassembler, codec_id_to_pyav
from udp_server import PureViewUdpServer, UdpClient

MONITOR = MonitorInfo(0, "", "Synthetic", 0, 0, 320, 240, 60, True)


def pipeline():
    cfg = VideoConfig(width=320, height=240, fps=15, bitrate_mbps=2, capture_backend="testsrc")
    p = encoder.VideoEncoderPipeline(cfg, AsyncMock(), AsyncMock())
    p.get_monitor = lambda: MONITOR
    p._select_encoder = lambda: ("libx264", "CPU test")
    return p


class FastMuxTests(unittest.IsolatedAsyncioTestCase):
    def test_only_the_container_changes_for_native_h264_and_hevc(self):
        for name in ("libx264", "h264_nvenc", "hevc_nvenc", "av1_nvenc"):
            p = pipeline()
            p.config.chroma = "444"
            old = p._build_command("hdr_gpu", name, MONITOR)
            self.assertIn("mp4", old)
            p.native_only = True
            new = p._build_command("hdr_gpu", name, MONITOR)
            if name == "av1_nvenc":
                self.assertEqual(new, old)
                continue
            self.assertIn("flv", new)
            self.assertNotIn("-tag:v", new)
            if name == "hevc_nvenc":
                self.assertIn("hvc1", old)
                del old[old.index("-tag:v"):old.index("-tag:v") + 2]
            self.assertEqual(new[:new.index("-an")], old[:old.index("-an")])

    async def _encode(self, name, native):
        p = pipeline()
        p.native_only = native
        cmd = p._build_command("testsrc", name, MONITOR)
        cmd.remove("-re")
        # A single thread makes the two independent encodes deterministic.
        options = ["-frames:v", "18", "-threads:v", "1"]
        if name == "libx265":
            options += ["-x265-params", "pools=none:frame-threads=1:log-level=error"]
            if not native:
                options += ["-tag:v", "hvc1"]  # Mirror the production HEVC NVENC MP4 tag.
        cmd[cmd.index("-an"):cmd.index("-an")] = options
        try:
            proc = await p._spawn(cmd, None)
            data, error = await asyncio.wait_for(proc.communicate(), timeout=20)
            if name == "libx265" and b"Unknown encoder" in error:
                self.skipTest("FFmpeg build has no software HEVC encoder")
            self.assertEqual(proc.returncode, 0, error.decode(errors="replace"))
            return data
        finally:
            await p._kill_proc()

    async def _annexb(self, name, native):
        data = await self._encode(name, native)
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        samples = read_flv_samples(reader, 320, 240) if native else encoder._read_mp4_samples(reader)
        hevc = name == "libx265"
        # Exercise the production chunker and viewer reassembler. Only the
        # socket handoff is replaced, so nothing leaves this process.
        server = PureViewUdpServer(SimpleNamespace(video=pipeline()))
        addr = ("127.0.0.1", 1)
        server.clients[addr] = UdpClient(addr, "test")
        server._transport = Mock()
        server._pacer.enqueue = Mock()
        current = None
        receiver = FrameReassembler()
        decoder = av.CodecContext.create("hevc" if hevc else "h264", "r")
        decoder.thread_count = 1
        packets = []
        async for info, sample in samples:
            self.assertTrue(info.codec.startswith("hvc" if hevc else "avc"))
            self.assertEqual((info.width, info.height), (320, 240))
            self.assertEqual(bool(info.init_segment), not native)
            self.assertEqual(bool(sample.raw_fragment), not native)
            if info is not current:
                server.on_video_init(info, {})
                current = info
            server._pacer.enqueue.reset_mock()
            await server.on_video_frame(sample, len(packets))
            server._pacer.enqueue.assert_called_once()
            destinations, chunks, _, _ = server._pacer.enqueue.call_args.args
            self.assertEqual(destinations, [addr])
            assembled = [frame for pkt in chunks if (frame := receiver.feed(pkt)) is not None]
            self.assertEqual(len(assembled), 1)
            frame = assembled[0]
            self.assertEqual(frame.capture_ts_ms, len(packets))
            self.assertEqual(codec_id_to_pyav(frame.codec_id), "hevc" if hevc else "h264")
            self.assertEqual([(f.width, f.height) for f in decoder.decode(av.Packet(frame.data))], [(320, 240)])
            packets.append((frame.is_keyframe, frame.data))
        self.assertEqual(len(packets), 18)
        self.assertEqual([i for i, (key, _) in enumerate(packets) if key], [0, 15])
        if native:
            # Feed one real GOP as if it came from the local D3D11 helper.
            # The host must preserve the Annex B NALs byte-for-byte, including
            # the parameter sets that initialize the viewer without an avcC/hvcC.
            reader = asyncio.StreamReader()
            stream = native_encode.samples(reader, "hevc" if hevc else "h264", 320, 240)
            for i, (key, data) in enumerate(packets[:15]):
                reader.feed_data(struct.pack("<4sIQI", b"PVN1", len(data), i * 66667, int(key)) + data)
                info, access_unit = await anext(stream)
                if i == 0:
                    server.on_video_init(info, {"hot_bitrate": True})
                await server.on_video_frame(access_unit, i)
                chunks = server._pacer.enqueue.call_args.args[1]
                frames = [frame for pkt in chunks if (frame := receiver.feed(pkt)) is not None]
                self.assertEqual([f.data for f in frames], [data])
                self.assertEqual(codec_id_to_pyav(frames[0].codec_id), "hevc" if hevc else "h264")
            await stream.aclose()
        return packets

    async def test_x264_udp_access_units_are_identical_and_decodable(self):
        self.assertEqual(await self._annexb("libx264", True), await self._annexb("libx264", False))

    async def test_hevc_udp_access_units_are_identical_and_decodable(self):
        self.assertEqual(await self._annexb("libx265", True), await self._annexb("libx265", False))

    async def test_frame_is_available_while_input_is_paused(self):
        p = pipeline()
        p.native_only = True
        cmd = p._build_command("hdr_gpu", "libx264", MONITOR)
        cmd[cmd.index("-an"):cmd.index("-an")] = ["-threads:v", "1"]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            # The input probe can consume one frame. The second frame must
            # reach the reader without a third write or closing the input.
            proc.stdin.write((bytes([96]) * 76800 + bytes([128]) * 38400) * 2)
            await proc.stdin.drain()
            frames = read_flv_samples(proc.stdout, 320, 240)
            info, sample = await asyncio.wait_for(anext(frames), timeout=8)
            self.assertEqual(info.mime_type, "video/x-flv")
            self.assertTrue(sample.is_keyframe)
            self.assertTrue(sample.sample_data)
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.communicate()

    async def test_web_join_restarts_with_mp4_initialization_and_fragments(self):
        p = pipeline()
        p.native_only = True
        frames = asyncio.Queue()
        p.on_frame.side_effect = lambda sample, _: frames.put_nowait((p.init_info, sample))
        try:
            async with asyncio.timeout(15):
                await p.start()
                info, first = await frames.get()
                self.assertEqual(info.mime_type, "video/x-flv")
                self.assertTrue(first.is_keyframe)
                p.native_only = False
                await p.restart()
                new, key = await frames.get()
                while new is info:
                    new, key = await frames.get()
                self.assertTrue(new.init_segment)
                self.assertTrue(key.raw_fragment)
                self.assertTrue(key.is_keyframe)
        finally:
            await p.stop()

    async def test_flv_failure_does_not_disable_hdr_or_repeat_on_settings_change(self):
        for failure in ("spawn", "eof", "malformed", "timeout", "midstream"):
            with self.subTest(failure=failure):
                await self._check_fallback(failure)

    async def _check_fallback(self, failure):
        p = pipeline()
        p.config.hdr_mode = "sdr"
        p.native_only = True
        p._backends = lambda: ["hdr_gpu", "ddagrab"]
        p._capture_command = lambda *_: None
        attempts = []
        build, spawn = p._build_command, p._spawn
        damaged = b""
        if failure == "midstream":
            # Keep the first keyframe and corrupt the following delta's NAL
            # length while leaving the surrounding FLV tag boundaries intact.
            data = bytearray(await self._encode("libx264", True))
            start = 13
            while start < len(data) and data[start + 11:start + 13] != b"\x27\x01":
                start += 15 + int.from_bytes(data[start + 1:start + 4], "big")
            self.assertLess(start, len(data))
            data[start + 16:start + 20] = b"\xff" * 4
            damaged = bytes(data)

        def build_synthetic(backend, name, monitor):
            cmd = build("testsrc", name, monitor)
            attempts.append((backend, name, "flv" in cmd))
            return cmd

        async def spawn_test(cmd, capture):
            if "flv" not in cmd:
                return await spawn(cmd, capture)
            if failure == "spawn":
                raise OSError("simulated startup failure")
            reader = asyncio.StreamReader()
            if failure == "malformed":
                reader.feed_data(b"FLV\x01\x01\x00\x00\x00\x09" + bytes(4) + b"\x09" + bytes(14))
            if failure == "midstream":
                reader.feed_data(damaged)
            if failure != "timeout":
                reader.feed_eof()
            return SimpleNamespace(stdout=reader, stderr=asyncio.StreamReader())

        p._build_command, p._spawn = build_synthetic, spawn_test
        frames = asyncio.Queue()
        p.on_frame.side_effect = lambda sample, _: frames.put_nowait((p.init_info, sample))
        try:
            with patch.object(encoder, "_FLV_TIMEOUT", 0.1), self.assertLogs(encoder.log, "WARNING"):
                async with asyncio.timeout(15):
                    await p.start()
                    info, first = await frames.get()
                    if failure == "midstream":
                        self.assertEqual(info.mime_type, "video/x-flv")
                        self.assertTrue(first.is_keyframe)
                        info, first = await frames.get()
                    self.assertTrue(info.init_segment and first.is_keyframe)
                    await p.restart()
                    while (await frames.get())[0] is info:
                        pass
            self.assertEqual(attempts, [("hdr_gpu", "libx264", fast) for fast in (True, False, False)])
            self.assertEqual(p.config.hdr_mode, "sdr")
            self.assertEqual(p.on_init.await_count, 3 if failure == "midstream" else 2)
        finally:
            await p.stop()
        p.native_only = True
        self.assertTrue(p._use_flv("libx264"))
