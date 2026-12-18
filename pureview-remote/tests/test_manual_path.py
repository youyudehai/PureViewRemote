"""Offline tests. All EasyTier processes, CLI responses and sockets are doubles."""

from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import MagicMock, Mock, patch

import manual_path as manual

HOST = "10.126.126.1"
LOCAL = "10.126.126.3"
TCP = "tcp://127.0.0.1:30001"
UDP = "udp://127.0.0.1:30001"
OTHER = "udp://127.0.0.1:30002"
KEY = "synthetic-test-key"


def _connection(url=TCP):
    return {
        "is_client": True, "is_closed": False, "tunnel": {"remote_addr": {"url": url}},
        "stats": {"latency_us": 2740}, "loss_rate": 0.03,
    }


def _pairs():
    return [
        {"route": {"cost": 1, "peer_id": 11}, "peer": {"peer_id": 11, "conns": [_connection()]}},
        {"route": {"cost": 2, "peer_id": 12, "next_hop_peer_id": 11,
                   "ipv4_addr": {"address": {"addr": int(IPv4Address(HOST))}}}, "peer": None},
    ]


class ManualPathTests(unittest.TestCase):
    def setUp(self):
        self.proc = Mock()
        self.proc.poll.return_value = None
        self.spawn = self.enterContext(patch.object(manual.subprocess, "Popen", return_value=self.proc))
        self.cli = self.enterContext(patch.object(manual.subprocess, "run"))
        self.cli.return_value = Mock(returncode=0, stdout=json.dumps(_pairs()).encode())
        self.enterContext(patch.dict(os.environ, {"ET_PEERS": "forbidden", "ET_CONFIG_FILE": "forbidden"}))
        self.udp, self.rpc = MagicMock(), MagicMock()
        self.udp.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 42001)
        self.rpc.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 42002)
        self.enterContext(patch.object(manual.socket, "socket", side_effect=[self.udp, self.rpc]))

    def path(self, *urls, local_ip=LOCAL):
        path = manual.ManualPath(Path("bin/easytier/easytier-core.exe"), "pv-test", KEY,
                                 local_ip, HOST, 8444, list(urls))
        self.addCleanup(path.close)
        return path

    def test_launch_uses_only_approved_connectors_and_private_loopback_ports(self):
        path = self.path(TCP, UDP, TCP)
        self.assertFalse(path.alive())
        path.start()
        self.assertEqual(path.port, 42001)
        self.assertTrue(path.alive())
        self.cli.assert_not_called()
        cmd = self.spawn.call_args.args[0]
        env = self.spawn.call_args.kwargs["env"]
        self.assertEqual(env["ET_NETWORK_SECRET"], KEY)
        self.assertNotIn(KEY, str(cmd))
        self.assertNotIn(KEY, str(vars(path)))
        self.assertNotIn("ET_CONFIG_FILE", env)
        self.assertNotIn("ET_PEERS", env)
        self.assertEqual(cmd[cmd.index("--peers") + 1:], [TCP, UDP])
        self.assertEqual(cmd[cmd.index("--ipv4") + 1], f"{LOCAL}/24")
        self.assertEqual(cmd[cmd.index("--rpc-portal") + 1], "127.0.0.1:42002")
        self.assertEqual(cmd[cmd.index("--port-forward") + 1], f"udp://127.0.0.1:42001/{HOST}:8444")
        self.assertEqual(cmd[cmd.index("--stun-servers"):cmd.index("--peers")],
                         ["--stun-servers", "--stun-servers-v6"])
        for flag in ("--machine-id", "--disable-upnp", "--disable-p2p", "--disable-udp-hole-punching",
                     "--disable-tcp-hole-punching", "--disable-sym-hole-punching", "--no-tun",
                     "--use-smoltcp", "--no-listener", "--disable-ipv6"):
            self.assertIn(flag, cmd)
        self.assertNotIn("--need-p2p", cmd)
        for sock in (self.udp, self.rpc):
            sock.__enter__.return_value.bind.assert_called_once_with(("127.0.0.1", 0))
        self.assertTrue(path.confirmed())
        self.assertEqual(self.cli.call_args.args[0][1:], ["-p", "127.0.0.1:42002", "-v", "-o", "json", "peer"])
        self.assertNotIn("ET_NETWORK_SECRET", self.cli.call_args.kwargs["env"])
        self.assertLessEqual(self.cli.call_args.kwargs["timeout"], 0.5)
        sample = path.node_metrics()[TCP]
        self.assertEqual((sample.latency_ms, sample.loss_pct), (2.74, 3.0))

    def test_bad_connectors_are_rejected_before_launch(self):
        for urls in ([], [TCP, OTHER], [TCP, 1], [TCP, "bad"], ["ws://127.0.0.1:80"],
                     ["tcp://user:password@127.0.0.1:30001"], ["udp://127.0.0.1:1000/path"]):
            with self.subTest(urls=urls), self.assertRaises(ValueError):
                self.path(*urls)
        with self.assertRaises(ValueError):
            self.path(TCP, local_ip=HOST)
        self.spawn.assert_not_called()

    def test_route_must_be_two_hops_through_only_the_selected_transport(self):
        path = self.path(TCP)
        path.start()
        for mutate in (
            lambda rows: rows[1]["route"].update(cost=1),
            lambda rows: rows[1]["route"].update(cost=3),
            lambda rows: rows[1]["route"].update(feature_flag={"need_p2p": True}),
            lambda rows: rows[1]["route"].update(next_hop_peer_id=99),
            lambda rows: rows[1]["route"].update(ipv4_addr="10.126.126.10"),
            lambda rows: rows[1].update(peer={"peer_id": 12, "conns": []}),
            lambda rows: rows[0]["peer"]["conns"][0].update(is_closed=True),
            lambda rows: rows[0]["peer"]["conns"][0].update(is_client=False),
            lambda rows: rows[0]["peer"].update(conns=[_connection(UDP)]),
            lambda rows: rows[0]["peer"].update(conns=[_connection(OTHER)]),
            lambda rows: rows.append({"route": {"cost": 1, "peer_id": 50},
                                      "peer": {"peer_id": 50, "conns": [_connection(OTHER)]}}),
            lambda rows: rows.append({"route": {"cost": 1, "peer_id": 50}, "peer": None}),
            lambda rows: rows.append(rows[1]),
        ):
            rows = _pairs()
            mutate(rows)
            self.cli.return_value.stdout = json.dumps(rows).encode()
            with self.subTest(rows=rows):
                self.assertFalse(path.confirmed())

    def test_two_allowed_transports_and_indirect_non_target_routes(self):
        path = self.path(TCP, UDP)
        path.start()
        rows = _pairs()
        rows[0]["peer"]["conns"].append(_connection(UDP))
        rows[0]["route"]["feature_flag"] = {"need_p2p": True}
        rows.append({"route": {"cost": 3, "peer_id": 50, "next_hop_peer_id": 11}, "peer": None})
        self.cli.return_value.stdout = json.dumps(rows).encode()
        self.assertTrue(path.confirmed())
        self.assertEqual(set(path.node_metrics()), {TCP, UDP})

    def test_missing_or_stale_cli_data_is_never_confirmation(self):
        path = self.path(TCP)
        path.start()
        self.cli.side_effect = [subprocess.TimeoutExpired("cli", 0.5), OSError(),
                                Mock(returncode=0, stdout=b"{"), Mock(returncode=0, stdout=b"null"),
                                Mock(returncode=1, stdout=json.dumps(_pairs()).encode())]
        for _ in range(5):
            self.assertFalse(path.confirmed())
        self.proc.poll.return_value = 1
        self.assertFalse(path.confirmed())
        self.assertFalse(path.alive())
        self.assertEqual(path.node_metrics(), {})

    def test_close_terminates_only_owned_process_and_cleans_workdir(self):
        path = self.path(TCP)
        path.start()
        work = self.spawn.call_args.kwargs["cwd"]
        self.proc.wait.side_effect = [subprocess.TimeoutExpired("core", 0.5), 0]
        path.close()
        path.close()
        self.proc.terminate.assert_called_once()
        self.proc.kill.assert_called_once()
        self.assertFalse(work.exists())
        self.assertFalse(path.alive())
        self.assertFalse(path.confirmed())
        with self.assertRaises(RuntimeError):
            path.start()

    def test_failed_spawn_disposes_temporary_directory(self):
        path = self.path(TCP)
        self.spawn.side_effect = OSError("test")
        with self.assertRaises(OSError):
            path.start()
        self.assertFalse(self.spawn.call_args.kwargs["cwd"].exists())
        self.assertFalse(path.alive())
        self.assertEqual(path.port, 0)
