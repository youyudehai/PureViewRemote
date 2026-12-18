"""Host mesh setup using fake port bindings, CLI output and child processes."""

import socket
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import easytier_mgr as mesh
from config import EasyTierConfig


CORE = Path("easytier-core.exe")
CLI = Path("easytier-cli.exe")
LAN = "192.0.2.10"


@contextmanager
def fake_ports(*busy):
    attempts = []

    def create(family, kind):
        def bind(address):
            host, port = address
            attempts.append((kind, host, port))
            if (kind, port) in busy:
                raise OSError("address in use")

        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.bind.side_effect = bind
        return sock

    fake = SimpleNamespace(socket=create, AF_INET=socket.AF_INET,
                           SOCK_STREAM=socket.SOCK_STREAM, SOCK_DGRAM=socket.SOCK_DGRAM)
    with patch.object(mesh, "socket", fake):
        yield attempts


class HostMeshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = EasyTierConfig(network_name="test-network", network_secret="test-secret",
                                  peers=["udp://192.0.2.1:11010"])
        self.manager = mesh.EasyTierManager(self.cfg)
        for name, result in (("get_physical_lan_ip", LAN), ("has_proxy_tun_adapter", False),
                             ("find_easytier_binaries", (CORE, CLI)),
                             ("rewrite_peer_urls_bypass_fakeip", self.cfg.peers)):
            self.enterContext(patch.object(mesh, name, return_value=result))
        self.run_cli = self.enterContext(patch.object(mesh.subprocess, "run", return_value=Mock(
            returncode=0, stderr="", stdout="可用参数 --no-tun --use-smoltcp --hostname --rpc-portal "
                                          "--need-p2p --p2p-only --latency-first --default-protocol "
                                          "--bind-device --private-mode --disable-ipv6")))

    async def test_private_mesh_ignores_foreign_rpc_and_uses_service_ip(self):
        # A previous version may have persisted an unrelated external node IP.
        self.cfg.ipv4 = "10.12.34.56"
        child = Mock(returncode=None, stdout=None, wait=AsyncMock(return_value=0))
        with (
            fake_ports((socket.SOCK_STREAM, 15888), (socket.SOCK_DGRAM, 11010),
                       (socket.SOCK_STREAM, 11020)) as attempts,
            patch.object(self.manager, "_detect_external_easytier", return_value=self.cfg.ipv4) as detect,
            patch.object(mesh.asyncio, "create_subprocess_exec", return_value=child) as launch,
            patch.object(mesh.asyncio, "sleep", new_callable=AsyncMock),
        ):
            self.assertTrue(await self.manager.start())
            await self.manager.stop()
        detect.assert_not_called()
        child.terminate.assert_called_once()
        args = launch.await_args.args
        self.assertEqual(args[args.index("--ipv4") + 1], "10.126.126.1/24")
        self.assertEqual(self.cfg.ipv4, "10.12.34.56")
        self.assertEqual(self.cfg.rpc_port, 15888)
        self.assertIn("127.0.0.1:15889", args)
        self.assertIn("tcp://0.0.0.0:11021", args)
        self.assertIn("udp://0.0.0.0:11021", args)
        self.assertIn((socket.SOCK_DGRAM, "0.0.0.0", 11010), attempts)
        self.assertIn((socket.SOCK_STREAM, "0.0.0.0", 11020), attempts)
        self.assertEqual(args[args.index("--private-mode") + 1], "true")
        self.assertNotIn("--disable-ipv6", args)
        self.assertEqual(args[args.index("--network-name") + 1], self.cfg.network_name)
        self.assertEqual(args[args.index("--network-secret") + 1], self.cfg.network_secret)
        self.assertIn(self.cfg.peers[0], args)
        self.assertNotIn("--need-p2p", args)
        self.assertNotIn("--disable-p2p", args)
        self.assertNotIn("--p2p-only", args)
        self.assertNotIn("--latency-first", args)
        self.assertEqual(args[args.index("--bind-device") + 1], "true")

    def test_proxy_tun_explicitly_disables_physical_device_binding(self):
        with fake_ports(), patch.object(mesh, "has_proxy_tun_adapter", return_value=True):
            args = self.manager.build_command(CORE)
        self.assertEqual(args[args.index("--bind-device") + 1], "false")
        self.assertIn("--disable-ipv6", args)
        self.assertIn(f"udp://{LAN}:11010", args)

    def test_opt_out_or_custom_tun_keeps_physical_listener(self):
        for option in ("dual_stack", "no_tun"):
            with self.subTest(option=option), fake_ports(), patch.object(self.cfg, option, False):
                args = self.manager.build_command(CORE)
                self.assertIn(f"tcp://{LAN}:11010", args)
                self.assertIn(f"udp://{LAN}:11010", args)
                self.assertNotIn("--private-mode", args)

    def test_custom_service_address_survives_missing_help_and_rpc_conflict(self):
        self.cfg.service_ip = "10.42.17.45"
        self.cfg.rpc_port = 11010
        self.run_cli.side_effect = OSError("help unavailable")
        with fake_ports():
            args = self.manager.build_command(CORE)
        self.assertIn("10.42.17.45/24", args)
        self.assertIn("127.0.0.1:11010", args)
        self.assertIn(f"udp://{LAN}:11020", args)
        self.assertIn("--no-tun", args)
        self.assertIn("--use-smoltcp", args)

    def test_help_and_cli_use_utf8_on_localized_windows(self):
        flags = mesh._inspect_core_flags(CORE)
        self.assertIn("--need-p2p", flags)
        self.assertNotIn("--latency-first", flags)
        self.run_cli.return_value.stdout = '[{"hostname":"电脑一"}]'
        self.assertEqual(self.manager._query_cli_json("peer"), [{"hostname": "电脑一"}])
        for call in self.run_cli.call_args_list:
            self.assertEqual(call.kwargs["encoding"], "utf-8")
            self.assertEqual(call.kwargs["errors"], "replace")

    async def test_custom_tun_node_is_not_modified_or_terminated(self):
        self.cfg.no_tun = False
        self.cfg.ipv4 = "10.42.0.8"
        self.cfg.rpc_port = 16500
        self.run_cli.return_value.stdout = '{"ipv4_addr": "10.42.0.8/24"}'
        with patch.object(mesh.asyncio, "create_subprocess_exec") as launch:
            self.assertTrue(await self.manager.start())
            self.assertTrue(self.manager._external_running)
            await self.manager.stop()
        self.assertIn("127.0.0.1:16500", self.run_cli.call_args.args[0])
        self.assertEqual(self.cfg.ipv4, "10.42.0.8")
        launch.assert_not_called()

    async def test_port_exhaustion_never_launches_on_a_known_busy_port(self):
        with fake_ports((socket.SOCK_DGRAM, 11010), (socket.SOCK_STREAM, 11020)):
            with self.assertRaises(OSError):
                mesh._pick_free_port(11010, 11020, count=1, udp=True)
        with (
            patch.object(self.manager, "build_command", side_effect=OSError("no free port")),
            patch.object(mesh.asyncio, "create_subprocess_exec") as launch,
            self.assertLogs(mesh.log, level="ERROR"),
        ):
            self.assertFalse(await self.manager.start())
        self.assertIn("no free port", self.manager._last_error)
        launch.assert_not_called()
