"""Synthetic EasyTier snapshots only. No probes, sockets or subprocesses."""
import unittest

from node_metrics import NodeMetric
from relay_metrics import group_metric, relay_snapshot
from tests.test_relay_choice import PEERS, TARGET, connection, snapshot


UDP, TCP, SECOND = PEERS
FIRST_GROUP = {UDP: UDP, TCP: TCP}
GROUPS = (FIRST_GROUP, {}, {SECOND: SECOND})


def sample():
    rows = snapshot()
    udp, tcp = rows[0]["peer"]["conns"]
    udp.update(stats={"latency_us": 3000}, loss_rate=.12)
    tcp.update(stats={"latency_us": 11000}, loss_rate=.03)
    rows[1]["peer"]["conns"][0].update(stats={"latency_us": 15000}, loss_rate=0.0)
    return rows


class RelayMetricsTests(unittest.TestCase):
    def test_real_next_hop_not_the_latency_first_estimate_and_no_index_shift(self):
        rows = sample()
        self.assertEqual(relay_snapshot({"peer_routes": rows[::-1]}, TARGET + "/24", GROUPS),
                         (3, {1: NodeMetric(3, 12), 3: NodeMetric(15, 0)}))
        rows[-1]["route"]["next_hop_peer_id"] = 2
        self.assertEqual(relay_snapshot(rows, TARGET, GROUPS)[0], 1)
        self.assertEqual(relay_snapshot(rows, TARGET, ({}, {}, GROUPS[2])),
                         (None, {3: NodeMetric(15, 0)}))

    def test_default_socket_wins_and_missing_default_stats_are_never_imputed(self):
        rows = sample()
        peer = rows[0]["peer"]
        peer["default_conn_id"] = dict(part1=1, part2=2, part3=3, part4=4)
        tcp = peer["conns"][1]
        tcp["conn_id"] = "00000001-0000-0002-0000-000300000004"
        self.assertEqual(relay_snapshot(rows, TARGET, GROUPS)[1][1], NodeMetric(11, 3))
        tcp.pop("loss_rate")
        self.assertNotIn(1, relay_snapshot(rows, TARGET, GROUPS)[1])
        tcp["is_closed"] = True
        self.assertEqual(relay_snapshot(rows, TARGET, GROUPS)[1][1], NodeMetric(3, 12))

    def test_rewritten_alias_resolved_or_original_and_only_configured_protocol(self):
        rows = sample()
        alias = "udp://192.0.2.12:11010"
        conn = rows[1]["peer"]["conns"][0]
        conn["tunnel"]["resolved_remote_addr"] = {"url": alias}
        groups = ({}, {SECOND: alias})
        self.assertEqual(relay_snapshot(rows, TARGET, groups), (2, {2: NodeMetric(15, 0)}))
        conn["tunnel"] = {"remote_addr": alias}
        self.assertEqual(relay_snapshot(rows, TARGET, groups), (2, {2: NodeMetric(15, 0)}))
        conn["tunnel"] = {"remote_addr": alias.replace("udp", "tcp")}
        self.assertEqual(relay_snapshot(rows, TARGET, groups), (None, {}))

    def test_direct_needs_matching_ip_id_and_live_socket(self):
        rows = sample()
        row = rows[-1]
        row["route"]["cost"] = 1
        self.assertIsNone(relay_snapshot(rows, TARGET, GROUPS)[0])
        conn = dict(connection("udp://192.0.2.56:1337"), is_client=False)
        row["peer"] = {"peer_id": 4, "conns": [conn]}
        self.assertIsNone(relay_snapshot(rows, TARGET, GROUPS)[0])  # next hop is still a relay
        row["route"]["next_hop_peer_id"] = 4
        self.assertEqual(relay_snapshot(rows, TARGET, GROUPS)[0], 0)
        self.assertIsNone(relay_snapshot(rows, TARGET + "0", GROUPS)[0])
        self.assertIsNone(relay_snapshot(rows + [row], TARGET, GROUPS)[0])
        conn["is_closed"] = True
        self.assertIsNone(relay_snapshot(rows, TARGET, GROUPS)[0])
        conn["is_closed"] = False
        row["peer"]["peer_id"] = 9
        self.assertIsNone(relay_snapshot(rows, TARGET, GROUPS)[0])

    def test_unknown_untrusted_or_conflicting_routes_cannot_select_a_relay(self):
        for bad in (None, True, {}, "invalid", [None], [{"route": None}], [{"peer": {}}]):
            self.assertEqual(relay_snapshot(bad, TARGET, GROUPS), (None, {}))
        for change in ({"is_closed": True}, {"is_client": False}, {"tunnel": None}):
            rows = sample()
            rows[1]["peer"]["conns"][0].update(change)
            self.assertEqual(relay_snapshot(rows, TARGET, GROUPS), (None, {1: NodeMetric(3, 12)}))
        self.assertEqual(relay_snapshot(sample(), TARGET, ({SECOND: SECOND}, {SECOND: SECOND})),
                         (None, {}))
        self.assertIsNone(relay_snapshot(sample() * 2, TARGET, GROUPS)[0])

    def test_pinned_metric_does_not_assume_unknown_loss_is_zero(self):
        for ms, loss in [(None, 0), (1, None), (0, 0), (-1, 0), (True, False),
                         (1, float("nan")), (float("inf"), 1), (1, 101), (1, -1)]:
            self.assertIsNone(group_metric({UDP: NodeMetric(ms, loss)}, FIRST_GROUP))
        self.assertIsNone(group_metric({SECOND: NodeMetric(2, 0)}, FIRST_GROUP))
        self.assertEqual(group_metric({UDP: NodeMetric(3, 12), TCP: NodeMetric(5, 1)}, FIRST_GROUP),
                         NodeMetric(3, 12))
        self.assertEqual(group_metric({UDP: NodeMetric(3, 0), TCP: NodeMetric(5, 0)}, FIRST_GROUP),
                         NodeMetric(5, 0))
