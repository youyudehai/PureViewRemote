"""Multiple permitted relay addresses, local opt-in and actual next hop reporting."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from config import AppConfig, DEFAULT_EASYTIER_PEERS, SHANGHAI_RELAY
from client_tunnel import EasyTierClientTunnel
from easytier_mgr import EasyTierManager
from tests.test_relay_choice import PEERS, TARGET, snapshot


class MultiRelayTests(unittest.TestCase):
    def test_shanghai_is_explicit_and_reversible_and_keeps_original_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = AppConfig.load(path)
            self.assertEqual(cfg.easytier.active_peers, DEFAULT_EASYTIER_PEERS)
            cfg.easytier.shanghai_relay = True
            cfg.save(path)
            cfg = AppConfig.load(path)
            nodes = [*DEFAULT_EASYTIER_PEERS, SHANGHAI_RELAY]
            self.assertEqual(cfg.easytier.active_peers, nodes)
            with (
                patch("easytier_mgr._pick_free_port", side_effect=[15888, 11010]),
                patch("easytier_mgr._inspect_core_flags", return_value={"--need-p2p"}),
                patch("easytier_mgr.get_physical_lan_ip", return_value="192.0.2.1"),
                patch("easytier_mgr.has_proxy_tun_adapter", return_value=False),
                patch("easytier_mgr.rewrite_peer_urls_bypass_fakeip", side_effect=lambda x, **kw: x),
            ):
                args = EasyTierManager(cfg.easytier).build_command(Path("dummy"))
            self.assertEqual([args[i + 1] for i, v in enumerate(args) if v == "--peers"], nodes)
            self.assertNotIn("--need-p2p", args)
            self.assertNotIn("--disable-p2p", args)
            self.assertNotIn("--latency-first", args)
            cfg.easytier.shanghai_relay = False
            cfg.save(path)
            self.assertEqual(AppConfig.load(path).easytier.active_peers, DEFAULT_EASYTIER_PEERS)

    def test_report_active_route_after_connection_only_and_bound_queries(self):
        t = EasyTierClientTunnel("11112222", "synthetic", peers=PEERS)
        t._active_nodes = PEERS
        rows = [{"ipv4": TARGET, "cost": "relay(2)", "lat_ms": "90", "nat_type": "FullCone"}]
        routes = snapshot()
        t._query_cli_json = Mock(side_effect=lambda *a, **kw: routes if kw.get("verbose") else rows)
        with patch("client_tunnel.time.monotonic", return_value=40) as clock:

            def check():
                return t._inspect_easytier_progress(clock() + 1, check_connector=False)[3]

            self.assertNotIn("relay.example", check())
            self.assertEqual(t._query_cli_json.call_count, 1)
            t.connected = True
            self.assertIn("relay.example:11010", check())
            self.assertIn("全锥型", check())
            self.assertNotIn("90 ms", check())
            self.assertEqual(t._query_cli_json.call_count, 5)
            clock.return_value += 8
            routes[-1]["route"]["next_hop_peer_id"] = 2
            self.assertIn("192.0.2.4:11010", check())
            rows[0]["cost"] = "p2p"
            self.assertNotIn("192.0.2.4", check())
            self.assertEqual(t._relay_label, "")
