"""Foreground-only trusted mesh. No real EasyTier, Graph or device required."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import account_quick
from account_access import Connection
from config import AppConfig
import preconnect
from tests.test_account_controller import DEVICE, MESH, SEED, client
from tests.test_account_host import GraphFixture, HOME


LOGIN = ("local", "writer", "identity", "location")
ATTEMPT = account_quick.Attempt(LOGIN, Connection(DEVICE, 8443, SEED, MESH), resume=True)


class RecentTests(GraphFixture, unittest.TestCase):
    def test_last_enrollment_or_successful_resume_only_and_signout(self):
        login = self.b.graph_login
        conn = Connection(HOME, 8443, SEED, MESH)
        vault = account_quick._Vault(self.b.local)
        first = account_quick.prepare(self.b, login, conn)
        self.assertIsNone(account_quick.recent(self.b, login))
        self.assertTrue(first.confirm(self.b))
        recent = account_quick.recent(self.b, login)
        self.assertEqual(recent.connection.did, HOME)
        records = vault.records(login)
        records["11112222"] = records[HOME]
        vault.save(login, records)
        self.assertIsNone(account_quick.recent(self.b, login))  # missing from directory
        recent.mark_used(self.b)
        self.assertEqual(account_quick.recent(self.b, login).connection.did, HOME)
        with patch.object(account_quick._Vault, "save") as write:
            recent.mark_used(self.b)
            write.assert_not_called()
        self.b.unlink()
        recent.mark_used(self.b)
        self.assertIsNone(account_quick.recent(self.b, login))
        self.assertFalse(vault.path.exists())

    def test_preference_is_local_and_survives_reload(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "config.json"
        cfg = AppConfig.load(path)
        self.assertTrue(cfg.preconnect)
        cfg.preconnect = False
        cfg.save(path)
        self.assertFalse(AppConfig.load(path).preconnect)


class PreparedTests(unittest.TestCase):
    def setUp(self):
        self.link = link = preconnect.PreparedTunnel(ATTEMPT, [], True)
        self.ip = self.enterContext(patch("preconnect.get_physical_lan_ip", return_value="192.0.2.1"))
        self.hello = self.enterContext(patch("preconnect._probe_udp_hello", return_value=True))
        self.got_hello = threading.Event()
        self.release = threading.Event()
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.open = self.enterContext(patch.object(link, "open_window", return_value=False))
        self.warm = self.enterContext(patch.object(link, "_prepare_resume"))
        self.inspect = self.enterContext(patch.object(link, "_inspect_easytier_progress",
                                                      return_value=(True, True, True, "P2P")))
        self.enterContext(patch("client_tunnel.RouteChannel"))
        self.enterContext(patch.object(link, "_join_mesh", side_effect=self.join))
        self.addCleanup(link.stop)
        self.addCleanup(self.release.set)

    def join(self, auto):
        self.link._proc = self.proc
        self.link.local_udp_port = 18444
        self.got_hello.set()
        self.release.wait(4)
        self.link._mesh_ready(auto, time.monotonic() + 1)

    def start(self, early=False):
        if not early:
            self.release.set()
        self.link.start(auto_open_window=False)
        self.assertTrue(self.got_hello.wait(3))
        if not early:
            deadline = time.monotonic() + 2
            while not self.link.ready and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(self.link.ready)
        self.assertIsNone(self.link._account_seed)
        self.open.assert_not_called()
        self.warm.assert_not_called()
        self.inspect.assert_not_called()

    def consume(self):
        click = client(account_resume=True, account_started=1.25, account_seed="ff"*32,
                       resolution_mode="controller", resolution_override=True)
        notify = Mock()
        self.assertTrue(self.link.claim(click, LOGIN, notify))
        self.assertFalse(self.link.claim(click, LOGIN, notify))
        self.release.set()
        self.link._thread.join(3)
        self.assertFalse(self.link._thread.is_alive())
        self.open.assert_called_once()
        self.assertIsNone(self.link._account_seed)
        self.assertEqual(self.link._account_started, 1.25)
        self.assertTrue(self.link.resolution_override)
        self.assertEqual(self.link.resolution_mode, "controller")
        self.assertEqual(notify.call_args.args[0], "connected")

    def test_ready_tunnel_rechecks_hello_and_only_uses_key_supplied_on_click(self):
        self.start()
        key = []
        self.open.side_effect = lambda: key.append(self.link._account_seed)
        self.consume()
        self.link._join_mesh.assert_called_once_with(False)
        self.assertEqual(key, ["ff"*32])
        self.hello.assert_called_once_with("127.0.0.1", 18444, 0.4)

    def test_click_while_starting_joins_the_same_attempt(self):
        self.start(early=True)
        self.consume()
        self.link._join_mesh.assert_called_once_with(False)

    def test_network_change_before_click_restarts_only_the_mesh(self):
        self.start()
        self.ip.return_value = "192.0.2.2"
        self.consume()
        self.hello.assert_not_called()
        self.assertEqual([c.args for c in self.link._join_mesh.call_args_list], [(False,), (True,)])

    def test_stale_route_falls_back_before_authentication(self):
        self.start()
        self.hello.return_value = False
        self.consume()
        self.assertEqual(self.link._join_mesh.call_count, 2)

    def test_wrong_identity_or_nodes_do_not_claim_and_cancel_never_opens_viewer(self):
        self.start()
        for change in ({"remote_port": 9443}, {"account_mesh": "ef"*12}, {"dual_stack": False},
                       {"peers": ["tcp://example.invalid:11010"]}, {"device_id": "77773333"}):
            self.assertFalse(self.link.claim(client(account_resume=True, **change), LOGIN, Mock()))
        self.assertFalse(self.link.claim(client(account_resume=True), ("other",), Mock()))
        self.assertFalse(self.link.claim(client(), LOGIN, Mock()))
        self.link.stop()
        self.proc.terminate.assert_called_once()
        self.open.assert_not_called()
        self.warm.assert_not_called()
        self.assertFalse(self.link.claim(client(account_resume=True), LOGIN, Mock()))

    def test_timeout_releases_process_without_viewer_or_route_diagnostics(self):
        with patch.object(preconnect, "_IDLE_SECONDS", 0):
            self.start(early=True)
            self.release.set()
            self.link._thread.join(3)
        self.assertTrue(self.link.expired)
        self.proc.terminate.assert_called_once()
        self.open.assert_not_called()
        self.inspect.assert_not_called()


class ForegroundTests(unittest.TestCase):
    def setUp(self):
        self.center = SimpleNamespace(service=SimpleNamespace(graph_login=LOGIN), stopped=False, connecting=None,
                                      busy=False, state=SimpleNamespace(items={DEVICE: "a"}))
        self.app = SimpleNamespace(root=Mock(), config=AppConfig(), _device_center=self.center, client_tunnel=None,
                                   _exiting=False, _refresh_device_status=Mock())
        self.app.root.state.return_value = "normal"
        self.pool = preconnect.Preconnect(self.app)
        self.recent = self.enterContext(patch("account_quick.recent", return_value=ATTEMPT))
        self.start = self.enterContext(patch.object(preconnect.PreparedTunnel, "start"))
        self.addCleanup(self.pool.clear)

    def finish(self):
        deadline = time.monotonic() + 3
        while self.pool._pending is not None and time.monotonic() < deadline:
            self.app.root.after.call_args.args[1]()
            time.sleep(0.005)
        self.assertIsNone(self.pool._pending)

    def test_disabled_and_hidden_do_not_load_keys_and_hidden_clears_only_idle(self):
        self.app.config.preconnect = False
        self.pool.update()
        self.app.config.preconnect = True
        self.app.root.state.return_value = "iconic"
        self.pool.update()
        self.recent.assert_not_called()
        self.app.root.state.return_value = "normal"
        self.pool.update()
        self.finish()
        self.pool.update()
        self.start.assert_called_once_with(auto_open_window=False)
        self.assertEqual(self.pool.status(DEVICE), "warming")
        link = self.pool.tunnel
        link.ready = True
        self.assertEqual(self.pool.status(DEVICE), "ready")
        self.app.root.state.return_value = "withdrawn"
        self.pool.update()
        self.assertTrue(link._stop_evt.is_set())
        self.assertIsNone(self.pool.tunnel)

    def test_late_lookup_ignored_after_logout_or_device_removal(self):
        self.pool.update()
        self.center.service.graph_login = None
        self.finish()
        self.start.assert_not_called()
        self.center.service.graph_login = LOGIN
        self.pool.update()
        self.center.state.items.clear()
        self.finish()
        self.start.assert_not_called()

    def test_failed_attempt_is_backed_off_until_next_start(self):
        self.pool.update()
        self.finish()
        self.pool.tunnel.cancel()
        self.pool.update()
        self.pool.update()
        self.assertIsNone(self.pool.tunnel)
        self.recent.assert_called_once()
