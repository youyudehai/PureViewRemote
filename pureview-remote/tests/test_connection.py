"""Deterministic startup, retries and route changes without contacting any host."""

import os
from pathlib import Path
import socket
import unittest
from unittest.mock import Mock, patch

import client_tunnel as tunnel
from config import AppConfig
from route_channel import RouteChannel, open_reader
from tests import desktop_imports

with desktop_imports():
    import gui_app


TARGET = "10.126.126.1"
PUBLIC = {"hostname": "PublicServer_test", "cost": "p2p"}
LOCAL = {"hostname": "PV-Client-test", "ipv4": TARGET + "/24", "cost": "Local", "lat_ms": "-"}
DIRECT = {"hostname": "PureView-PC", "ipv4": TARGET + "/24", "cost": "p2p"}
RELAY = {**DIRECT, "cost": "relay(1)"}
PEERS = ["udp://192.0.2.1:11010", "tcp://192.0.2.1:11010"]


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.messages, self.processes = [], []
        self.now = 0.0
        self.rows = [LOCAL, PUBLIC]
        self.client = c = tunnel.EasyTierClientTunnel("12345678", "test-only", peers=PEERS,
                                                     on_status=lambda *args: self.messages.append(args))
        self.enterContext(patch.object(tunnel, "time", Mock(monotonic=lambda: self.now)))
        self.enterContext(patch.object(c._stop_evt, "wait", side_effect=self.wait))
        self.enterContext(patch.object(c, "_query_cli_json", side_effect=self.query))
        self.enterContext(patch.object(tunnel, "_find_free_port", side_effect=lambda start, **kw: start))
        self.enterContext(patch.object(tunnel, "get_physical_lan_ip", return_value="192.0.2.31"))
        self.enterContext(patch.object(tunnel, "has_proxy_tun_adapter", return_value=False))
        self.flags = self.enterContext(patch.object(tunnel, "_inspect_core_flags", return_value={"--private-mode"}))
        self.enterContext(patch.object(tunnel, "rewrite_peer_urls_bypass_fakeip", return_value=PEERS))
        self.enterContext(patch.object(tunnel, "find_easytier_binaries", return_value=(Path("core"), Path("cli"))))
        self.enterContext(patch.object(tunnel.subprocess, "Popen", side_effect=self.spawn))
        self.discover = self.enterContext(patch.object(tunnel, "discover_host_on_lan", return_value=None))
        self.probe = self.enterContext(patch.object(tunnel, "_probe_udp_hello", return_value=False))
        c.open_window = Mock(side_effect=c.cancel)

    def spawn(self, cmd, **kwargs):
        proc = Mock(cmd=cmd)
        proc.poll.return_value = None
        self.processes.append(proc)
        return proc

    def wait(self, pause):
        self.now += pause
        if self.now > 60:
            raise AssertionError("unbounded connection loop")
        return self.client._stop_evt.is_set()

    def query(self, command, **kwargs):
        return self.rows if command == "peer" else []

    def test_local_is_never_host_or_relay_and_timeout_cleans_up(self):
        self.client.password_mode = True
        self.client._worker(True)
        self.assertEqual(len(self.processes), 2)
        self.assertAlmostEqual(self.now, tunnel.MESH_TIMEOUT)
        self.assertEqual(self.messages[-1][0], "error")
        self.assertIn("连接密码", self.messages[-1][1])
        for invalid in ("已找到对端", "中继", "Local", "test-only", "通道就绪"):
            self.assertNotIn(invalid, str(self.messages))
        self.client.open_window.assert_not_called()
        self.assertIsNone(self.client._proc)
        for proc in self.processes:
            proc.terminate.assert_called_once()
            self.assertNotIn("test-only", proc.cmd)
            self.assertNotIn("-d", proc.cmd)
            self.assertNotIn("--need-p2p", proc.cmd)
            self.assertNotIn("--disable-p2p", proc.cmd)
            self.assertIn("udp://0.0.0.0:", " ".join(proc.cmd))
            self.assertEqual(proc.cmd[proc.cmd.index("--private-mode") + 1], "true")
            self.assertTrue(proc.cmd[proc.cmd.index("--rpc-portal") + 1].startswith("127.0.0.1:"))
            forwards = [proc.cmd[n+1] for n, a in enumerate(proc.cmd) if a == "--port-forward"]
            self.assertEqual(len(forwards), 2)
            self.assertTrue(all("://127.0.0.1:" in a for a in forwards))
            self.assertNotIn("--p2p-only", proc.cmd)
            self.assertNotIn("--latency-first", proc.cmd)
        addresses = [p.cmd[p.cmd.index("--ipv4") + 1] for p in self.processes]
        self.assertNotIn(TARGET + "/24", addresses)
        self.assertNotEqual(*addresses)
        self.flags.assert_called_once()

    def test_controller_does_not_expand_on_old_core(self):
        self.flags.return_value = set()
        self.client._worker(True)
        for proc in self.processes:
            self.assertIn("udp://192.0.2.31:", " ".join(proc.cmd))
            self.assertNotIn("--private-mode", proc.cmd)

    def test_detected_peer_is_insufficient_without_hello(self):
        self.rows = [PUBLIC, DIRECT]
        self.client._worker(True)
        self.client.open_window.assert_not_called()
        self.assertIn("UDP 8444", self.messages[-1][1])
        self.assertNotIn("connected", [s for s, _ in self.messages])

    def test_no_connector_diagnostic_is_distinct(self):
        self.rows = [LOCAL]
        self.client._worker(True)
        self.assertIn("未能确认组网节点", self.messages[-1][1])
        self.assertNotIn("密码", self.messages[-1][1])

    def test_tcp_bootstrap_recovers_and_direct_never_waits_for_relay(self):
        self.probe.side_effect = lambda *_: len(self.processes) == 2
        self.rows = [DIRECT, LOCAL]
        self.client._worker(True)
        self.assertAlmostEqual(self.now, tunnel.MESH_TIMEOUT / 2)
        self.client.open_window.assert_called_once()
        cmd = self.processes[1].cmd
        self.assertIn(PEERS[1], cmd)
        self.assertNotIn(PEERS[0], cmd)
        self.assertEqual(cmd[cmd.index("--default-protocol") + 1], "tcp")
        self.assertIn("P2P", self.messages[-1][1])
        self.assertEqual(self.client._mode, "direct")

    def test_account_relay_opens_after_one_snapshot_and_upgrades_in_background(self):
        c = self.client
        c._account_mode = True
        c.auth_code, c._account_seed, c._account_mesh = "", "a" * 64, "b" * 24
        self.probe.return_value = True
        launches = []

        def open_viewer():
            launches.append((self.now, c._mode, c._query_cli_json.call_count))
            return True

        def query(command, **kwargs):
            self.now += 0.05
            return [RELAY] if not launches else [DIRECT]

        def wait(pause):
            if c._mode == "direct":
                c.cancel()
                return True
            return self.wait(pause)

        c.open_window.side_effect = open_viewer
        c._query_cli_json.side_effect = query
        c._stop_evt.wait.side_effect = wait
        c._worker(True)
        self.discover.assert_not_called()
        self.probe.assert_called_once()
        self.assertEqual(launches, [(0.05, "relay", 1)])
        self.assertEqual(c._query_cli_json.call_count, 3)  # two direct snapshots
        self.assertEqual(c._mode, "direct")
        self.assertLess(self.now, 1.0)

    def test_slow_route_lookup_cannot_block_hello_ready_viewer(self):
        self.probe.return_value = True

        def timeout(command, timeout):
            self.now += timeout
            return None

        self.client._query_cli_json.side_effect = timeout
        self.client._worker(True)
        self.client.open_window.assert_called_once()
        self.assertLessEqual(self.now, 0.45)
        self.assertEqual(self.client._mode, "")
        self.assertIn(tunnel.UNKNOWN_ROUTE, self.messages[-1][1])

    def test_cancel_during_initial_route_query_does_not_open_viewer(self):
        self.probe.return_value = True
        self.client._query_cli_json.side_effect = lambda *a, **kw: self.client.cancel()
        self.client._worker(True)
        self.client.open_window.assert_not_called()
        self.assertFalse(self.client.connected)
        self.assertEqual(len(self.processes), 1)
        self.processes[0].terminate.assert_called_once()

    def _resume_client(self):
        c = self.client
        c._account_mode = c._account_resume = True
        c.auth_code, c._account_seed, c._account_mesh = "", "a" * 64, "b" * 24
        return c

    def test_resume_needs_hello_but_no_early_diagnostic_process(self):
        c = self._resume_client()
        self.rows = [DIRECT]

        def probe(host, port, timeout):
            self.assertEqual(host, "127.0.0.1")
            c._query_cli_json.assert_not_called()
            if self.now < 1:
                self.now += timeout
                return False
            return True

        self.probe.side_effect = probe
        c._worker(True)
        c.open_window.assert_called_once()
        self.discover.assert_not_called()
        self.assertEqual(c._mode, "direct")
        self.assertLess(self.now, 1.1)

    def test_stale_mesh_is_distinct_from_credential_rejection_and_still_retries_tcp(self):
        c = self._resume_client()
        c._worker(True)
        self.assertAlmostEqual(self.now, tunnel.RESUME_MESH_TIMEOUT)
        self.assertEqual(len(self.processes), 2)
        self.assertEqual(self.messages[-1][0], "account_unreachable")
        c.open_window.assert_not_called()
        for proc in self.processes:
            proc.terminate.assert_called_once()

    def test_relay_is_usable_then_stable_direct_upgrades_without_relaunch(self):
        self.probe.return_value = True
        self.rows = [RELAY, LOCAL]
        self.client.open_window.side_effect = None
        self.client.open_window.return_value = True
        snapshots = iter([[DIRECT], [RELAY], [DIRECT], [DIRECT]])
        def wait(pause):
            if pause == 2.5:
                self.rows = next(snapshots, [])
                if not self.rows:
                    self.client.cancel()
            return self.wait(pause)
        self.client._stop_evt.wait.side_effect = wait
        self.client._worker(True)
        self.client.open_window.assert_called_once()
        links = [label for state, label in self.messages if state == "connected"]
        self.assertEqual(len(links), 2)
        self.assertIn("中继", links[0])
        self.assertIn("P2P", links[1])
        self.assertEqual(len(self.processes), 1)

    def test_cancel_during_hello_never_opens_viewer_or_starts_backup(self):
        def cancel(*_):
            self.client.cancel()
            return True
        self.probe.side_effect = cancel
        self.client._worker(True)
        self.client.open_window.assert_not_called()
        self.assertEqual(len(self.processes), 1)
        self.assertTrue(all(s == "connecting" for s, _ in self.messages))
        self.processes[0].terminate.assert_called_once()

    def test_lan_precedes_mesh(self):
        self.discover.return_value = ("192.0.2.51", 8443, True)
        self.probe.return_value = True
        self.client._worker(True)
        self.client.open_window.assert_called_once()
        self.assertTrue(self.client.is_direct_lan)
        self.assertFalse(self.processes)


