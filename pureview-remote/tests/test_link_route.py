"""Offline EasyTier CLI snapshots, including the controller's own DHCP row."""

import unittest

from link_route import inspect_peers


TARGET = "10.126.126.1"
PUBLIC = {"hostname": "PublicServer_test", "cost": "p2p"}


class LinkRouteTests(unittest.TestCase):
    def test_exact_host_with_optional_cidr_and_custom_target(self):
        for host, target in [(TARGET, TARGET + "/24"), ("10.8.16.7/24", "10.8.16.7")]:
            for cost in ("p2p", " P2P ", "direct", 1, 1.0, "1", "1.00"):
                with self.subTest(target=target, cost=cost):
                    row = {"ipv4": host, "cost": cost, "lat_ms": "0.25", "tunnel_proto": "udp"}
                    pub, found, direct, text = inspect_peers([row, PUBLIC], target)
                    self.assertEqual((pub, found, direct), (True, True, True))
                    self.assertIn("P2P", text)
                    self.assertIn("0.25 ms", text)
                    self.assertIn("UDP", text)

    def test_prefixes_names_and_public_nodes_do_not_select_target(self):
        peers = [
            {"hostname": "PureView-PC", "ipv4": TARGET + "0/24", "cost": "p2p"},
            {"hostname": "PureView", "ipv4": TARGET + "01", "cost": 1},
            {"hostname": "PureView-PC", "cost": "p2p"},
            {**PUBLIC, "ipv4": TARGET},
        ]
        self.assertEqual(inspect_peers(peers, TARGET), (True, False, False, ""))
        self.assertEqual(inspect_peers(peers, "10.12.34.5"), (True, False, False, ""))

    def test_local_entries_never_establish_connectivity(self):
        self_rows = [
            {"cost": "Local"}, {"cost": "SELF"}, {"cost": 0}, {"cost": "0"},
            {"hostname": "PV-Client-work"}, {"hostname": "Self"}, {"hostname": "local"}, {"is_self": True}, {"is_local": True},
        ]
        rows = [{"ipv4": TARGET, "cost": "p2p", **item} for item in self_rows]
        self.assertEqual(inspect_peers(rows, TARGET), (False, False, False, ""))
        self.assertEqual(inspect_peers([{**PUBLIC, "cost": "Local"}], TARGET), (False, False, False, ""))

    def test_only_target_cost_matters(self):
        for cost in ("Relay(1)", "relay", "RELAY(32)", 2, 3.0, "4"):
            with self.subTest(cost=cost):
                target = {"ipv4": TARGET, "cost": cost, "lat_ms": 0, "tunnel_proto": "tcp"}
                decoy = {"hostname": "PureView-PC", "ipv4": TARGET + "0", "cost": "p2p"}
                for peers in ([PUBLIC, target, decoy], [decoy, target, PUBLIC]):
                    pub, found, direct, text = inspect_peers(peers, TARGET)
                    self.assertEqual((pub, found, direct), (True, True, False))
                    self.assertIn("中继", text)
                    self.assertNotIn("P2P", text)
                    self.assertIn("0 ms", text)
                    self.assertIn("TCP", text)

    def test_relay_nat_diagnostics_are_local_and_target_only(self):
        target = {"ipv4": TARGET, "cost": "relay(2)", "lat_ms": "73.0", "nat_type": "PortRestricted"}
        local = {"cost": "Local", "nat_type": "SymmetricEasyInc"}
        peers = [target, local, {**PUBLIC, "nat_type": "FullCone"}]
        _, _, direct, label = inspect_peers(peers, TARGET)
        self.assertFalse(direct)
        self.assertIn("预估 73 ms", label)
        self.assertIn("NAT 本端对称型 / 对端端口受限", label)
        target["nat_type"] = "OpenInternet\nP2P"
        self.assertIn("对端未知", inspect_peers(peers, TARGET)[3])
        self.assertNotIn("P2P", inspect_peers(peers, TARGET)[3])
        target["cost"] = "p2p"
        self.assertNotIn("NAT", inspect_peers(peers, TARGET)[3])

    def test_incomplete_or_conflicting_routes_are_not_direct(self):
        for cost in (None, True, "", "p2p via relay", "unknown", -1):
            row = {"ipv4": TARGET, "cost": cost, "lat_ms": "NaN", "tunnel_proto": "P2P\n"}
            self.assertEqual(inspect_peers([row], TARGET), (False, True, False, "路径待确认"))
        direct, relay = [{"ipv4": TARGET, "cost": c} for c in ("p2p", "relay(1)")]
        for peers in ([direct, relay], [relay, direct], [relay, direct, relay]):
            self.assertEqual(inspect_peers(peers, TARGET), (False, True, False, "路径待确认"))

    def test_invalid_cli_output_and_invalid_addresses(self):
        for bad in (None, {}, "", 0, [None, 3, "x", {}], [{"ipv4": TARGET + "/64"}]):
            self.assertEqual(inspect_peers(bad, TARGET), (False, False, False, ""))
        for ip in ("", "bad", "010.126.126.1", "::1", "1.2.3.4/invalid"):
            self.assertEqual(inspect_peers([PUBLIC, {"ipv4": ip, "cost": 1}], ip), (True, False, False, ""))
