"""Check Windows resources and the single-file command without running a build."""
import ast
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import build_exe
from version_info import FILE_VERSION, PRODUCT_NAME, VERSION


class ExeMetadataTests(unittest.TestCase):
    def setUp(self):
        self.stage = Path(self.enterContext(TemporaryDirectory(prefix="PureView build ")))
        self.sdl = self.stage / "SDL2.dll"
        for name in ("SDL2.dll", "ffmpeg.exe", "hdr_capture.exe", "nv_encode.exe", "pv_apply.exe"):
            (self.stage / name).touch()

    def test_single_file_command_uses_staged_resource_and_explicit_assets(self):
        cmd = build_exe._build_command(self.stage, self.sdl)
        self.assertEqual(cmd[:3], [sys.executable, "-m", "PyInstaller"])
        self.assertEqual(cmd[-1], str(build_exe.ROOT / "gui_app.py"))
        self.assertEqual(cmd[cmd.index("--name") + 1], "PureViewRemote")
        self.assertEqual(cmd.count("--version-file"), 1)
        path = Path(cmd[cmd.index("--version-file") + 1])
        self.assertEqual(path.parent, self.stage)
        self.assertTrue(path.is_file())
        for flag in ("--onefile", "--windowed", "--noupx", "--clean"):
            self.assertIn(flag, cmd)
        assets = [cmd[i + 1] for i, arg in enumerate(cmd) if arg in ("--add-data", "--add-binary")]
        self.assertFalse(any(str(path) in item for item in assets))
        self.assertIn(f"{self.stage / 'nv_encode.exe'}:bin/nvenc", assets)
        self.assertIn(f"{self.stage / 'pv_apply.exe'}:bin/update", assets)
        self.assertIn(f"{build_exe.ROOT / 'nvcodec' / 'LICENSE.txt'}:bin/nvenc", assets)
        for name in build_exe.ET_BINARIES:
            self.assertIn(f"{build_exe.ROOT / 'bin' / 'easytier' / name}:bin/easytier", assets)
        with self.assertRaises(FileNotFoundError):
            build_exe._build_command(self.stage, self.stage / "missing.dll")

    def test_version_strings_and_fixed_numbers_match_shared_identity(self):
        path = build_exe._write_version_file(self.stage)
        tree = ast.parse(path.read_text(encoding="utf-8"), mode="eval")
        self.assertEqual(tree.body.func.id, "VSVersionInfo")
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        fixed = next(node for node in calls if node.func.id == "FixedFileInfo")
        self.assertEqual({kw.arg: ast.literal_eval(kw.value) for kw in fixed.keywords},
                         {"filevers": FILE_VERSION, "prodvers": FILE_VERSION})
        self.assertEqual(len(FILE_VERSION), 4)
        self.assertTrue(all(0 <= part <= 65535 for part in FILE_VERSION))
        self.assertEqual(".".join(map(str, FILE_VERSION)), VERSION + ".0" * (3 - VERSION.count(".")))
        fields = {node.args[0].value: node.args[1].value for node in calls if node.func.id == "StringStruct"}
        self.assertEqual(fields, {
            "CompanyName": PRODUCT_NAME, "FileDescription": PRODUCT_NAME, "ProductName": PRODUCT_NAME,
            "InternalName": "PureViewRemote", "OriginalFilename": "PureViewRemote.exe",
            "FileVersion": ".".join(map(str, FILE_VERSION)), "ProductVersion": VERSION,
        })
        table = next(node for node in calls if node.func.id == "StringTable")
        translation = next(node for node in calls if node.func.id == "VarStruct")
        self.assertEqual(table.args[0].value, "040904B0")
        self.assertEqual(ast.literal_eval(translation.args[1]), [0x0409, 1200])

    @unittest.skipUnless(sys.platform == "win32", "PyInstaller uses the Windows DWORD layout")
    def test_pyinstaller_serializes_windows_version_resource(self):
        from PyInstaller.utils.win32.versioninfo import load_version_info_from_text_file

        info = load_version_info_from_text_file(build_exe._write_version_file(self.stage))
        data = info.toRaw()
        self.assertEqual(int.from_bytes(data[:2], "little"), len(data))
        self.assertIn(PRODUCT_NAME.encode("utf-16le"), data)
        self.assertIn("PureViewRemote.exe".encode("utf-16le"), data)
