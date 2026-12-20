"""Offline fallback benchmark: python -m tests.bench_bitrate (Python 3.11+).

Use the same script, interpreter and machine in each checkout, e.g. run
PYTHONPATH=. python /path/to/bench_bitrate.py from pureview-remote/.
No desktop capture, sockets, GPU, rendering, or simulated frame timing.
"""
import asyncio
import statistics
import time
from dataclasses import replace
from unittest.mock import patch

import av
import imageio_ffmpeg

import encoder
from config import VideoConfig
from monitors import MonitorInfo
from udp_proto import avcc_to_annexb_headers, mp4_sample_to_annexb


async def benchmark(width=3840, height=2160, native=True, frames=65):
    monitor = MonitorInfo(0, "test", "Synthetic", 0, 0, width, height, 60, True)
    config = VideoConfig(capture_backend="testsrc", codec="h264", width=width,
                         height=height, fps=60, bitrate_mbps=10)
    epochs, results = [], []
    decoder = headers = size = None

    async def init(meta, runtime):
        nonlocal decoder, headers, size
        headers, size = avcc_to_annexb_headers(meta.description)
        decoder = av.CodecContext.create("h264", "r")
        decoder.thread_count = 1
        epochs.append([])

    async def frame(sample, _):
        payload = mp4_sample_to_annexb(sample.sample_data, size, headers if sample.is_keyframe else b"")
        for picture in decoder.decode(av.Packet(payload)):
            assert (picture.width, picture.height) == (width, height)
            epochs[-1].append(time.perf_counter())

    async def wait(index, count):
        while len(epochs) <= index or len(epochs[index]) < count:
            await asyncio.sleep(0.002)

    with (patch.object(encoder, "get_ffmpeg_exe", return_value=imageio_ffmpeg.get_ffmpeg_exe()),
          patch.object(encoder, "list_monitors", return_value=[monitor]),
          patch.object(encoder, "detect_gpu_info", return_value={"nvenc": {}})):
        pipe = encoder.VideoEncoderPipeline(config, init, frame)
        pipe.native_only = native
        try:
            async with asyncio.timeout(90):
                await pipe.start()
                print("Mbps   boundary_ms   worst_gap_ms   apply_ms   continued_frames")
                for i, mbps in enumerate([12, 10] * 3):
                    await wait(i, frames)
                    offset = len(epochs[i])
                    start = time.perf_counter()
                    await pipe.restart(replace(config, bitrate_mbps=mbps))
                    await wait(i + 1, 1)
                    stamps = epochs[i][offset - 1:] + [epochs[i + 1][0]]
                    gaps = [(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]
                    row = gaps[-1], max(gaps), (stamps[-1] - start) * 1000, len(stamps) - 2
                    results.append(row)
                    print(f"{mbps:4}", *[f"{v:13.1f}" for v in row], flush=True)
                print("med.", *[f"{statistics.median(v):13.1f}" for v in zip(*results)])
        finally:
            await pipe.stop()


if __name__ == "__main__":
    asyncio.run(benchmark())
