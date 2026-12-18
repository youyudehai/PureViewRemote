"""Offline EasyTier 2.6.4 snapshots. No DNS, sockets or CLI processes."""

from ipaddress import IPv4Address
import unittest

from link_route import active_relay_label, has_multiple_relays


TARGET = "10.126.126.1"
PEERS = ["udp://192.0.2.4:11010", "tcp://192.0.2.4:11010", "udp://relay.example:11010"]


def connection(url):
    return {"is_client": True, "is_closed": False, "tunnel": {"remote_addr": {"url": url}}}


def snapshot():
    # -v peer returns PeerRoutePair. A distant target has a route but no live peer.
    return [
        {"route": {"peer_id": 2, "cost": 1, "hostname": "PublicServer_same"},
         "peer": {"peer_id": 2, "conns": [connection(PEERS[0]), connection(PEERS[1])]}},
        {"route": {"peer_id": 3, "cost": 1, "hostname": "PublicServer_same"},
         "peer": {"peer_id": 3, "conns": [connection(PEERS[2])]}},
        {"route": {"peer_id": 4, "cost": 2, "next_hop_peer_id": 3,
                   "next_hop_peer_id_latency_first": 2, "path_latency": 54,
                   "ipv4_addr": {"address": {"addr": int(IPv4Address(TARGET))}, "network_length": 24}},
         "peer": None},
    ]


class RelayChoiceTests(unittest.TestCase):
    def test_protocols_do_not_inflate_relay_count(self):
        self.assertFalse(has_multiple_relays([]))
        self.assertFalse(has_multiple_relays(PEERS[:2]))
        self.assertTrue(has_multiple_relays(PEERS))
        self.assertFalse(has_multiple_relays([PEERS[2], "tcp://Relay.EXAMPLE.:11010/"]))
        self.assertFalse(has_multiple_relays(["udp://[2001:db8::2]:11010", "tcp://[2001:db8:0::2]:11010"]))
        self.assertTrue(has_multiple_relays([PEERS[0], "udp://192.0.2.4:11011"]))

    def test_exact_default_next_hop_survives_reordering_and_failover(self):
        pairs = snapshot()
        pairs[1]["peer"]["conns"][0]["tunnel"]["resolved_remote_addr"] = {"url": "udp://192.0.2.8:11010"}
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "relay.example:11010")
        self.assertEqual(active_relay_label(pairs, TARGET + "0", PEERS), "")
        pairs[2]["route"]["next_hop_peer_id"] = 2
        verbose_route = {"peer_routes": pairs[::-1], "node_info": {"config": "private"}}
        self.assertEqual(active_relay_label(verbose_route, TARGET + "/24", PEERS), "192.0.2.4:11010")

    def test_only_verified_endpoints_are_shown(self):
        pairs = snapshot()
        pairs[1]["route"]["hostname"] = "PublicServer_192.0.2.4:11010\nP2P"
        conn = pairs[1]["peer"]["conns"][0]
        conn["tunnel"] = {"remote_addr": {"url": "udp://192.0.2.8:11010"}}
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "")
        conn["tunnel"]["resolved_remote_addr"] = {"url": "udp://[2001:db8::8]:11010"}
        extra = PEERS + ["udp://[2001:db8::8]:11010"]
        self.assertEqual(active_relay_label(pairs, TARGET, extra), "[2001:db8::8]:11010")
        conn["is_client"] = False
        self.assertEqual(active_relay_label(pairs, TARGET, extra), "")
        for unsafe in ("udp://admin:pass@node.example:11010", "udp://foo:11010?token=secret",
                       "tcp://foo:11010\nP2P", "udp://[::a:b:z]:11010", "udp://foo:65536"):
            pairs[1]["peer"]["conns"] = [connection(unsafe)]
            self.assertEqual(active_relay_label(pairs, TARGET, PEERS + [unsafe]), "")

    def test_default_connection_id_resolves_ambiguous_endpoints(self):
        pairs = snapshot()
        peer = pairs[1]["peer"]
        peer["conns"].append(dict(connection(PEERS[0]), conn_id="12345678-90ab-cdef-9988-776655443322"))
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "")
        peer["default_conn_id"] = {"part1": 0x12345678, "part2": 0x90ABCDEF,
                                   "part3": 0x99887766, "part4": 0x55443322}
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "192.0.2.4:11010")
        peer["conns"][1]["is_closed"] = True
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "relay.example:11010")

    def test_unknown_direct_or_conflicting_snapshots_do_not_claim_a_relay(self):
        pairs = snapshot()
        for bad in (None, {}, [], [None, {}], pairs + pairs, pairs[2:], [{"ipv4": TARGET, "path_len": 2}]):
            self.assertEqual(active_relay_label(bad, TARGET, PEERS), "")
        for change in ({"cost": 1}, {"next_hop_peer_id": 4}, {"next_hop_peer_id": None},
                       {"ipv4_addr": {"address": {"addr": -1}}}, {"ipv4_addr": {"address": None}}):
            pairs = snapshot()
            pairs[2]["route"].update(change)
            self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "")
        pairs = snapshot()
        pairs[1]["peer"]["peer_id"] = 2
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "")
        pairs = snapshot()
        pairs[2]["peer"] = {"peer_id": 4, "conns": [connection("udp://192.0.2.12:11010")]}
        self.assertEqual(active_relay_label(pairs, TARGET, PEERS), "")