class RouteTests(unittest.TestCase):
    def test_controller_ips_exclude_nondefault_target_gateway_and_broadcast(self):
        for _ in range(40):
            ip = tunnel._client_ip("10.21.31.9", "10.21.31.37")
            self.assertTrue(ip.startswith("10.21.31."))
            self.assertNotIn(int(ip.split(".")[-1]), (0, 9, 37, 255))

    def test_real_hello_requires_a_matching_reply(self):
        import threading
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(2)
            def serve():
                _, peer = sock.recvfrom(64)
                sock.sendto(b"not PureView", peer)
                _, peer = sock.recvfrom(64)
                sock.sendto(tunnel.MAGIC + bytes([tunnel.S_HELLO_OK]), peer)
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            self.assertTrue(tunnel._probe_udp_hello(*sock.getsockname()))
            thread.join(timeout=2)

    def test_late_status_cannot_reset_a_new_connection(self):
        gui = gui_app.PureViewGUI.__new__(gui_app.PureViewGUI)
        gui.root, gui._exiting = Mock(), False
        old = gui.client_tunnel = Mock()
        gui._client_status_from_thread("error", "old", old)
        new = gui.client_tunnel = Mock()
        gui.root.after.call_args.args[1]()
        self.assertIs(gui.client_tunnel, new)

    def test_new_client_uses_direct_first_even_with_old_settings(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = AppConfig.load(path)
            old = json.loads(path.read_text("utf-8"))
            old["easytier"]["latency_first"] = True
            path.write_text(json.dumps(old), encoding="utf-8")
            new = AppConfig.load(path)
            self.assertEqual(new.easytier, cfg.easytier)
            self.assertEqual(new.pin, cfg.pin)
            self.assertEqual(new.device_id, cfg.device_id)

    @unittest.skipUnless(os.name == "nt", "Windows named mapping")
    def test_live_route_channel(self):
        channel = RouteChannel()
        self.addCleanup(channel.close)
        reader = open_reader(channel.name)
        self.assertEqual(reader(), "")
        channel.publish("direct")
        self.assertEqual(reader(), "direct")
        channel.publish("relay")
        self.assertEqual(reader(), "relay")
        self.assertEqual(open_reader("unknown")(), "")
