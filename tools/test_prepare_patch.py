"""Verify release selection using only temporary local commits and tags."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools import prepare_patch as prep


class PreparePatchTests(unittest.TestCase):
    def git(self, *args):
        prep.git("-c", "user.name=Test", "-c", "user.email=test@example.org", *args)

    def put(self, filename, text):
        file = prep.ROOT / filename
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(text, encoding="utf-8")
        self.git("add", filename)

    def snapshot(self, tag):
        self.git("commit", "-qm", tag)
        self.git("tag", tag)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = patch.object(prep, "ROOT", Path(folder.name))
        self.addCleanup(root.stop)
        root.start()
        self.git("init", "-q")
        self.put(prep.WINDOWS, 'VERSION = "2.8.7"\n')
        self.put(prep.ANDROID, "    versionCode 20807\n    versionName '2.8.7'\n")
        self.snapshot("v2.8.7")

    def test_documentation_ci_and_tests_do_not_bump_versions(self):
        for path in ("README.md", ".github/workflows/windows.yml", "android/README.md",
                     "android/app/src/test/Test.java", "pureview-remote/ONEDRIVE.md",
                     "pureview-remote/tests/test_host.py", "pureview-remote/screenshots/example.png"):
            self.put(path, "change")
        self.assertEqual(prep.prepare(), {})

    def test_same_numbers_can_ship_on_separate_commits_then_diverge(self):
        self.put("android/app/src/main/java/Fix.java", "one")
        with patch("builtins.print") as output:
            first = prep.prepare()
            output.assert_called_once_with("Android: android-v2.8.8")
        self.assertEqual(set(first), {prep.ANDROID})
        self.assertIn("versionCode 20808", first[prep.ANDROID][1])
        self.put(prep.ANDROID, first[prep.ANDROID][1])
        self.snapshot("android-v2.8.8")
        self.put("pureview-remote/gui_app.py", "two")
        with patch("builtins.print") as output:
            second = prep.prepare()
            output.assert_called_once_with("Windows: v2.8.8")
        self.assertEqual(second, {prep.WINDOWS: ("2.8.8", 'VERSION = "2.8.8"\n')})
        self.put("android/app/src/main/java/Fix.java", "three")
        with patch("builtins.print") as output:
            prep.prepare()
            output.assert_any_call("Android: android-v2.8.9")
            output.assert_any_call("Windows: v2.8.8")

    def test_combined_build_uses_one_tag(self):
        self.put("android/app/src/main/res/drawable/logo.xml", "logo")
        self.put("pureview-remote/web/app.js", "change")
        with patch("builtins.print") as output:
            self.assertEqual(set(prep.prepare()), {prep.WINDOWS, prep.ANDROID})
            output.assert_any_call("Windows: v2.8.8")
            output.assert_any_call("Android: v2.8.8")
