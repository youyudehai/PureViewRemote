"""Offline download, staging and restart tests. The build also runs pv_apply's self-test."""
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.request

import app_upgrade as upgrade
from windows_update import download_url


class Response(io.BytesIO):
    status = 200

    def __init__(self, data, url="", headers=None):
        super().__init__(data)
        self.url = url
        self.headers = headers or {}

    def geturl(self):
        return self.url


class TestUpgrade(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.target = self.root / "便携 (1).exe"
        self.target.write_bytes(b"current")
        self.tag = "v3.5.7"
        self.url = download_url(self.tag)
        self.data = b"abc" * 100000
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.asset = dict(name="PureViewRemote.exe", size=len(self.data), state="uploaded",
                          browser_download_url=self.url, digest="sha256:" + self.digest)
        self.release = dict(tag_name=self.tag, draft=False, prerelease=False, assets=[self.asset])
        self.response = Response(self.data)
        self.cancel = threading.Event()
        self.progress = Mock()
        self.enterContext(patch.object(upgrade, "FILE_VERSION", (3, 5, 6, 0)))
        self.enterContext(patch.object(upgrade, "_target", return_value=self.target))
        self.enterContext(patch.object(urllib.request, "build_opener")).return_value.open.side_effect = self.open
        self.enterContext(patch.dict(upgrade._pending, {}, clear=True))

    def open(self, request, timeout):
        self.assertFalse(request.has_header("Authorization"))
        if request.full_url == self.url:
            return self.response
        self.assertEqual(request.full_url, "https://api.github.com/repos/youyudehai/PureViewRemote/releases/tags/" + self.tag)
        return Response(json.dumps(self.release).encode(), request.full_url)

    def download(self):
        return upgrade.download_update(self.tag, self.progress, self.cancel)

    def unchanged(self):
        self.assertEqual(self.target.read_bytes(), b"current")
        self.assertFalse(list(self.root.glob(".pv-update-*")))
        self.assertFalse(upgrade._pending)

    def test_handoff_only_after_complete_download(self):
        helper = self.root / "bin" / "update" / "pv_apply.exe"
        helper.parent.mkdir(parents=True)
        helper.write_bytes(b"helper")
        with patch.object(upgrade, "_check_product") as check:
            path = self.download()
        check.assert_called_once_with(path, self.tag)
        self.assertEqual(path.read_bytes(), self.data)
        self.progress.assert_called_with(len(self.data), len(self.data))
        with patch.object(upgrade, "_handoff") as handoff, patch.object(upgrade, "RESOURCE_DIR", self.root):
            upgrade.apply_update(path)
            handoff.assert_called_once_with(path.parent, self.digest)
            self.assertEqual((path.parent / helper.name).read_bytes(), helper.read_bytes())
            with self.assertRaises(ValueError):
                upgrade.apply_update(path)
        self.assertEqual(self.target.read_bytes(), b"current")
        upgrade.discard_update(path)
        self.assertTrue(path.exists())  # helper owns it now

    def test_reject_unverified_stage_and_keep_backup(self):
        with patch.object(upgrade, "_check_product"):
            path = self.download()
        with self.assertRaises(ValueError):
            upgrade.apply_update(path.with_name("different.bin"))
        backup = path.parent / "previous.exe"
        backup.write_bytes(b"old")
        upgrade.discard_update(path)
        self.assertFalse(path.exists())
        self.assertEqual(backup.read_bytes(), b"old")

    def test_reject_bad_releases_before_downloading(self):
        for change in (dict(draft=True), dict(prerelease=True), dict(tag_name="v3.6.1"),
                       dict(assets=[self.asset] * 2)):
            with self.subTest(change=change), patch.dict(self.release, change), self.assertRaises(ValueError):
                self.download()
        for change in (dict(size=True), dict(size=upgrade._MAX_EXE + 1), dict(digest=""),
                       dict(state="pending"), dict(browser_download_url="https://example.org/a.exe")):
            with self.subTest(change=change), patch.dict(self.asset, change), self.assertRaises(ValueError):
                self.download()
        for tag in ("v3.5.6", "v1.0", "v3.6.0/extra"):
            with self.assertRaises(ValueError):
                upgrade._asset(tag)
        self.progress.assert_not_called()
        self.unchanged()

    def test_incomplete_corrupt_and_wrong_product(self):
        for data in (self.data[:-1], self.data + b"1", b"X" + self.data[1:], self.data):
            self.response = Response(data)
            with self.assertRaises(ValueError):
                self.download()
            self.unchanged()
        self.response = Response(self.data, headers={"Content-Length": "10"})
        with self.assertRaises(ValueError):
            self.download()
        self.unchanged()

    def test_cancel_midstream(self):
        self.progress.side_effect = lambda n, size: self.cancel.set() if n > 0 else None
        with self.assertRaises(InterruptedError):
            self.download()
        self.unchanged()

    def test_download_redirects(self):
        def redirect(url):
            return upgrade._AssetsOnly().redirect_request(urllib.request.Request(self.url), None, 302, "", {}, url)
        for url in ("http://objects.githubusercontent.com/file", "https://example.org",
                    "https://release-assets.githubusercontent.com.evil.invalid/file"):
            with self.assertRaises(ValueError):
                redirect(url)
        url = "https://release-assets.githubusercontent.com/file"
        self.assertEqual(redirect(url).full_url, url)

    def test_only_signal_matching_stage_after_gui_is_ready(self):
        stage = self.root / (".pv-update-" + "a" * 24)
        stage.mkdir()
        with (patch.object(upgrade, "is_frozen", return_value=True),
              patch.object(upgrade.sys, "executable", str(self.target)),
              patch.object(upgrade, "_registered") as register,
              patch.object(threading, "Thread"), patch.dict(os.environ, {upgrade._READY: "../test"})):
            upgrade.confirm_startup()
            register.assert_not_called()
            os.environ[upgrade._READY] = stage.name
            upgrade.confirm_startup()
            self.assertTrue((stage / "started").exists())
            register.assert_called_once_with(refresh=True)
            self.assertNotIn(upgrade._READY, os.environ)

    def test_edition(self):
        with patch.object(upgrade, "is_frozen", return_value=False):
            self.assertEqual(upgrade.edition(), "源码版")
        with patch.object(upgrade, "is_frozen", return_value=True), patch.object(upgrade, "_registered") as check:
            check.return_value = True
            self.assertEqual(upgrade.edition(), "安装版")
            check.return_value = False
            self.assertEqual(upgrade.edition(), "便携版")
