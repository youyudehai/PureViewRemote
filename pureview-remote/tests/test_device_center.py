"""Real Tk interactions with temporary local profiles and a simulated OneDrive client."""
import gc
import os
from pathlib import Path
import queue
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from cloud_sync import LocalProfile, Snapshot, SyncService
from config import AppConfig
from tests import desktop_imports, destroy_tk_root
from version_info import MICROSOFT_CLIENT_ID

FIRST, OTHER = "12345678", "87654321"


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class DeviceCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with desktop_imports():
            import gui_app
        cls.module = gui_app

    def setUp(self):
        # Earlier test cases can leave cycles holding a destroyed Tcl
        # interpreter. Finalize them here, before any new sync thread starts.
        gc.collect()
        module = self.module
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("account_profile._path", return_value=self.folder / "state" / "profile.json"))
        self.enterContext(patch("onedrive_folder.discover_roots", return_value=[self.folder]))
        self.roots = self.enterContext(patch("cloud_sync.discover_roots", return_value=[self.folder]))
        if os.name != "nt":
            self.enterContext(patch("cloud_sync._dpapi", side_effect=lambda data, protect: data[::-1]))
        self.enterContext(patch.object(module, "read_theme", return_value="dark"))
        gui = self.gui = module.PureViewGUI.__new__(module.PureViewGUI)
        gui.config = AppConfig(device_id=FIRST)
        gui.config.ensure_secrets()
        gui.root = module.tk.Tk()
        self.addCleanup(destroy_tk_root, gui.root)
        gui.root.geometry("960x688")
        gui.root.report_callback_exception = Mock()
        gui.show_pin = gui._exiting = gui._changing_access = False
        gui.client_tunnel = gui._approval_window = None
        gui.host, gui.tray = Mock(), Mock()
        gui._build_ui()
        gui.root.update()
        self.center = gui._devices()
        self.center.service.local = LocalProfile(self.folder / "state" / "onedrive.bin")
        self.addCleanup(self.stop_center)

    def stop_center(self):
        # The last offline marker may still be open when TemporaryDirectory
        # cleans up on Windows. Wait here only, never in the real Tk loop.
        self.center.stop()
        worker = self.center._presence._worker
        if worker is not None:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

    def tearDown(self):
        self.gui.root.report_callback_exception.assert_not_called()

    def drain(self):
        until = time.monotonic() + 8
        while self.center.busy and time.monotonic() < until:
            self.gui.root.update()
            time.sleep(.01)
        self.gui.root.update()
        self.assertFalse(self.center.busy)

    def assert_account_notice(self):
        def labels(parent):
            for child in parent.winfo_children():
                if isinstance(child, self.module.tk.Label):
                    yield child["text"]
                yield from labels(child)
        text = " ".join(labels(self.center.body))
        for phrase in ("同一微软账号", "直接控制本机", "暂停服务", "退出账号"):
            self.assertIn(phrase, text)
        self.assertFalse(any("同账号" in button._text for button in self.center.controls))

    def test_presence_changes_only_the_badge_and_sidebar(self):
        g, dc = self.gui, self.center
        dc.started = True
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        dc.show()
        dc.search.set("工作")
        dc._filter()
        label = dc._presence_labels[OTHER]
        self.assertIn("未知", label["text"])
        with patch.object(g, "_refresh_device_status") as refresh, patch.object(dc, "_render") as render, \
                patch.object(dc, "device_status", return_value="online") as status:
            dc._refresh_presence()
            dc._refresh_presence()
            refresh.assert_called_once()
            self.assertIn("在线", label["text"])
            status.return_value = "offline"
            dc._refresh_presence()
            self.assertIn("离线", label["text"])
            self.assertEqual(dc.search.get(), "工作")
            self.assertIs(dc._presence_labels[OTHER], label)
            def check():
                dc.service.state = Snapshot("account_graph", "owner", dict(dc.state.items), checked=time.time())
            dc._run("refresh", check, "刷新")
            self.drain()
            self.assertNotIn("尚未完成", dc._checked_label["text"])
            self.assertIs(dc._presence_labels[OTHER], label)
            render.assert_not_called()
            dc.close()
            self.assertFalse(dc._presence_labels)

    def test_online_profile_follows_directory_refresh_and_is_cleared_before_unlink(self):
        from profile_cloud import ProfileRecord

        dc, card = self.center, self.gui.profile
        dc.started = True
        cloud = Mock()
        cloud.profile.side_effect = [ProfileRecord("云端昵称", etag='"v1"'), ProfileRecord("已修改", etag='"v2"')]

        def enroll():
            dc.service._data = dict(mode="account_graph", writer="install", identity="test",
                                    location="client", cache="offline")
            dc.service.state = Snapshot("account_graph", "fixture", {FIRST: "电脑"})

        def settle():
            self.drain()
            deadline = time.monotonic() + 5
            while card.cloud_timer is not None:
                self.assertLess(time.monotonic(), deadline)
                self.gui.root.update()
                time.sleep(.01)

        def clear():
            dc.service.state = Snapshot()
            dc.service._data = None

        with patch("account_profile.ProfileCloud", return_value=cloud) as factory, \
                patch.object(dc, "update_presence"), patch.object(dc.monitor, "update"), \
                patch.object(dc.service, "refresh"), patch.object(dc.service, "unlink", side_effect=clear), \
                patch("device_center.messagebox.askyesno", return_value=True):
            dc._run("setup", enroll, "登录")
            settle()
            self.assertEqual(card.value.nickname, "云端昵称")
            dc.refresh(automatic=True)
            settle()
            self.assertEqual(card.value.nickname, "已修改")
            factory.assert_called_once_with(dc.service)
            dc._unlink()
            self.assertIsNone(card.cloud)
            self.assertEqual(card.value, card.local)
            settle()
            cloud.publish_profile.assert_not_called()

    def test_setup_refresh_read_other_writer_and_disconnect(self):
        g, dc = self.gui, self.center
        dc.start()
        self.drain()
        self.roots.assert_not_called()
        self.assertFalse(dc.service.local.path.exists())
        g.btn_devices.invoke()
        self.drain()
        dc._mode("account_folder")
        self.drain()
        self.assertEqual(dc.location.get(), str(self.folder))
        dc.label.set("书房")
        with patch("device_center.new_key", side_effect=AssertionError("account must not create a secret")):
            dc.submit.invoke()
            self.drain()
        self.assertEqual(dc.state.items, {FIRST: "书房"}, dc.error)
        self.assertTrue(dc.timer)
        self.assertTrue(dc.state.uses_account)
        self.assertNotIn("查看同步密钥", [button._text for button in dc.controls])
        dc._show_key()
        g.root.update()
        children = [c for c in dc.window.winfo_children() if isinstance(c, self.module.tk.Toplevel)]
        self.assertFalse(children)
        second = SyncService(OTHER, LocalProfile(self.folder / "other" / "onedrive.bin"))
        second.setup_account("account_folder", str(self.folder), "公司")
        dc.refresh()
        self.drain()
        self.assertEqual(dc.state.items[OTHER], "公司")
        for theme in ("light", "dark"):
            g._theme = theme
            g._paint_theme()
            dc.search.set("公司")
            dc._filter()
            g.root.update()
            self.assertEqual(len(dc.rows.winfo_children()), 1)
        with patch("device_center.messagebox.askyesno", return_value=True):
            dc._remove(OTHER)
            self.drain()
            second.refresh()
            self.assertNotIn(OTHER, second.state.items)
            dc._unlink()
            self.drain()
        self.assertFalse(dc.service.local.path.exists())
        self.assertTrue(second.local.path.exists())
        self.assertEqual(dc.state, Snapshot())
        self.assertFalse(dc.secret.get())
        g.host.stop.assert_not_called()

    def test_join_no_credentials_carry_over_and_no_implicit_connection(self):
        g, dc = self.gui, self.center
        g.btn_devices.invoke()
        self.drain()
        dc._mode("account_graph")
        dc._toggle_client()
        dc.app_id.set("")
        dc.submit.invoke()
        self.assertIn("ID", dc.error)
        dc._mode("shared")
        dc._switch(False)
        dc.submit.invoke()
        self.assertIn("目录", dc.error)
        with patch("device_center.filedialog.askdirectory", return_value=str(self.folder)):
            dc._select_directory()
        dc.secret.set("wrong")
        dc.submit.invoke()
        self.drain()
        self.assertTrue(dc.error)
        self.assertFalse(dc.state.mode)
        other = SyncService(OTHER, LocalProfile(self.folder / "other" / "onedrive.bin"))
        from cloud_directory import new_key
        other.setup("shared", str(self.folder), new_key(), "备用机", True)
        dc.secret.set(other.key())
        self.roots.reset_mock()
        with patch("onedrive_folder.discover_roots", side_effect=AssertionError("no OneDrive")):
            dc.submit.invoke()
            self.drain()
        self.roots.assert_not_called()
        self.assertEqual(dc.state.mode, "shared")
        dc._show_key()
        g.root.update()
        children = [c for c in dc.window.winfo_children() if isinstance(c, self.module.tk.Toplevel)]
        self.assertEqual(len(children), 1)
        children[0].destroy()
        self.assertEqual(dc.state.items[OTHER], "备用机")
        self.assertFalse(dc.secret.get())
        g.var_target_pin.set("previous-device-secret")
        with patch.object(g, "_on_connect_click") as click:
            dc._connect(FIRST)
            self.assertIsNotNone(dc.window)
            dc._connect(OTHER)
            self.assertIsNone(dc.window)
            self.assertEqual(g.var_target_id.get().replace(" ", ""), OTHER)
            self.assertFalse(g.var_target_pin.get())
            click.assert_not_called()
            g.config.recent_devices = [dict(device_id=OTHER, method="code")]
            with patch.object(g.config, "recall_device", return_value="fixture") as recall:
                dc._connect(OTHER)
                recall.assert_called_once_with(OTHER, "code")
                click.assert_called_once_with()
                self.assertEqual(g.var_target_pin.get(), "fixture")

    def test_old_directory_migration_requires_confirmation_and_switch_does_not_change_host(self):
        g, dc = self.gui, self.center
        from cloud_directory import new_key
        dc.service.setup("folder", str(self.folder), new_key(), "原电脑", True)
        g.btn_devices.invoke()
        self.drain()
        self.assertTrue(dc.state.legacy)
        self.assertIn("转为账号同步", [b._text for b in dc.controls])
        account_dir = self.folder / "PureView Remote - Account"
        with patch("device_center.messagebox.askyesno", return_value=False):
            dc._migrate()
        self.assertFalse(account_dir.exists())
        self.assertTrue(dc.state.legacy)
        with patch("device_center.messagebox.askyesno", return_value=True):
            dc._migrate()
            self.drain()
            self.assertTrue(dc.state.uses_account, dc.error)
            self.assertTrue(account_dir.exists())
            self.assertNotIn("查看同步密钥", [b._text for b in dc.controls])
            dc._unlink(switch=True)
            self.drain()
        self.assertEqual(dc.mode, "shared")
        self.assertFalse(dc.state.mode)
        self.assertFalse(dc.secret.get())
        self.assertTrue(account_dir.exists())
        g.host.change_access.assert_not_called()
        g.host.stop.assert_not_called()

    def test_key_setup_and_password_action_are_independent(self):
        g, dc = self.gui, self.center
        g.btn_devices.invoke()
        self.drain()
        dc._mode("shared")
        dc._switch(False)
        dc.secret.set("temporary-key")
        dc._mode("account_folder")
        self.drain()
        self.assertEqual(dc.secret.get(), "")
        with patch.object(g, "_set_password") as ask:
            dc.submit.invoke()
            self.drain()
            self.assertTrue(dc.state.uses_account)
            ask.assert_not_called()
            dc._password()
            ask.assert_called_once_with()
        self.assertIsNone(dc.window)

    def test_directory_work_does_not_block_tk_or_spawn_parallel_operations(self):
        dc = self.center
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow():
            started.set()
            release.wait(5)
            raise RuntimeError("sensitive raw provider detail")

        dc.start()
        self.drain()
        self.roots.side_effect = slow
        self.gui.btn_devices.invoke()
        dc._mode("account_folder")
        self.assertTrue(started.wait(1))
        probe = Mock()
        self.gui.root.after(0, probe)
        dc._discover()
        self.gui.root.update()
        probe.assert_called_once()
        self.roots.assert_called_once()
        self.assertTrue(dc.busy)
        dc.close()
        release.set()
        self.drain()
        self.assertTrue(dc.error)
        self.assertNotIn("sensitive", dc.error)
        self.assertIsNone(dc.window)

    def test_builtin_login_and_explicit_transfer_do_not_mix_profiles(self):
        g, dc = self.gui, self.center
        g.btn_devices.invoke()
        self.drain()
        self.assertEqual(dc.mode, "account_graph")
        self.assert_account_notice()
        self.roots.assert_not_called()
        self.assertFalse(dc.advanced)
        self.assertEqual(dc.app_id.get(), MICROSOFT_CLIENT_ID)
        with patch.object(dc.service, "setup_account") as setup:
            dc.submit.invoke()
            self.drain()
            setup.assert_called_once_with("account_graph", MICROSOFT_CLIENT_ID, dc.label.get())
        dc._toggle_client()
        dc.app_id.set("14850145-45a2-4ef6-a294-964288c1d362")
        dc._mode("graph")
        dc.submit.invoke()
        self.assertIn("ID", dc.error)
        dc._mode("account_graph")
        dc._toggle_client()
        self.assertEqual(dc.app_id.get(), MICROSOFT_CLIENT_ID)
        dc._mode("account_folder")
        self.drain()
        dc.submit.invoke()
        self.drain()
        self.assertEqual(dc.state.mode, "account_folder")
        preview = Mock(account="test@example.test", source=dc.state, additions=dc.state.items)
        with patch.object(dc.service, "preview_folder_transfer", return_value=preview), \
                patch.object(dc.service, "transfer_folder") as transfer, \
                patch("device_center.messagebox.askyesno", side_effect=[False, True]) as confirm:
            for approved in (False, True):
                next(b for b in dc.controls if b._text == "迁移到微软登录").invoke()
                self.drain()
                self.assertIn(preview.account, confirm.call_args.args[1])
                self.assertIn("直接控制本机", confirm.call_args.args[1])
                self.assertEqual(confirm.call_args.kwargs["default"], "no")
                if approved:
                    transfer.assert_called_once_with(preview)
                else:
                    transfer.assert_not_called()

    def wait_update(self):
        panel = self.gui._updates
        until = time.monotonic() + 5
        while (panel.busy or panel.transfer) and time.monotonic() < until:
            self.gui.root.update()
            time.sleep(.01)
        self.gui.root.update()
        self.assertFalse(panel.busy or panel.transfer)

    def windows_update(self):
        import windows_update as updates
        g = self.gui
        g.host.server = None
        g._quit = Mock()
        self.enterContext(patch.object(updates, "_CACHE", self.folder / "updates"))
        self.enterContext(patch.object(updates, "edition", return_value="便携版"))
        self.download = self.enterContext(patch.object(updates, "download_update", return_value=self.folder / "package.bin"))
        self.apply = self.enterContext(patch.object(updates, "apply_update"))
        self.discard = self.enterContext(patch.object(updates, "discard_update"))
        self.latest = self.enterContext(patch.object(updates, "latest_windows", return_value="v300.10.1"))
        self.addCleanup(g._updates.close)
        return g._updates

    def test_windows_update_badge_deferred_and_manual_download(self):
        import windows_update as updates
        g, dc = self.gui, self.center
        panel = self.windows_update()
        g.client_tunnel = Mock()
        panel.tick()
        self.assertFalse(panel.busy)
        g.client_tunnel = None
        g.host.server = Mock()
        panel.tick()
        self.assertFalse(panel.busy)
        g.host.server = None
        panel.tick()
        self.assertTrue(panel.busy)
        g.client_tunnel = Mock()
        self.wait_update()
        self.assertIsNone(panel.offer)
        g.client_tunnel = None
        panel.tick()
        g.root.update()
        self.assertTrue(panel.offer.winfo_ismapped())
        self.assertIn("v300.10.1", panel.offer._text)
        panel.offer.invoke()
        g.root.update()
        self.assertTrue(panel.get.winfo_ismapped())
        self.download.assert_not_called()
        panel.box.destroy()
        with patch.object(updates.Update, "save"):
            panel.later.invoke()
        g.root.update()
        self.assertFalse(panel.offer.winfo_ismapped())
        self.latest.assert_called_once_with()
        dc.about()
        g.root.update()
        body = dc._about.winfo_children()[0].winfo_children()[0]
        next(w for row in body.winfo_children() for w in row.winfo_children()
             if getattr(w, "_text", "") == "检查更新").invoke()
        panel.manual()
        self.wait_update()
        self.assertEqual(self.latest.call_count, 2)
        self.assertTrue(panel.get.winfo_ismapped())
        self.latest.side_effect = OSError("offline")
        panel.button.invoke()
        self.wait_update()
        self.assertIn("稍后", panel.status["text"])
        self.assertFalse(panel.get.winfo_ismapped())
        self.latest.side_effect = None
        self.latest.return_value = "v1.0"
        panel.button.invoke()
        dc._about.destroy()
        self.wait_update()
        self.assertIn("最新", panel.status["text"])
        self.assertFalse(panel.offer.winfo_ismapped())
        self.download.assert_not_called()

    def test_update_download_requires_click_and_restarts_when_idle(self):
        panel = self.windows_update()
        panel.show()
        self.wait_update()
        self.download.assert_not_called()
        self.assertIn("自动重启", panel.note["text"])
        panel.get.invoke()
        self.wait_update()
        self.assertEqual(self.download.call_args.args[0], self.latest.return_value)
        self.apply.assert_called_once_with(self.download.return_value)
        self.gui._quit.assert_called_once_with()
        self.assertFalse(self.gui.update_gate.enter())
        panel.close()
        self.discard.assert_not_called()

    def test_update_defers_if_host_busy_and_rechecks_on_confirmation(self):
        g, panel = self.gui, self.windows_update()
        panel.show()
        self.wait_update()
        self.assertTrue(g.update_gate.enter())
        panel.get.invoke()
        self.wait_update()
        panel.get.invoke()
        self.apply.assert_not_called()
        g.update_gate.leave()
        panel._render()
        self.assertEqual(panel.get._text, "确认重启")
        g.client_tunnel = Mock()
        panel.get.invoke()
        self.apply.assert_not_called()
        g.client_tunnel = None
        panel._render()
        g._quit.assert_not_called()
        panel.get.invoke()
        self.apply.assert_called_once()
        g._quit.assert_called_once()

    def test_update_files_only_and_manual_exit_discard_pending_package(self):
        g, panel = self.gui, self.windows_update()
        g.client_tunnel = Mock()
        g._files_only = True
        panel.show()
        self.wait_update()
        panel.get.invoke()
        self.wait_update()
        self.assertIn("会话结束", panel.note["text"])
        g._reset_client()
        until = time.monotonic() + 3
        while panel.get._text != "确认重启" and time.monotonic() < until:
            g.root.update()
            time.sleep(.01)
        self.assertEqual(panel.get._text, "确认重启")
        panel.close()
        self.discard.assert_called_once_with(self.download.return_value)
        self.apply.assert_not_called()
        g._quit.assert_not_called()

    def test_update_short_session_during_download_requires_explicit_restart(self):
        g, panel = self.gui, self.windows_update()
        panel.show()
        self.wait_update()
        finish = threading.Event()
        self.addCleanup(finish.set)

        def download(tag, progress, cancel):
            progress(4096, 8192)
            finish.wait(4)
            return self.download.return_value

        self.download.side_effect = download
        panel.get.invoke()
        self.assertTrue(g.update_gate.enter())
        g.update_gate.leave()
        finish.set()
        self.wait_update()
        self.assertEqual(panel.get._text, "确认重启")
        panel.button.invoke()
        self.discard.assert_called_once_with(self.download.return_value)
        self.apply.assert_not_called()
        g._quit.assert_not_called()

    def test_update_cancel_download_and_handoff_failure_keep_app_running(self):
        g, panel = self.gui, self.windows_update()
        panel.show()
        self.wait_update()

        def download(tag, progress, cancel):
            progress(4096, 8192)
            cancel.wait(4)
            return self.download.return_value

        self.download.side_effect = download
        panel.get.invoke()
        panel.button.invoke()
        self.wait_update()
        self.assertIn("取消", panel.status["text"])
        self.discard.assert_called_once_with(self.download.return_value)
        self.apply.assert_not_called()
        self.download.side_effect = OSError("sensitive")
        panel.get.invoke()
        self.wait_update()
        self.assertIn("失败", panel.status["text"])
        self.assertNotIn("sensitive", panel.status["text"])
        self.download.side_effect = None
        self.apply.side_effect = OSError()
        panel.get.invoke()
        self.wait_update()
        self.assertEqual(self.discard.call_count, 2)
        self.apply.assert_called_once()
        g._quit.assert_not_called()
        self.assertTrue(g.update_gate.enter())
        g.update_gate.leave()

    def test_help_and_header_fit_under_constrained_width(self):
        g = self.gui
        g._fit_hardware(("Long hardware label" * 15, "1920×1080"))
        self.assertEqual(g.lbl_hw["text"], "1920×1080")
        self.assertIs(g.btn_files.master, g.btn_host_toggle.master)
        self.assertGreaterEqual(g.btn_files.winfo_width(), g.btn_files.winfo_reqwidth())
        g.tray.available = False
        with patch("device_center.webbrowser.open") as external, patch.object(g, "_quit") as quit_app:
            self.center.about()
            g.root.update()
            box = next(w for w in g.root.winfo_children() if isinstance(w, self.module.tk.Toplevel))
            body = box.winfo_children()[0].winfo_children()[0]
            exit_button = next(w for w in body.winfo_children() if getattr(w, "_text", "") == "退出程序")
            self.assertTrue(exit_button.winfo_ismapped())
            exit_button.invoke()
            quit_app.assert_called_once_with()
            external.assert_not_called()

    def test_destroy_releases_images_and_fonts_even_when_old_controls_are_retained(self):
        g, dc = self.gui, self.center
        g.btn_devices.invoke()
        self.drain()
        from desktop_widgets import Action, Surface, _Icon
        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)

        for i in range(4):
            old = list(walk(dc.body))
            self.assertTrue(any(isinstance(w, _Icon) and w.image for w in old))
            self.assertTrue(any(isinstance(w, Action) and w._font for w in old))
            dc._mode("shared" if i % 2 == 0 else "account_folder")
            self.drain()
            for w in old:
                if isinstance(w, _Icon):
                    self.assertIsNone(w.image)
                elif isinstance(w, Surface):
                    self.assertIsNone(w._photo)
                elif isinstance(w, Action):
                    self.assertIsNone(w._bg)
                    self.assertIsNone(w._img)
                    self.assertIsNone(w._font)

    def test_account_connect_skips_credential_field_and_rejects_late_success(self):
        from account_access import Connection
        from cloud_sync import Snapshot
        g, dc = self.gui, self.center
        dc.started = True
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        dc.show()
        g.root.update()
        self.assert_account_notice()
        self.assertIn("退出账号", [b._text for b in dc.controls])
        grant = Connection(OTHER, 9555, "a"*64, "b"*24)
        with patch.object(self.module, "EasyTierClientTunnel") as start, \
                patch("account_host.connect", return_value=grant), patch.object(g.config, "recall_device") as recall:
            g.var_target_pin.set("old")
            dc._connect(OTHER)
            self.assertTrue(dc.busy)
            g._on_connect_click()
            self.drain()
            start.assert_not_called()
            dc._connect(OTHER)
            self.drain()
            start.assert_called_once()
            start.return_value.start.assert_called_once_with(auto_open_window=True)
            params = start.call_args.kwargs
            self.assertEqual((params["account_seed"], params["account_mesh"]), (grant.seed, grant.mesh))
            self.assertEqual((params["remote_port"], params["auth_code"]), (9555, ""))
            self.assertEqual(g.var_target_pin.get(), "")
            self.assertIsNone(g._pending_history)
            recall.assert_not_called()

    def test_ready_badge_uses_one_prepared_mesh_and_rereads_trust_on_click(self):
        import account_quick
        from account_access import Connection
        import cloud_directory
        import preconnect

        g, dc = self.gui, self.center
        g.host.running = False
        records = cloud_directory.change(cloud_directory.change({}, FIRST, "家"), OTHER, "工作")
        dc.service.local.write(dict(mode="account_graph", location=MICROSOFT_CLIENT_ID,
                                    writer="a"*32, identity="owner", account="test", cache="fake",
                                    sources=[], records=records, checked=1))
        dc.service.load()
        dc.state = dc.service.state
        login = dc.service.graph_login
        grant = Connection(OTHER, 9555, "a"*64, "b"*24)
        self.assertTrue(account_quick.prepare(dc.service, login, grant).confirm(dc.service))
        g._preconnect = preconnect.Preconnect(g)
        g._refresh_recent_list()
        with (patch.object(dc._presence, "update", return_value=True), patch.object(dc, "_profile"),
              patch.object(preconnect.EasyTierClientTunnel, "start") as launch,
              patch("account_host.connect") as cloud):
            dc.update_presence()
            until = time.monotonic() + 3
            while not launch.called and time.monotonic() < until:
                g.root.update()
                time.sleep(.01)
            launch.assert_called_once_with(auto_open_window=False)
            prepared = g._preconnect.tunnel
            self.assertIn("预连接中", g._device_rows[0].status["text"])
            self.assertIsNone(prepared._account_seed)
            prepared.ready = True
            dc.update_presence()
            self.assertIn("已就绪", g._device_rows[0].status["text"])
            # The network secret is still valid but the signing key changed.
            newest = account_quick.prepare(dc.service, login, grant)
            self.assertTrue(newest.confirm(dc.service))
            g._device_rows[0].connect.invoke()
            self.drain()
            self.assertIs(g.client_tunnel, prepared)
            self.assertIsNone(g._preconnect.tunnel)
            self.assertEqual(prepared._account_seed, newest.candidate)
            self.assertIsNotNone(prepared._account_started)
            launch.assert_called_once()
            cloud.assert_not_called()
            g._disconnect_client()

    def test_trusted_reconnect_while_refresh_pending_and_sign_out(self):
        from account_access import Connection
        import cloud_directory

        g, dc = self.gui, self.center
        g.host.running = False
        records = cloud_directory.change(cloud_directory.change({}, FIRST, "家"), OTHER, "工作")
        dc.service.local.write(dict(mode="account_graph", location=MICROSOFT_CLIENT_ID,
                                    writer="a"*32, identity="owner", account="test", cache="fake",
                                    sources=[], records=records, checked=1))
        dc.service.load()
        dc.state = dc.service.state
        grant = Connection(OTHER, 9555, "a"*64, "b"*24)
        release = threading.Event()
        self.addCleanup(release.set)
        with patch.object(self.module, "EasyTierClientTunnel") as start, \
                patch("account_host.connect", return_value=grant) as cloud, \
                patch.object(dc, "update_presence"), patch.object(dc, "_profile"):
            dc._connect(OTHER)
            self.drain()
            options = start.call_args.kwargs
            self.assertIn("trust_key", options["account_trust"])
            self.assertTrue(options["on_account_trusted"]())
            g._disconnect_client()
            dc._run("refresh", lambda: release.wait(5), "refresh")
            dc._connect(OTHER)
            until = time.monotonic() + 3
            while start.call_count < 2 and time.monotonic() < until:
                g.root.update()
                time.sleep(.01)
            self.assertTrue(dc.busy)
            self.assertEqual(start.call_count, 2)
            options = start.call_args.kwargs
            self.assertTrue(options["account_resume"])
            self.assertNotEqual(options["account_seed"], grant.seed)
            self.assertNotIn("account_trust", options)
            cloud.assert_called_once()
            release.set()
            self.drain()
            with patch("device_center.messagebox.askyesno", return_value=True):
                dc._unlink()
                self.drain()
            self.assertIsNone(g.client_tunnel)
            self.assertFalse(dc.state.mode)
            self.assertFalse(dc.service.local.path.with_suffix(".controller-trust.bin").exists())

    def test_account_revocation_is_distinct_from_code_approval(self):
        g, dc = self.gui, self.center
        done = threading.Event()
        with patch.object(dc.monitor.grants, "list_trusted", return_value=[
                dict(key="a"*64, name="Phone", created=1700000000)]), \
                patch.object(dc.monitor.grants, "revoke_trusted", return_value=True) as revoke, \
                patch.object(g, "_log_from_thread", side_effect=lambda _: done.set()), \
                patch.object(g, "_request_access_change") as rotate, \
                patch.object(self.module.messagebox, "askyesno", return_value=True):
            g._show_trust_list()
            dlg = next(w for w in g.root.winfo_children() if isinstance(w, self.module.tk.Toplevel))
            entries = next(w for w in dlg.winfo_children() if isinstance(w, self.module.tk.Listbox))
            self.assertIn("同账号", entries.get(0))
            entries.selection_set(0)
            actions = dlg.winfo_children()[-1].winfo_children()
            actions[-1].invoke()
            self.assertTrue(done.wait(3))
            revoke.assert_called_once_with("a"*64)
            rotate.assert_not_called()

    def test_account_connect_does_not_silently_downgrade_after_bad_metadata(self):
        from cloud_errors import UserSyncError
        g, dc = self.gui, self.center
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        with patch("account_host.connect", side_effect=UserSyncError("拒绝共享目录 [AC-SHARE]")), \
                patch.object(g, "_on_recent_select") as previous:
            dc._connect(OTHER)
            self.drain()
            for text in ("AC-SHARE", "连接密码", "授权码"):
                self.assertIn(text, g.lbl_client_status.cget("text"))
            self.assertFalse(dc.connecting)
            previous.assert_not_called()

    def test_account_stages_are_whitelisted_timed_and_rendered_on_tk_thread(self):
        g, dc = self.gui, self.center
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        commands = queue.Queue()
        worker, renders = [], []
        display = g._account_progress

        def connect(service, did, cancel, progress):
            worker.append(threading.get_ident())
            while not cancel.is_set():
                message = commands.get(timeout=6)
                if message is None:
                    return
                progress(message)

        def show(text):
            renders.append((threading.get_ident(), text))
            display(text)

        def until(part):
            end = time.monotonic() + 4
            while part not in g.lbl_client_status["text"]:
                self.assertLess(time.monotonic(), end, g.lbl_client_status["text"])
                g.root.update()
                time.sleep(.01)

        with patch("account_host.connect", side_effect=connect), patch.object(g, "_account_progress", show), \
                patch("device_center.time", wraps=time) as clock:
            clock.monotonic.return_value = 100.
            dc._connect(OTHER)
            try:
                until("1/5")
                for phase, wanted in (("directory", "核对设备"), ("verify", "核验许可"),
                                      ("send", "发送连接"), ("wait", "等待被控端")):
                    commands.put(phase)
                    until(wanted)
                commands.put("private-test-data")
                commands.put("wait")
                clock.monotonic.return_value = 104.1
                until("4 秒")
                self.assertEqual(dc.progress, g.lbl_client_status["text"])
                self.assertIn("取消", g.btn_connect._text)
                commands.put("confirm")
                until("5/5")
                self.assertIn("0 秒", dc.progress)
                self.assertNotEqual(worker[0], threading.get_ident())
                self.assertTrue(all(tid == threading.get_ident() and "private-test-data" not in text
                                    for tid, text in renders))
            finally:
                commands.put(None)
            self.drain()
            self.assertIsNone(dc.connecting)

    def test_cancel_and_retry_same_target_ignores_previous_progress_and_grant(self):
        from account_access import Connection
        g, dc = self.gui, self.center
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        first, retry = threading.Event(), threading.Event()
        started, late, retried = threading.Event(), threading.Event(), threading.Event()

        def connect(service, did, cancel, progress):
            if not started.is_set():
                started.set()
                first.wait(6)
                progress("confirm")
                late.set()
                return Connection(OTHER, 9555, "a"*64, "b"*24)
            retried.set()
            progress("wait")
            retry.wait(6)
            return Connection(OTHER, 9555, "c"*64, "d"*24)

        with patch("account_host.connect", side_effect=connect), patch.object(g, "_start_tunnel") as tunnel:
            try:
                dc._connect(OTHER)
                self.assertTrue(started.wait(2))
                cancelled = dc.connecting[1]
                g.btn_connect.invoke()
                self.assertTrue(cancelled.is_set())
                self.assertFalse(dc.busy)
                self.assertIn("已取消", g.lbl_client_status["text"])
                dc._connect(OTHER)
                second = dc.connecting
                end = time.monotonic() + 3
                while "等待上次请求" not in g.lbl_client_status["text"]:
                    self.assertLess(time.monotonic(), end)
                    g.root.update()
                    time.sleep(.01)
                self.assertFalse(retried.is_set())
                first.set()
                self.assertTrue(late.wait(2))
                end = time.monotonic() + 3
                while "等待被控端" not in g.lbl_client_status["text"]:
                    self.assertLess(time.monotonic(), end)
                    g.root.update()
                    time.sleep(.01)
                self.assertIs(dc.connecting, second)
                tunnel.assert_not_called()
            finally:
                first.set()
                retry.set()
            self.drain()
            tunnel.assert_called_once()
            self.assertEqual(tunnel.call_args.kwargs["account"].seed, "c"*64)

    def test_manual_options_from_both_graph_lists_only_prefill_the_target(self):
        g, dc = self.gui, self.center
        dc.started = True
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        g.config.recent_devices = [dict(device_id=OTHER, method="password", protected_credential="opaque")]
        g._refresh_recent_list()
        with patch("account_host.connect") as auto, patch.object(g.config, "recall_device") as recall, \
                patch.object(self.module, "EasyTierClientTunnel") as start, \
                patch.object(self.module.messagebox, "showwarning") as warn:
            for mode, label, secret in (("password", "连接密码", "Test-p4ssword-912"), ("code", "授权码", "123456")):
                g.var_target_pin.set("old")
                g.var_remember.set(True)
                if mode == "code":
                    dc.show()
                    g.root.update()
                    row = dc.rows.winfo_children()[1]
                    actions = {w._text: w for w in row.winfo_children() if isinstance(w, self.module.Action)}
                    self.assertTrue({"同账号", "授权码", "连接密码"} <= actions.keys())
                    actions[label].invoke()
                else:
                    g.root.update()
                    row = g._recent_box.winfo_children()[0]
                    row.event_generate("<Button-1>", x=4, y=4)
                    g._methods[mode].invoke()
                g.root.update()
                self.assertIsNone(dc.window)
                self.assertEqual(g.var_target_id.get(), "8765 4321")
                self.assertEqual(g.var_method.get(), mode)
                self.assertTrue(g._manual_fields.winfo_ismapped())
                self.assertEqual(g.var_target_pin.get(), "")
                self.assertFalse(g.var_remember.get())
                g.btn_connect.invoke()
                warn.assert_called_once()
                start.assert_not_called()
                g.var_target_pin.set(secret)
                g.btn_connect.invoke()
                start.assert_called_once()
                params = start.call_args.kwargs
                self.assertEqual((params["auth_code"], params["password_mode"]), (secret, mode == "password"))
                self.assertNotIn("account_seed", params)
                g._reset_client()
                start.reset_mock()
                warn.reset_mock()
            auto.assert_not_called()
            recall.assert_not_called()

    def test_account_only_for_synced_targets_and_missing_grant_keeps_saved_password_private(self):
        g, dc = self.gui, self.center
        g.config.recent_devices = [dict(device_id=OTHER, method="password", protected_credential="opaque")]
        with patch("account_host.connect", return_value=None) as auto, \
                patch.object(g.config, "recall_device", return_value="stored-password") as recall, \
                patch.object(self.module, "EasyTierClientTunnel") as start:
            self.assertEqual(set(g._methods), {"password", "code"})
            with patch.object(self.module.messagebox, "showwarning") as warn:
                g.var_target_id.set(OTHER)
                g.btn_connect.invoke()
                dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
                g._refresh_recent_list()
                for invalid in (FIRST, "44445555", "192.0.2.2", OTHER):
                    g.var_target_id.set(invalid)
                    g.btn_connect.invoke()
                self.assertEqual(warn.call_count, 5)
            auto.assert_not_called()
            g._device_rows[0].connect.invoke()
            self.drain()
            auto.assert_called_once()
            self.assertTrue(g._manual_fields.winfo_ismapped())
            for text in ("登录同一账号", "被控服务", "连接密码", "授权码"):
                self.assertIn(text, g.lbl_client_status.cget("text"))
            g._methods["password"].invoke()
            self.assertEqual(g.var_target_id.get(), "8765 4321")
            self.assertEqual(g.var_target_pin.get(), "")
            recall.assert_not_called()
            start.assert_not_called()

    def test_switch_to_manual_connection_ignores_late_account_result(self):
        from account_access import Connection
        g, dc = self.gui, self.center
        dc.service.state = dc.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})
        grant = Connection(OTHER, 9555, "a"*64, "b"*24)
        with patch("account_host.connect", return_value=grant), patch.object(self.module, "EasyTierClientTunnel") as start:
            dc._connect(OTHER)
            cancel = dc.connecting[1]
            g.root.update_idletasks()
            self.assertTrue(g._methods["code"].winfo_ismapped())
            self.assertFalse(g.chk_remember.winfo_ismapped())
            g._methods["code"].invoke()
            self.assertTrue(cancel.is_set())
            g.var_target_pin.set("123456")
            g.btn_connect.invoke()
            self.drain()
            start.assert_called_once()
            self.assertEqual(start.call_args.kwargs["auth_code"], "123456")
            self.assertIs(g.client_tunnel, start.return_value)
            self.assertEqual(g._pending_history, (OTHER, "code", ""))

    def test_existing_login_discloses_account_access_and_sign_out_stops_monitor(self):
        g, dc = self.gui, self.center
        def load():
            dc.service.state = Snapshot("account_graph", "owner", {FIRST: "家", OTHER: "工作"})

        def unlink():
            dc.service.state = Snapshot()

        with patch.object(dc.service, "load", side_effect=load), patch.object(dc.service, "refresh"), \
                patch.object(dc.monitor, "update") as monitor, patch.object(dc.service, "unlink", side_effect=unlink), \
                patch("device_center.messagebox.askyesno", return_value=True) as prompt:
            dc.start()
            self.drain()
            prompt.assert_not_called()
            monitor.assert_called_with(dc.service)
            self.assertEqual(g.var_method.get(), "code")
            self.assertTrue(g.entry_target_pin.winfo_ismapped())
            self.assertIn("账号同步", g.btn_sync._text)
            g.btn_sync.invoke()
            self.assert_account_notice()
            next(b for b in dc.controls if b._text == "退出账号").invoke()
            monitor.assert_called_with()
            self.drain()
            self.assertIn("未启用", g.btn_sync._text)
            self.assertEqual(g.var_method.get(), "code")

    def test_host_status_updates_monitor_without_resuming_after_unlink_or_exit(self):
        g, dc = self.gui, self.center
        with patch.object(dc.monitor, "update") as monitor:
            g.host.running = True
            g._host_state_from_thread("online", "就绪")
            g.root.update()
            g._host_state_from_thread("online", "网络正常")
            g.root.update()
            monitor.assert_called_once_with(dc.service)
            g.host.server = Mock()
            g._host_state_from_thread("online", "重启完成")
            g.root.update()
            self.assertEqual(monitor.call_count, 2)
            with patch.object(dc, "monitor", warning="需重新登录"):
                g._host_state_from_thread("online", "网络正常")
                g.root.update()
                self.assertIn("需处理", g.btn_sync._text)
            g.host.running = False
            g._host_state_from_thread("offline", "暂停")
            g.root.update()
            monitor.assert_called_with()
            monitor.reset_mock()
            g.host.running = True
            dc.busy = True
            g._host_state_from_thread("online", "就绪")
            g.root.update()
            dc.busy, dc.stopped = False, True
            g._host_state_from_thread("online", "就绪")
            g.root.update()
            monitor.assert_not_called()
