"""Regression tests for desktop settings I/O and safe replacement of config.json."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

from config import AppConfig

# Tk callbacks are replaced with simple mocks and no Windows input is needed.
with patch.dict(sys.modules, {"input_win": Mock()} if os.name != "nt" else {}):
    import gui_app


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        self.config = AppConfig.load(self.path)
        self.host = gui_app._HostEngine.__new__(gui_app._HostEngine)
        self.host._settings_lock = asyncio.Lock()
        self.host.config = self.config
        self.host.on_event = Mock()
        self.host.on_state_change = Mock()
        self.host.running = True
        self.host.server = Mock()
        self.host.server._easytier_lock = asyncio.Lock()

    def test_failed_replace_preserves_previous_config(self):
        previous = self.path.read_bytes()
        self.config.video.fps = 30
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.config.save(self.path)
        self.assertEqual(previous, self.path.read_bytes())
        self.assertEqual([self.path], list(self.path.parent.iterdir()))

    async def test_save_and_network_probes_dont_block_gui_or_host_loop(self):
        called_on = []
        main = threading.get_ident()
        et = self.host.server.easytier
        et.restart = AsyncMock()
        et.get_status.side_effect = lambda: (called_on.append(threading.get_ident()), Mock())[1]

        def save(path):
            called_on.append(threading.get_ident())
            self.assertEqual(path, self.path)

        with patch.object(gui_app, "CONFIG_PATH", self.path), patch.object(self.config, "save", save):
            await self.host._save_settings_async(True)
        self.assertEqual(len(called_on), 2)
        self.assertNotIn(main, called_on)
        et.restart.assert_awaited_once_with(self.config.easytier)

    async def test_gui_preset_uses_shared_pipeline(self):
        server = self.host.server
        server.apply_video_settings = AsyncMock(return_value=self.config.video)
        await self.host._apply_preset_async("wan")
        updates = server.apply_video_settings.await_args.args[0]
        self.assertEqual(updates["bitrate_mbps"], 8)
        self.assertEqual(updates["codec"], "hevc")
        self.assertEqual(self.config.video.bitrate_mbps, 15)
        server.video.restart.assert_not_called()

    async def test_node_editor_uses_shared_rollback_and_restart_logic(self):
        peers = ["tcp://example.test:11010"]
        server = self.host.server
        server._apply_easytier_settings = AsyncMock()
        with patch.object(self.config, "save") as save:
            await self.host._save_settings_async(True, peers, False, True)
        server._apply_easytier_settings.assert_awaited_once_with({"peers": peers}, local_dual_stack=False,
                                                               local_shanghai=True)
        save.assert_not_called()
        server.easytier.restart.assert_not_called()

    async def test_stopped_node_editor_persists_option_and_rolls_back_on_error(self):
        self.host.running = False
        peers = ["udp://example.test:11010"]
        self.assertTrue(self.config.easytier.dual_stack)
        with patch.object(gui_app, "CONFIG_PATH", self.path):
            await self.host._save_settings_async(True, peers, False)
            self.assertFalse(AppConfig.load(self.path).easytier.dual_stack)
            with patch.object(self.config, "save", side_effect=PermissionError), self.assertLogs(level="ERROR"):
                await self.host._save_settings_async(True, ["tcp://example.test:11010"], True)
        self.assertFalse(self.config.easytier.dual_stack)
        self.assertEqual(self.config.easytier.peers, peers)
