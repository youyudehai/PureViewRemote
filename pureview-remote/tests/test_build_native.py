"""Check the shared Windows build flow without requiring MSVC."""
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_hdr import build_hdr
import build_native
import build_nvenc


class NativeBuildTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory(prefix="PureView build "))).resolve()
        self.enterContext(patch.object(build_native.sys, "platform", "win32"))
        self.compile = self.enterContext(patch.object(build_native, "_compile", side_effect=self.make_binary))
        self.run = self.enterContext(patch.object(build_native.subprocess, "run"))

    def make_binary(self, work, source, flags):
        self.assertEqual(work.parent, self.out)
        binary = work / source.with_suffix(".exe").name
        self.assertIn(f"/Fe:{binary.name}", flags)
        binary.write_bytes(b"new")

    def test_helpers_use_their_own_source_and_link_libraries(self):
        for build, stem, lib in ((build_hdr, "hdr_capture", "gdi32.lib"),
                                 (build_nvenc.build_nvenc, "nv_encode", "winmm.lib")):
            with self.subTest(helper=stem):
                target = build(self.out)
                work, source, flags = self.compile.call_args.args
                self.assertEqual(source, build_native.ROOT / f"{stem}.cpp")
                self.assertIn(lib, flags)
                self.assertEqual(target, self.out / f"{stem}.exe")
                self.run.assert_called_with([str(work / target.name), "--self-test"],
                                            cwd=work, check=True, timeout=60)
                self.assertEqual(target.read_bytes(), b"new")
                self.assertFalse(work.exists())

    def test_failed_self_test_preserves_last_working_binary(self):
        existing = self.out / "hdr_capture.exe"
        existing.write_bytes(b"previous")
        self.run.side_effect = CalledProcessError(1, "self-test")
        with self.assertRaises(CalledProcessError):
            build_hdr(self.out)
        self.assertEqual(existing.read_bytes(), b"previous")
        self.assertEqual(list(self.out.iterdir()), [existing])

    def test_modified_nvenc_header_stops_before_compilation(self):
        with patch.object(build_nvenc, "HEADER_HASH", "0" * 64), self.assertRaisesRegex(RuntimeError, "nvEncodeAPI"):
            build_nvenc.build_nvenc(self.out)
        self.compile.assert_not_called()
