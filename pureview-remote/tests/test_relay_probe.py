"""Offline lifecycle tests. All executables and elapsed time are simulated."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from uuid import UUID

import relay_probe as probe
from node_metrics import NodeMetric

UDP = "udp://127.0.0.1:11010"
TCP = "tcp://relay.example:11010"


def snapshot(*entries):
    conns = [{
        "is_client": True, "tunnel": {"remote_addr": {"url": url}},
        "stats": {"latency_us": us}, "loss_rate": loss,
    } for url, us, loss in entries]
    return subprocess.CompletedProcess([], 0, json.dumps([{"peer": {"conns": conns}}]).encode())


class RelayProbeTests(unittest.TestCase):
    def setUp(self):
        self.bin = Path(self.enterContext(TemporaryDirectory()))
        for name in ("easytier-core.exe", "easytier-cli.exe"):
            (self.bin / name).touch()
        (self.bin / "version.txt").write_bytes(b"v2.6.4")
        self.enterContext(patch.object(probe, "_BIN", self.bin))
        self.spawn = self.enterContext(patch.object(subprocess, "Popen"))
        self.proc = self.spawn.return_value
        self.proc.poll.return_value = None
        self.cli = self.enterContext(patch.object(subprocess, "run", return_value=snapshot()))
        self.stop = threading.Event()
        self.now = 0.0
        self.enterContext(patch.object(probe, "time", monotonic=lambda: self.now))
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.advance))
        self.addCleanup(self.check_cleanup)

    def advance(self, delay):
        self.now += delay

    def check_cleanup(self):
        self.assertFalse(probe._BUSY.locked())
        for call in self.spawn.call_args_list:
            self.assertFalse(call.kwargs["cwd"].exists())

    def test_probe_and_cli_use_the_same_verified_binary_location(self):
        with patch.object(probe, "stable_mesh_dir", return_value=self.bin) as select:
            self.cli.return_value = snapshot((UDP, 4000, 0))
            with patch.object(probe, "_BIN", Path("temporary-bundle")):
                self.assertIn(UDP, probe.probe_missing([UDP], self.stop))
            select.assert_called_once_with(Path("temporary-bundle"))
        self.assertEqual(self.spawn.call_args.args[0][0], str(self.bin / "easytier-core.exe"))
        self.assertEqual(self.cli.call_args.args[0][0], str(self.bin / "easytier-cli.exe"))

    def test_one_isolated_core_and_loopback_only_cli_after_heartbeat_warmup(self):
        original = "TCP://Relay.Example.:11010/"
        invalid = ["quic://else.example:123", "tcp://user:pass@host:123", "udp://host:1/?a",
                   "tcp://host:99999", "--peers", "udp://host:5 --listener", {}, None]
        self.cli.return_value = snapshot((UDP, 4000, 0), (TCP, 2500, None), ("tcp://other:3", 200, 0))
        with patch.dict(os.environ, ET_NETWORK_SECRET="real-secret", ET_PEERS="real-peer",
                        ET_CONFIG_FILE="config.toml", HTTP_PROXY="proxy", USERPROFILE="real-user"):
            result = probe.probe_missing([UDP, original, UDP, *invalid], self.stop)
        self.assertEqual(result, {UDP: NodeMetric(4, 0), original: NodeMetric(2.5, None)})
        self.assertEqual(self.now, 4)
        self.assertFalse(self.stop.is_set())
        self.spawn.assert_called_once()
        self.cli.assert_called_once()
        args = self.spawn.call_args.args[0]
        opts = self.spawn.call_args.kwargs
        self.assertEqual(args[0], str(self.bin / "easytier-core.exe"))
        self.assertEqual(args[args.index("--peers") + 1:], [UDP, TCP])
        self.assertEqual(args[args.index("--stun-servers"):args.index("--peers")],
                         ["--stun-servers", "--stun-servers-v6"])
        for flag in ("--no-tun", "--no-listener", "--disable-upnp", "--disable-p2p",
                     "--disable-udp-hole-punching", "--disable-tcp-hole-punching",
                     "--disable-sym-hole-punching", "--disable-kcp-input", "--disable-quic-input"):
            self.assertIn(flag, args)
        for flag in ("--port-forward", "--listeners", "--need-p2p", "--network-secret"):
            self.assertNotIn(flag, args)
        self.assertEqual(args[args.index("--private-mode") + 1], "true")
        self.assertEqual(UUID(args[args.index("--machine-id") + 1]).version, 4)
        self.assertRegex(args[args.index("--network-name") + 1], r"^pv-probe-[a-f0-9]{32}$")
        rpc = args[args.index("--rpc-portal") + 1]
        self.assertRegex(rpc, r"^127\.0\.0\.1:[1-9][0-9]*$")
        self.assertEqual(self.cli.call_args.args[0],
                         [str(self.bin / "easytier-cli.exe"), "-p", rpc, "-v", "-o", "json", "peer"])
        self.assertLessEqual(self.cli.call_args.kwargs["timeout"], 1)
        env = opts["env"]
        self.assertEqual(env["USERPROFILE"], str(opts["cwd"]))
        self.assertFalse({"ET_PEERS", "ET_CONFIG_FILE", "HTTP_PROXY"} & env.keys())
        self.assertRegex(env["ET_NETWORK_SECRET"], r"^[0-9a-f]{64}$")
        self.assertNotIn("ET_NETWORK_SECRET", self.cli.call_args.kwargs["env"])
        self.proc.terminate.assert_called_once()
        self.proc.wait.assert_called_once()

    def test_partial_results_survive_timeout_but_no_zero_or_unselected_metrics(self):
        misses = [subprocess.TimeoutExpired("cli", 1), subprocess.CompletedProcess([], 0, b"bad")]
        self.cli.side_effect = [*misses, snapshot((UDP, 0, 0), (TCP, 0, 0.25)), *[snapshot()] * 5]
        self.assertEqual(probe.probe_missing([UDP, TCP], self.stop), {TCP: NodeMetric(None, 25.0)})
        self.assertEqual(self.now, 8)
        self.proc.terminate.assert_called_once()

    def test_no_launch_without_valid_selection_or_when_cancelled_or_busy(self):
        self.assertEqual(probe.probe_missing(["ws://host:123"], self.stop), {})
        with probe._BUSY, self.assertRaises(BlockingIOError):
            probe.probe_missing([UDP], self.stop)
        self.stop.set()
        self.assertEqual(probe.probe_missing([UDP], self.stop), {})
        self.spawn.assert_not_called()

    def test_cancel_during_warmup_or_read_cleans_up_and_bounds_termination(self):
        self.stop.wait.side_effect = lambda _: self.stop.set()
        self.assertEqual(probe.probe_missing([UDP], self.stop), {})
        self.cli.assert_not_called()
        self.stop.clear()
        self.stop.wait.side_effect = self.advance
        self.cli.side_effect = lambda *a, **kw: self.stop.set() or snapshot((UDP, 3000, 0))
        self.proc.wait.side_effect = [subprocess.TimeoutExpired("core", 0.5), 0]
        self.assertEqual(probe.probe_missing([UDP], self.stop), {})
        self.assertEqual(self.proc.terminate.call_count, 2)
        self.proc.kill.assert_called_once()
        self.assertEqual(self.proc.wait.call_count, 3)

    def test_missing_binary_unexpected_exit_and_cli_error(self):
        self.proc.poll.return_value = 2
        with self.assertRaises(OSError):
            probe.probe_missing([UDP], self.stop)
        self.proc.terminate.assert_not_called()
        self.proc.poll.return_value = None
        self.cli.side_effect = OSError("unavailable")
        with self.assertRaises(OSError):
            probe.probe_missing([UDP], self.stop)
        self.proc.terminate.assert_called_once()
        self.spawn.reset_mock()
        with patch.object(probe, "_BIN", self.bin / "absent"), self.assertRaises(OSError):
            probe.probe_missing([UDP], self.stop)
        self.spawn.assert_not_called()

    def test_bounded_command_and_no_implicit_connectors(self):
        urls = [f"udp://127.0.0.1:{2000 + i}" for i in range(probe.MAX_PROBES + 10)]
        self.assertEqual(probe.probe_missing(urls, self.stop), {})
        args = self.spawn.call_args.args[0]
        self.assertEqual(args[args.index("--peers") + 1:], urls[:probe.MAX_PROBES])
        self.assertEqual(self.now, 8)
        self.spawn.assert_called_once()
