"""Launcher-side relay switching. No sockets, DNS or subprocesses."""

from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
import struct
import unittest
from unittest.mock import Mock, patch

import relay_control
from config import SHANGHAI_RELAY
from node_metrics import NodeMetric

TCP = "tcp://relay.example:11010"
UDP = "udp://relay.example:11010"
ALIASES = {url: url.replace("relay.example", "192.0.2.7") for url in (TCP, UDP)}
OTHER = "tcp://another.example:11010"
HOST = "10.42.17.1"
LOCAL = "10.42.17.201"
AUTO = 32100


def offer(index, port):
    return b"M" + struct.pack(">BH", index, port)


class RelayControlTests(unittest.TestCase):
    def setUp(self):
        self.paths = []
        self.create = self.enterContext(patch.object(relay_control, "ManualPath", side_effect=self.new_path))
        self.sent = []
        self.control = self.manager([TCP, UDP, OTHER], ALIASES)

    def manager(self, peers, aliases):
        control = relay_control.RelayControl(Path("fake-core"), "test", "synthetic-secret", LOCAL,
                                             HOST, 8444, AUTO, peers, aliases)
        self.addCleanup(control.close)
        return control

    def new_path(self, *args):
        path = Mock(port=41000 + len(self.paths))
        path.alive.return_value = path.confirmed.return_value = True
        self.paths.append(path)
        return path

    def send(self, command, index, now):
        self.control.message(command + bytes([index]), self.sent.append, now)

    def tick(self, now):
        self.control.tick(self.sent.append, now)

    def select_first(self):
        self.send(b"R", 1, 0)
        self.tick(0.5)
        self.send(b"D", 1, 1)
        self.assertEqual(self.control.selected, 1)
        return self.paths[0]

    def test_choices_only_from_approved_peers_and_no_contact_until_click(self):
        control = self.manager([UDP, TCP, UDP, "quic://a:3", "tcp://user:pwd@a:5",
                                "udp://host:2/path", "bad", None],
                               {**ALIASES, OTHER: OTHER, SHANGHAI_RELAY: "tcp://injected.example:11010"})
        self.assertEqual(control.captions, ("relay.example:11010", "上海电信 225284.xyz:11010"))
        self.assertEqual(control.enabled_mask, 0b01)
        self.assertEqual(self.manager([TCP, SHANGHAI_RELAY], ALIASES).enabled_mask, 0b11)
        control.tick(self.sent.append, 100)
        self.assertEqual(control.node_metrics(), {})
        self.create.assert_not_called()
        control.message(b"R\x02", self.sent.append, 101)
        self.assertEqual(self.create.call_args.args[-1], [SHANGHAI_RELAY])
        large = self.manager([f"tcp://host{i}.example:99" for i in range(50)], {})
        self.assertEqual(len(large.captions), 32)

    def test_only_matching_ack_after_offer_commits_and_old_path_lives_until_then(self):
        self.send(b"R", 1, 0)
        self.send(b"R", 1, 0.1)
        self.create.assert_called_once()
        path = self.paths[0]
        self.assertEqual(self.create.call_args.args[-1], list(ALIASES.values()))
        self.send(b"D", 1, 0.2)
        self.tick(0.49)
        path.confirmed.assert_not_called()
        self.assertEqual((self.control.selected, self.control.pending), (0, 1))
        self.tick(0.5)
        self.tick(1)
        self.assertEqual(self.sent, [offer(1, path.port)])
        self.send(b"D", 2, 1.1)
        self.send(b"F", 0, 1.1)
        self.assertEqual(self.control.selected, 0)
        self.send(b"D", 1, 9)  # Already queued when the launcher resumes, before timeout tick.
        self.assertEqual((self.control.selected, self.control.pending), (1, None))
        self.send(b"R", 2, 10)
        self.tick(10.5)
        ips = {call.args[3] for call in self.create.call_args_list}
        self.assertEqual(len(ips), 2)
        self.assertFalse(ips & {HOST, LOCAL, "10.42.17.0", "10.42.17.255"})
        for ip in ips:
            self.assertIn(IPv4Address(ip), IPv4Network("10.42.17.0/24"))
        path.close.assert_not_called()
        self.send(b"D", 2, 11)
        path.close.assert_called_once()
        self.assertEqual(self.control.selected, 2)
        self.send(b"R", 0, 12)
        self.assertEqual(self.sent[-1], offer(0, AUTO))
        self.assertEqual(self.control.pending, 0)
        self.paths[1].close.assert_not_called()
        self.send(b"D", 0, 13)
        self.paths[1].close.assert_called_once()
        self.assertEqual(self.control.selected, 0)

    def test_candidate_checks_throttled_and_failures_preserve_active_path(self):
        original = self.select_first()
        self.send(b"R", 2, 2)
        candidate = self.paths[1]
        self.send(b"R", 3, 2.1)
        self.assertEqual(self.sent[-1], b"E\x03")
        self.assertEqual(self.control.pending, 2)
        self.assertEqual(len(self.paths), 2)
        candidate.confirmed.return_value = False
        for now in (2.5, 2.6, 2.9, 3.0):
            self.tick(now)
        self.assertEqual(candidate.confirmed.call_count, 2)
        self.tick(14)
        self.assertEqual(self.sent[-1], b"E\x02")
        candidate.close.assert_called_once()
        self.send(b"R", 2, 15)
        self.tick(15.5)
        self.send(b"F", 2, 16)
        self.paths[2].close.assert_called_once()
        self.send(b"R", 2, 17)
        self.tick(17.5)
        self.tick(25.5)
        self.paths[3].close.assert_called_once()
        self.assertEqual(self.sent[-1], b"E\x02")
        self.assertEqual((self.control.selected, self.control.pending), (1, None))
        original.close.assert_not_called()

    def test_auto_fallback_after_two_losses_and_retry_backoff(self):
        active = self.select_first()
        active.confirmed.side_effect = [False, True, False, False]
        for now in (3, 3.5, 5, 7, 8.8):
            self.tick(now)
            self.assertIsNone(self.control.pending)
        self.tick(9)
        self.assertEqual(self.sent[-1], offer(0, AUTO))
        self.send(b"F", 0, 10)
        active.alive.return_value = False
        self.tick(17.9)
        self.assertIsNone(self.control.pending)
        self.tick(18)
        self.assertEqual(self.sent.count(offer(0, AUTO)), 2)
        active.close.assert_not_called()
        self.send(b"D", 0, 19)
        active.close.assert_called_once()

    def test_dead_path_returns_to_auto_unless_a_switch_is_already_pending(self):
        active = self.select_first()
        self.send(b"R", 2, 2)
        active.alive.return_value = False
        self.tick(2.1)
        self.assertEqual(self.control.pending, 2)
        self.paths[1].alive.return_value = False
        self.tick(2.2)
        self.assertEqual(self.sent[-1], b"E\x02")
        self.tick(2.3)
        self.assertEqual(self.sent[-1], offer(0, AUTO))

    def test_diagnostics_translate_only_active_connectors_and_ignore_stale_results(self):
        active = self.select_first()
        metric = NodeMetric(5, 0)
        active.node_metrics.return_value = {ALIASES[UDP]: metric, OTHER: metric}
        self.send(b"R", 2, 2)
        self.tick(2.5)
        self.assertEqual(self.control.node_metrics(), {UDP: metric})
        active.node_metrics.side_effect = lambda: self.send(b"D", 2, 3) or {ALIASES[UDP]: metric}
        self.assertEqual(self.control.node_metrics(), {})
        self.paths[1].node_metrics.return_value = {OTHER: metric}
        self.assertEqual(self.control.node_metrics(), {OTHER: metric})

    def test_bad_messages_launch_failure_and_broken_pipe_dispose_candidate(self):
        for packet in (b"", b"R", b"R12", b"X\x01", b"D\x01", b"F\x01", b"R\xff"):
            self.control.message(packet, self.sent.append, 1)
        self.create.assert_not_called()
        failed = Mock()
        failed.start.side_effect = OSError()
        self.create.side_effect = [failed]
        self.send(b"R", 1, 2)
        self.assertEqual(self.sent[-1], b"E\x01")
        failed.close.assert_called_once()
        self.create.side_effect = self.new_path
        self.send(b"R", 1, 3)
        with self.assertRaises(BrokenPipeError):
            self.control.tick(Mock(side_effect=BrokenPipeError), 3.5)
        self.paths[0].close.assert_called_once()
        self.assertIsNone(self.control.pending)

    def test_close_disposes_active_and_candidate_even_on_cleanup_failure(self):
        active = self.select_first()
        self.send(b"R", 2, 2)
        candidate = self.paths[1]
        candidate.close.side_effect = OSError()
        self.control.close()
        self.control.close()
        self.send(b"R", 1, 3)
        self.tick(100)
        self.assertEqual(len(self.paths), 2)
        candidate.close.assert_called_once()
        active.close.assert_called_once()
        self.assertEqual(self.control.node_metrics(), {})
