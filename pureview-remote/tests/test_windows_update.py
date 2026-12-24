"""Offline release selection, local cooldown and Windows launcher interactions."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, call, patch

import windows_update as updates


def release(tag, name="PureViewRemote.exe", **options):
    url = f"https://github.com/youyudehai/PureViewRemote/releases/download/{tag}/{name}"
    asset = dict(name=name, state="uploaded", size=100, browser_download_url=url)
    return dict(tag_name=tag, assets=[asset], draft=False, prerelease=False) | options


class WindowsUpdateTests(unittest.TestCase):
    def test_numeric_order_filters_android_incomplete_and_preview_releases(self):
        items = [release("android-v9.0"), release("v8.0", "PureViewRemote.apk"),
                 release("v12.1", prerelease=True), release("v19.0", draft=True),
                 release("v11.1-beta"), release("v2.10"), release("v2.9.9"), release("v2.10.1")]
        with patch.object(updates, "_page", return_value=items), patch.object(updates, "FILE_VERSION", (2, 10, 0, 0)):
            self.assertEqual(updates.latest_windows(), "v2.10.1")
            self.assertTrue(updates.Update("v2.10.1", 1).available)
            self.assertFalse(updates.Update("v2.10", 1).available)
            self.assertFalse(updates.Update("v2.10.0", 1).available)
            self.assertFalse(updates.Update("v2.9.999", 1).available)

    def test_full_ineligible_pages_are_skipped_with_a_limit(self):
        android = [release("android-v9.0", "PureViewRemote.apk")] * 20
        with patch.object(updates, "_page", side_effect=[android, [release("v1.4")]]) as get:
            self.assertEqual(updates.latest_windows(), "v1.4")
            self.assertEqual(get.call_args_list, [call(1), call(2)])
        with patch.object(updates, "_page", return_value=android) as get:
            self.assertRaises(ValueError, updates.latest_windows)
            self.assertEqual(get.call_count, 3)

    def test_no_external_downloads_or_unpublished_assets(self):
        for tag in ("android-v1.2", "v1.2/other", "v1.2\n", "v1.02", "v1.99999", "v１.2", None, 1):
            self.assertRaises(ValueError, updates.download_url, tag)
        for changes in (dict(name="PureViewRemote.apk"), dict(size=True), dict(size=0),
                        dict(state="starter"), dict(browser_download_url=updates.download_url("v1.2.1")),
                        dict(browser_download_url="https://example.org/PureViewRemote.exe")):
            item = release("v1.2")
            item["assets"][0].update(changes)
            self.assertFalse(updates._windows_tag(item))
        for item in ({}, None, release("v1.2", draft=0), release("v1.2", assets=[1])):
            self.assertFalse(updates._windows_tag(item))

    def test_fixed_endpoint_and_bounded_input(self):
        url = "https://api.github.com/repos/youyudehai/PureViewRemote/releases?per_page=20&page=2"
        response = MagicMock(status=200)
        response.geturl.return_value = url
        with patch.object(updates.urllib.request, "build_opener") as build:
            opener = build.return_value
            opener.open.return_value.__enter__.return_value = response
            response.read.return_value = b"[]"
            self.assertEqual(updates._page(2), [])
            args, kwargs = opener.open.call_args
            self.assertEqual(args[0].full_url, url)
            self.assertFalse(args[0].has_header("Authorization"))
            self.assertEqual(kwargs["timeout"], 5)
            response.read.assert_called_once_with(updates._MAX_BYTES + 1)
            for payload in (b"{}", b"x", b"[" + b" " * updates._MAX_BYTES + b"]"):
                response.read.return_value = payload
                self.assertRaises(ValueError, updates._page, 2)
            response.geturl.return_value = "https://example.org"
            response.read.return_value = b"[]"
            self.assertRaises(ValueError, updates._page, 2)

    def test_daily_cooldown_defer_and_manual_check(self):
        with TemporaryDirectory() as folder, patch.object(updates, "_CACHE", Path(folder) / "updates"), \
                patch.object(updates.time, "time", return_value=200_000) as clock, \
                patch.object(updates, "latest_windows", return_value="v2.12") as get:
            result = updates.check()
            self.assertEqual(result.tag, "v2.12")
            updates.Update(result.tag, result.checked, True).save()
            clock.return_value += 86399
            self.assertTrue(updates.check().later)
            get.assert_called_once_with()
            clock.return_value += 1
            self.assertFalse(updates.check().later)
            self.assertEqual(get.call_count, 2)
            updates.check(manual=True)
            self.assertEqual(get.call_count, 3)
            for invalid in (b"none", b"[]", json.dumps(dict(tag="v1.0?bad", checked=clock.return_value)).encode()):
                updates._CACHE.write_bytes(invalid)
                self.assertEqual(updates.check().tag, "v2.12")
            self.assertEqual(get.call_count, 6)
