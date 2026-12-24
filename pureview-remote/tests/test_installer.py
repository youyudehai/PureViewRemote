"""Offline checks for the per-user Inno Setup wrapper around the portable EXE."""
import configparser
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import build_installer as installer
from version_info import FILE_VERSION, VERSION


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.stage = Path(self.enterContext(TemporaryDirectory(prefix="PureView Installer ")))
        self.setup = self.stage / installer.SETUP.name
        self.target = self.stage / "Test Install"
        self.exe = self.stage / installer.EXE.name
        self.exe.write_bytes(b"tested executable")
        self.enterContext(patch.object(installer, "EXE", self.exe))

    def test_package_ships_only_the_verified_binary_without_autostart_or_elevation(self):
        script = (installer.ROOT / "installer.iss").read_text(encoding="utf-8-sig")
        settings = configparser.ConfigParser(interpolation=None)
        settings.read_string(script.split("[Tasks]")[0])
        setup = settings["Setup"]
        self.assertEqual(setup["OutputBaseFilename"] + ".exe", self.setup.name)
        self.assertEqual(setup["AppId"] + "_is1", installer.UNINSTALL_KEY.split("\\")[-1])
        self.assertEqual(setup["PrivilegesRequired"], "lowest")
        self.assertEqual(setup["DefaultDirName"], r"{localappdata}\Programs\PureViewRemote")
        self.assertEqual(setup["CloseApplications"], "no")
        self.assertEqual(setup["RestartApplications"], "no")
        self.assertEqual(setup["AppVersion"], "{#ReleaseVersion}")
        self.assertEqual(setup["VersionInfoVersion"], "{#FixedVersion}")
        self.assertEqual(script.split("[Files]")[1].split("[Icons]")[0].strip(),
                         r'Source: "dist\PureViewRemote.exe"; DestDir: "{app}"')
        for section in ("[Run]", "[UninstallRun]", "[UninstallDelete]", "[Registry]"):
            self.assertNotIn(section, script)
        command = installer._compile_command(Path("ISCC.exe"), self.stage)
        self.assertIn(f"/O{self.stage}", command)
        self.assertIn(f"/DReleaseVersion={VERSION}", command)
        self.assertIn("/DFixedVersion=" + ".".join(map(str, FILE_VERSION)), command)

    def test_smoke_check_surfaces_payload_mismatch_and_uninstalls_even_on_failure(self):
        for same in (True, False):
            target = self.target / str(same)
            uninstall = target / "unins000.exe"
            installed = target / self.exe.name

            def run(args, **kwargs):
                self.assertIn("/NORESTART", args)
                self.assertTrue(kwargs["check"])
                if args[0] == str(self.setup):
                    self.assertIn(f"/DIR={target}", args)
                    self.assertIn("/NOICONS", args)
                    self.assertIn("/MERGETASKS=!desktopicon", args)
                    target.mkdir(parents=True)
                    installed.write_bytes(self.exe.read_bytes() if same else b"wrong")
                    uninstall.touch()
                else:
                    self.assertEqual(args[0], str(uninstall))
                    installed.unlink()
                    uninstall.unlink()

            def registry():
                return (target, VERSION) if uninstall.exists() else None

            with patch.object(installer.subprocess, "run", run), patch.object(installer, "_registration", registry):
                if same:
                    installer._smoke_test(self.setup, target)
                else:
                    with self.assertRaisesRegex(RuntimeError, "payload"):
                        installer._smoke_test(self.setup, target)
            self.assertFalse(uninstall.exists())
            self.assertFalse(installed.exists())

    def test_smoke_test_refuses_to_touch_an_existing_installation(self):
        with patch.object(installer, "_registration", return_value=(self.stage, VERSION)), \
                patch.object(installer.subprocess, "run") as run:
            self.assertRaises(RuntimeError, installer._smoke_test, self.setup, self.target)
            run.assert_not_called()
