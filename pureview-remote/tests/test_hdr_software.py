"""Exercise the pinned FFmpeg on synthetic half-float samples without capturing a display."""

import struct
import subprocess
import unittest

from hdr_software import software_hdr_args
from paths import get_ffmpeg_exe


class SoftwareHdrTests(unittest.TestCase):
    @staticmethod
    def _run(args, data=b""):
        proc = subprocess.run(
            [get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", *args],
            input=data, capture_output=True, timeout=15,
        )
        if proc.returncode:
            raise AssertionError(proc.stderr.decode(errors="replace"))
        return proc.stdout

    def _chart(self, full, white_nits):
        # Four columns per patch. Values above 1 distinguish a real scRGB
        # path from a conversion that has already clipped to SDR white.
        colors = [(x, x, x) for x in (0, 0.5, 1, 2, 4, 8)]
        colors += [(2, 0, 0), (0, 2, 0), (0, 0, 2), (-1, -1, -1)]
        row = b"".join(struct.pack("<4e", *rgb, 1) * 4 for rgb in colors)
        return self._run([
            "-f", "rawvideo", "-s", "40x8", "-pix_fmt", "rgbaf16le", "-i", "pipe:0",
            *software_hdr_args("[0:v]null", 40, 8, full, white_nits),
            "-c:v", "rawvideo", "-f", "rawvideo", "pipe:1",
        ], row * 8)

    def test_scrgb_tone_curve_and_primaries(self):
        for full in (False, True):
            with self.subTest(chroma="444" if full else "420"):
                frame = self._chart(full, 160)
                stride = 1 if full else 2
                plane = 40 * 8 // (stride * stride)
                self.assertEqual(len(frame), 320 + 2 * plane)
                levels = list(frame[2:40:4])
                for measured, expected in zip(levels, [16, 123, 171, 212, 226, 231, 59, 156, 31, 16]):
                    self.assertAlmostEqual(measured, expected, delta=2)
                u, v = frame[320:320+plane], frame[320+plane:]
                self.assertEqual((u[0], v[0]), (128, 128))
                self.assertGreater(v[26 // stride], 220)  # red
                self.assertGreater(u[34 // stride], 220)  # blue

    def test_reference_white_scales_midtone(self):
        self.assertLess(self._chart(False, 240)[10], self._chart(False, 80)[10])
        source = "[0:v]null"
        self.assertEqual(
            software_hdr_args(source, 40, 8, False, float("nan")),
            software_hdr_args(source, 40, 8, False, 203),
        )

    def test_bgra_cannot_silently_enter_the_hdr_path(self):
        # An unexpected SDR fallback must fail before the first encoded frame.
        proc = subprocess.run([
            get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
            *software_hdr_args("nullsrc=s=96x64:r=30:d=0.2,format=bgra", 64, 32, False, 203),
            "-c:v", "rawvideo", "-f", "rawvideo", "pipe:1",
        ], capture_output=True, timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(proc.stdout)

    def test_loopback_keeps_fragmented_mp4_clean(self):
        # Synthetic source like ddagrab, without a separate -i or desktop.
        stream = self._run([
            "-fflags", "+nobuffer+genpts+flush_packets", "-flags", "+low_delay",
            *software_hdr_args("nullsrc=s=96x64:r=30:d=0.2,format=rgbaf16le", 64, 32, False, 203),
            "-c:v", "libx264", "-tune", "zerolatency", "-preset", "ultrafast",
            "-colorspace", "bt709", "-color_trc", "bt709", "-color_primaries", "bt709",
            "-f", "mp4", "-movflags", "+empty_moov+default_base_moof+frag_every_frame+skip_trailer",
            "pipe:1",
        ])
        self.assertEqual(stream[4:8], b"ftyp")
        self.assertIn(b"moof", stream)
        decoded = self._run(["-i", "pipe:0", "-f", "rawvideo", "pipe:1"], stream)
        self.assertEqual(len(decoded), 6 * 64 * 32 * 3 // 2)
