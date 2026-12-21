"""Offline tests for the desktop's local and account profiles."""
from __future__ import annotations

import gc
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

import account_profile as profile
from appearance import apply_theme
from desktop_widgets import Action, CARD, SECONDARY
from tests import destroy_tk_root


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.home)))

    def picture(self):
        photo = self.home / "original-private-name.jpg"
        image = Image.new("RGB", (3000, 2400), "blue")
        image.paste("red", (0, 0, 1500, 2400))
        exif = Image.Exif()
        exif[274] = 6  # Rotated camera image, red half should display at the top.
        exif[270] = "sensitive-example"
        image.save(photo, exif=exif)
        return photo

    def test_nickname_rejects_empty_hidden_and_oversized_names(self):
        self.assertEqual(profile.nickname("  客厅 👩‍💻　"), "客厅 👩‍💻")
        self.assertEqual(profile.nickname("名" * 20), "名" * 20)
        for bad in ("\t", " ", "\u200d", "\u202eA", "\u2028", "名\n字", "\ud800", "a" * 21, None):
            with self.assertRaises(ValueError):
                profile.nickname(bad)

    def test_photo_corrected_and_saved_only_as_private_pixels(self):
        self.assertEqual(profile.load_profile(), profile.Profile())
        picture = profile.thumbnail(self.picture())
        self.assertEqual(picture.size, (384, 384))
        self.assertEqual(picture.getexif(), {})
        self.assertGreater(picture.getpixel((192, 60))[0], 240)
        self.assertGreater(picture.getpixel((192, 320))[2], 240)
        profile.save_profile(profile.Profile("主机", picture))
        path = profile._path()
        self.assertEqual(path.parent, self.home / "PureViewRemote")
        self.assertLess(path.stat().st_size, profile._PROFILE_LIMIT)
        for marker in (b"sensitive-example", b"original-private-name"):
            self.assertNotIn(marker, path.read_bytes())
        restored = profile.load_profile()
        self.assertEqual(restored.nickname, "主机")
        self.assertEqual(restored.photo.tobytes(), picture.tobytes())
        profile.save_profile(profile.Profile())
        self.assertEqual(profile.load_profile(), profile.Profile())
        self.assertLess(path.stat().st_size, 128)

    def test_oversized_malformed_or_animated_input_does_not_replace_profile(self):
        path = self.home / "fake.png"
        profile.save_profile(profile.Profile("未修改"))
        path.write_bytes(b"not a picture")
        with self.assertRaises(OSError):
            profile.thumbnail(path)
        Image.new("RGB", (16385, 1)).save(path)
        with self.assertRaises(ValueError):
            profile.thumbnail(path)
        with path.open("wb") as file:
            file.truncate(profile._INPUT_LIMIT + 1)
        with self.assertRaises(ValueError):
            profile.thumbnail(path)
        Image.new("RGB", (16, 16)).save(path, save_all=True, append_images=[Image.new("RGB", (16, 16), "red")])
        with self.assertRaises(ValueError):
            profile.thumbnail(path)
        self.assertEqual(profile.load_profile().nickname, "未修改")

    def test_interrupted_save_and_malformed_local_data(self):
        original = profile.save_profile(profile.Profile("原昵称"))
        path = profile._path()
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            profile.save_profile(profile.Profile("新昵称"))
        self.assertEqual(profile.load_profile(), original)
        self.assertEqual(list(path.parent.iterdir()), [path])
        for data in (b"{", b'{"nickname":"ok","rgb":"YQ=="}', b"0" * (profile._PROFILE_LIMIT + 1)):
            path.write_bytes(data)
            with self.assertRaises(ValueError):
                profile.load_profile()

    def card(self):
        gc.collect()
        root = tk.Tk()
        self.addCleanup(destroy_tk_root, root)
        root.geometry("232x90")
        root.configure(bg=CARD)
        root.report_callback_exception = Mock()
        center = SimpleNamespace(state=SimpleNamespace(mode=""), show=Mock())
        app = SimpleNamespace(root=root, _device_center=center, _devices=Mock(return_value=center), _px=round)
        app._action = lambda *a, **kw: Action(*a, family="Microsoft YaHei UI", **kw)
        app._caption = lambda parent, text, size=9, bold=False, fg=SECONDARY, **kw: tk.Label(
            parent, text=text, bg=parent["bg"], fg=fg, **kw)
        card = profile.build_profile(app, root)
        card.pack(fill="x")

        def settle():
            deadline = time.monotonic() + 5
            root.update()
            while not card.loaded or card.timer is not None or card.cloud_timer is not None:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
                root.update()
            root.report_callback_exception.assert_not_called()

        settle()
        return card, settle

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_edit_cancel_save_reset_sign_in_and_theme_do_not_change_each_other(self):
        card, settle = self.card()
        app = card.app
        root, center = app.root, app._device_center
        self.assertIn("未登录", card.status[0])
        card.edit()
        editor = card.dialog
        editor.entry.delete(0, "end")
        editor.entry.insert(0, "工作站")
        apply_theme(root, "light")
        self.assertEqual(editor.entry.get(), "工作站")
        with patch.object(profile.filedialog, "askopenfilename", return_value=""):
            editor.choose()
        self.assertIsNone(editor.photo)
        editor.cancel()
        self.assertFalse(profile._path().exists())
        card.edit()
        editor = card.dialog
        source = self.picture()
        editor.entry.delete(0, "end")
        editor.entry.insert(0, "工作站")
        with patch.object(profile.filedialog, "askopenfilename", return_value=str(source)):
            editor.choose()
        settle()
        self.assertIsNotNone(editor.photo)
        self.assertFalse(profile._path().exists())
        threads = []
        save = profile.save_profile

        def record(value):
            threads.append(threading.current_thread())
            return save(value)

        with patch.object(profile, "save_profile", side_effect=record):
            editor.save_btn.invoke()
            settle()
        self.assertIsNot(threads[0], threading.current_thread())
        self.assertIsNone(card.dialog)
        self.assertEqual(card.value.nickname, "工作站")
        self.assertIsNotNone(profile.load_profile().photo)
        center.state.mode = "account_folder"
        card.refresh()
        self.assertNotIn("已登录", card.status[0])
        center.state.mode = "account_graph"
        card.refresh()
        self.assertIn("已登录", card.status[0])
        app._devices.assert_not_called()
        card.edit()
        card.dialog.reset_btn.invoke()
        card.dialog.reset_name.invoke()
        card.dialog.save_btn.invoke()
        settle()
        self.assertEqual(profile.load_profile(), profile.Profile())
        self.assertEqual(center.state.mode, "account_graph")
        card.edit()
        card.dialog.account.invoke()
        center.show.assert_called_once()
        root.report_callback_exception.assert_not_called()

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_cloud_draft_never_auto_uploads_local_or_copies_cloud_to_disk(self):
        local = profile.save_profile(profile.Profile("本机", profile.thumbnail(self.picture())))
        disk = profile._path().read_bytes()
        card, settle = self.card()
        cloud = Mock()
        cloud.profile.return_value = None
        cloud.publish_profile.side_effect = lambda record, tag: profile.ProfileRecord(
            record.nickname, record.avatar, '"v1"')
        with patch.object(profile, "ProfileCloud", return_value=cloud):
            card.session(SimpleNamespace(graph_login=("owner",)))
            settle()
        self.assertEqual(card.value.nickname, "本机")
        cloud.publish_profile.assert_not_called()
        card.edit()
        editor = card.dialog
        self.assertIsNone(editor.photo)
        self.assertEqual(editor.entry.get(), profile.Profile().nickname)
        editor.local_btn.invoke()
        self.assertEqual(editor.entry.get(), "本机")
        cloud.publish_profile.assert_not_called()
        editor.save_btn.invoke()
        settle()
        new, expected = cloud.publish_profile.call_args.args
        self.assertIsNone(expected)
        self.assertLessEqual(len(new.avatar), 45000)
        self.assertEqual(profile._decode(new).photo.size, (192, 192))
        card.edit()
        card.dialog.default_name()
        card.dialog.save_btn.invoke()
        settle()
        changed, tag = cloud.publish_profile.call_args.args
        self.assertEqual(tag, '"v1"')
        self.assertEqual(changed.avatar, new.avatar)
        self.assertEqual(profile._path().read_bytes(), disk)
        card.session()
        self.assertEqual(card.value.nickname, local.nickname)
        self.assertIsNone(card.remote)

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_removal_switch_and_late_results_cannot_cross_accounts(self):
        profile.save_profile(profile.Profile("本机"))
        card, settle = self.card()
        first, second = Mock(), Mock()
        old = SimpleNamespace(graph_login=("user-a",))
        new = SimpleNamespace(graph_login=("user-b",))
        first.profile.return_value = profile.ProfileRecord("账号甲", etag='"a"')
        second.profile.return_value = profile.ProfileRecord("账号乙", etag='"b"')
        started, release, returned = threading.Event(), threading.Event(), threading.Event()

        def slow_save(record, tag):
            started.set()
            release.wait(5)
            returned.set()
            return record

        first.publish_profile.side_effect = slow_save
        with patch.object(profile, "ProfileCloud", side_effect=[first, second]):
            card.session(old)
            settle()
            self.assertEqual(card.value.nickname, "账号甲")
            card.edit()
            card.dialog.save_btn.invoke()
            self.assertTrue(started.wait(2))
            card.session(new)
            self.assertIsNone(card.dialog)
            self.assertEqual(card.value.nickname, "本机")
            release.set()
            self.assertTrue(returned.wait(2))
            settle()
        self.assertEqual(card.value.nickname, "账号乙")
        second.publish_profile.assert_not_called()
        card.session()
        self.assertEqual(card.value.nickname, "本机")
        self.assertIsNone(card.record)

    @unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
    def test_conflict_requires_explicit_reload_and_no_automatic_writes(self):
        card, settle = self.card()
        cloud = Mock()
        cloud.profile.side_effect = [profile.ProfileRecord("旧名", etag='"a"'),
                                     profile.ProfileRecord("新名", etag='"b"'), None]
        cloud.publish_profile.side_effect = profile.ProfileConflict()
        service = SimpleNamespace(graph_login=("owner",))
        with patch.object(profile, "ProfileCloud", return_value=cloud):
            card.session(service)
            settle()
        card.edit()
        editor = card.dialog
        editor.save_btn.invoke()
        settle()
        self.assertIn("其他设备", editor.note["text"])
        editor.save()
        cloud.publish_profile.assert_called_once()
        editor.retry.invoke()
        settle()
        self.assertEqual(editor.entry.get(), "新名")
        editor.cancel()
        card.session(service, refresh=True)
        settle()
        self.assertEqual(card.value, profile.Profile())
        self.assertFalse(profile._path().exists())
