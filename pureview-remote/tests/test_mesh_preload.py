"""Cold launch and trusted reconnect, without a live helper or network."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import MagicMock, patch

import easytier_mgr as mesh
import network_info as network


class PreloadTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.core = root / "easytier-core.exe"
        self.core.write_bytes(b"fixture")
        self.frozen = self.enterContext(patch.object(mesh, "is_frozen", return_value=True))
        self.enterContext(patch.object(mesh, "_cached_flags", None))
        self.enterContext(patch.object(mesh, "find_easytier_binaries", return_value=(self.core, None)))
        self.ok = subprocess.CompletedProcess([], 0, "--no-tun --private-mode", "")
        self.run = self.enterContext(patch.object(mesh.subprocess, "run", return_value=self.ok))

    def test_prepare_is_local_only_and_host_and_viewer_reuse_success(self):
        with patch.object(mesh.socket, "socket", side_effect=AssertionError("unexpected socket")):
            mesh.prepare_mesh_runtime()
            flags = mesh._inspect_core_flags(self.core)
            flags.clear()
            self.assertIn("--private-mode", mesh._inspect_core_flags(self.core))
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0], [str(self.core), "--help"])

    def test_inflight_probe_shared_and_returned_sets_independent(self):
        started, finish = threading.Event(), threading.Event()

        def inspect(*args, **kwargs):
            started.set()
            finish.wait(3)
            return self.ok

        self.run.side_effect = inspect
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(mesh._inspect_core_flags, self.core)
            self.assertTrue(started.wait(3))
            second = workers.submit(mesh._inspect_core_flags, self.core)
            finish.set()
            self.assertEqual(first.result(), second.result())
            self.assertIsNot(first.result(), second.result())
            self.run.assert_called_once()

    def test_different_updated_removed_and_racing_binary(self):
        mesh.prepare_mesh_runtime()
        other = self.core.with_name("other.exe")
        other.write_bytes(b"fixture")
        self.run.return_value = subprocess.CompletedProcess([], 0, "--no-tun", "")
        self.assertEqual(mesh._inspect_core_flags(other), {"--no-tun"})
        other.write_bytes(b"new version")
        self.run.return_value = self.ok
        self.assertIn("--private-mode", mesh._inspect_core_flags(other))
        other.unlink()
        self.assertFalse(mesh._inspect_core_flags(other))
        self.assertEqual(self.run.call_count, 3)

        def changed(*args, **kwargs):
            self.core.write_bytes(b"updated while inspecting")
            return self.ok

        self.run.side_effect = changed
        self.assertFalse(mesh._inspect_core_flags(self.core))
        self.run.side_effect = None
        self.assertIn("--private-mode", mesh._inspect_core_flags(self.core))
        self.assertEqual(self.run.call_count, 5)

    def test_failed_help_does_not_enable_private_listener_or_poison_cache(self):
        self.run.side_effect = [subprocess.CompletedProcess([], 1, "", "unknown --private-mode"),
                                subprocess.TimeoutExpired([], 5), subprocess.CompletedProcess([], 0, "", ""),
                                self.ok]
        for _ in range(3):
            flags = mesh._inspect_core_flags(self.core)
            self.assertEqual(mesh.mesh_listener("192.0.2.5", True, False, flags), ("192.0.2.5", []))
        self.assertIn("--private-mode", mesh._inspect_core_flags(self.core))
        self.assertEqual(self.run.call_count, 4)

    def test_preload_skips_source_install(self):
        self.frozen.return_value = False
        mesh.prepare_mesh_runtime()
        self.run.assert_not_called()


class RouteLookupTests(unittest.TestCase):
    def test_first_useful_route_skips_hostname_lookup(self):
        with (patch.object(network.socket, "socket") as sockets,
              patch.object(network.socket, "getaddrinfo") as lookup):
            sock = sockets.return_value.__enter__.return_value
            sock.getsockname.return_value = ("192.0.2.5", 0)
            self.assertEqual(network.get_physical_lan_ip(), "192.0.2.5")
            sockets.assert_called_once()
            lookup.assert_not_called()
            sock.sendto.assert_not_called()

    def test_nonphysical_routes_still_use_interface_priority_and_fresh_checks(self):
        with (patch.object(network.socket, "socket") as sockets,
              patch.object(network.socket, "getaddrinfo") as lookup):
            sock = sockets.return_value.__enter__.return_value
            sock.getsockname.side_effect = [("198.19.0.1", 0), ("10.126.0.3", 0), ("192.0.2.7", 0)]
            lookup.return_value = [(None, None, None, None, (ip, 0))
                                   for ip in ("198.18.0.1", "172.16.1.2", "10.0.0.1", "192.168.0.4")]
            self.assertEqual(network.get_physical_lan_ip(), "192.168.0.4")
            self.assertTrue(network.has_proxy_tun_adapter())
            self.assertEqual(network.get_physical_lan_ip(), "192.0.2.7")

    def test_shared_peer_dns_for_one_attempt_only(self):
        peers = ["tcp://a.invalid:11010", "udp://a.invalid:11011", "udp://192.0.2.3:11010"]
        with (patch.object(network.socket, "gethostbyname", side_effect=["198.18.0.1", "192.0.2.5"]) as lookup,
              patch.object(network, "resolve_ipv4_direct_alidns", return_value="192.0.2.4") as direct):
            self.assertEqual(network.rewrite_peer_urls_bypass_fakeip(peers, "192.0.2.2"),
                             ["tcp://192.0.2.4:11010", "udp://192.0.2.4:11011", peers[2]])
            direct.assert_called_once_with("a.invalid", bind_ip="192.0.2.2", system_checked=True)
            self.assertEqual(network.rewrite_peer_urls_bypass_fakeip(peers), peers)
            self.assertEqual(lookup.call_count, 2)

    def test_failed_dns_does_not_duplicate_full_timeout_or_drop_peers(self):
        peers = ["tcp://a.invalid:11010", "udp://a.invalid:11011"]
        sock = MagicMock()
        sock.recvfrom.side_effect = TimeoutError
        with (patch.object(network.socket, "gethostbyname", side_effect=OSError) as lookup,
              patch.object(network.socket, "socket", return_value=sock)):
            self.assertEqual(network.rewrite_peer_urls_bypass_fakeip(peers), peers)
            lookup.assert_called_once()
            self.assertEqual(sock.recvfrom.call_count, 2)
