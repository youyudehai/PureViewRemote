"""Synthetic EasyTier snapshots. No public nodes, credentials or desktop capture."""
import os
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from client_tunnel import EasyTierClientTunnel
from config import AppConfig, DEFAULT_EASYTIER_PEERS, SHANGHAI_RELAY
from easytier_mgr import EasyTierManager
import node_diagnostics as diagnostics
from node_metrics import NodeMetric, connector, measurements, relay_caption
from tests import destroy_tk_root
from tests.test_relay_choice import PEERS, TARGET, connection, snapshot

UDP, TCP = DEFAULT_EASYTIER_PEERS
SH = SHANGHAI_RELAY
ALIAS = "tcp://192.0.2.1:11010"


def entry(url, us, loss, **kw):
    return dict(connection(url), stats={"latency_us": us}, loss_rate=loss, **kw)


def sample(*conns):
    return [{"peer": {"conns": list(conns)}}]


class MetricsTests(unittest.TestCase):
    def test_distinguish_protocols_match_original_and_ignore_inbound_or_closed(self):
        rows = sample(entry(UDP, 1, .55, is_closed=True), entry(SH, 1, .3, is_client=False),
                      entry(TCP, 17000, 0), entry(ALIAS, 7512, .02), entry(UDP, 9000, .06))
        aliases = {TCP: TCP, UDP: UDP, SH: ALIAS}
        self.assertEqual(measurements({"peer_routes": rows}, aliases), {
            UDP: NodeMetric(9, 6), TCP: NodeMetric(17, 0), SH: NodeMetric(7.512, 2),
        })
        self.assertEqual(relay_caption("192.0.2.1:11010", aliases), "上海电信 225284.xyz:11010")
        self.assertEqual(relay_caption("192.0.2.1:11010", {**aliases, ALIAS: ALIAS}), "192.0.2.1:11010")
        self.assertEqual(relay_caption("user:pw@node:443", aliases), "")

    def test_unmeasured_and_incomplete_are_never_assumed_healthy(self):
        for us, loss, expected in [
            (0, 0, {}), (None, None, {}), (True, False, {}), (-1, 1.1, {}),
            (0, 1, {SH: NodeMetric(None, 100)}), (42, None, {SH: NodeMetric(.042, None)}),
            (500, float("nan"), {SH: NodeMetric(.5, None)}),
        ]:
            self.assertEqual(measurements(sample(entry(SH, us, loss)), {SH: SH}), expected)
        for bad in (None, {}, "not-json", [None, {}], [{"peer": {"conns": 3}}]):
            self.assertEqual(measurements(bad, {SH: SH}), {})
        for bad in ("tcp://node.example:443?token=secret", {"url": {"url": SH}}, "abc", "", None):
            self.assertEqual(connector(bad), "")

    def test_live_sources_win_then_only_unmatched_valid_connectors_are_tested(self):
        client, host = Mock(), Mock()
        client.node_metrics.return_value = {UDP: NodeMetric(11, 2)}
        host.node_metrics.return_value = {UDP: NodeMetric(7, 0), TCP: NodeMetric(21, 5)}
        partial = []
        stop = threading.Event()
        stale = "tcp://token@invalid:100"
        with patch.object(diagnostics, "probe_missing", return_value={SH: NodeMetric(10, 0)}) as probe:
            results = diagnostics.collect([UDP, TCP, SH, stale], [(client, "client"), (host, "host")],
                                          stop, partial.append)
            probe.assert_called_once_with([SH], stop)
        self.assertEqual(results[UDP], (NodeMetric(11, 2), "client"))
        self.assertEqual(results[TCP], (NodeMetric(21, 5), "host"))
        self.assertEqual(results[SH], (NodeMetric(10, 0), "临时测试"))
        self.assertIsNone(results[stale][0])
        self.assertNotIn(SH, partial[0])

    def test_active_session_needs_no_added_connection(self):
        client = EasyTierClientTunnel("12345678", "offline", peers=[SH])
        client._proc = Mock()
        client._proc.poll.return_value = None
        client.connected = True
        client._node_aliases = {SH: ALIAS}
        client._query_cli_json = Mock(return_value=sample(entry(ALIAS, 1750, 0)))
        with patch.object(diagnostics, "probe_missing") as probe:
            stop = threading.Event()
            result = diagnostics.collect([SH], [(client, "active")], stop, Mock())
            self.assertEqual(result[SH], (NodeMetric(1.75, 0), "active"))
            client._query_cli_json.assert_called_once_with("peer", timeout=1.2, verbose=True)
            client.cancel()
            self.assertEqual(client.node_metrics(), {})
            stop.set()
            diagnostics.collect([UDP], [], stop, Mock())
            probe.assert_not_called()

    def test_host_metrics_follow_only_the_running_process(self):
        mgr = EasyTierManager(AppConfig().easytier)
        mgr._node_aliases = {TCP: TCP}
        mgr._query_cli_json = Mock(return_value=sample(entry(TCP, 24250, .04)))
        self.assertEqual(mgr.node_metrics(), {})
        mgr._proc = Mock(returncode=None)
        self.assertEqual(mgr.node_metrics(), {TCP: NodeMetric(24.25, 4)})
        mgr._query_cli_json.assert_called_once_with("peer", verbose=True)
        mgr._proc.returncode = 0
        self.assertEqual(mgr.node_metrics(), {})

    def test_one_or_two_relays_use_the_actual_next_hop_and_clear_stale_data(self):
        client = EasyTierClientTunnel("12345678", "offline")
        client.connected = True
        client._channel = Mock()
        routes = snapshot()
        routes[0]["peer"]["conns"] = [connection(UDP), connection(TCP)]
        routes[1]["peer"]["conns"] = [connection(ALIAS)]
        client._node_aliases = {UDP: UDP, TCP: TCP, SH: ALIAS}
        rows = [{"ipv4": TARGET, "cost": "relay(2)"}]
        client._query_cli_json = Mock(side_effect=lambda *a, **kw: routes if kw.get("verbose") else rows)
        with patch("client_tunnel.time.monotonic") as clock:
            for i, (nodes, hop, wanted) in enumerate([
                ([UDP, TCP], 2, "默认 183.230.36.171:11010"),
                ([UDP, TCP, ALIAS], 3, "上海电信 225284.xyz:11010"),
                ([UDP, TCP, ALIAS], 999, ""),
            ]):
                client._active_nodes = nodes
                clock.return_value = 10 + i*6
                routes[-1]["route"]["next_hop_peer_id"] = hop
                _, _, direct, label = client._inspect_easytier_progress(clock() + 1, check_connector=False)
                client._set_route(client._route_mode(direct, label), label)
                client._channel.publish.assert_called_with("relay", wanted)


@unittest.skipUnless(os.name == "nt" or os.environ.get("DISPLAY"), "Requires Windows Tk or Xvfb")
class DiagnosticsWindowTests(unittest.TestCase):
    def test_compact_node_editor_distinguishes_unsaved_probe_and_restores_defaults(self):
        if os.name != "nt":
            self.enterContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app as gui
        app = gui.PureViewGUI.__new__(gui.PureViewGUI)
        app.root = gui.tk.Tk()
        self.addCleanup(destroy_tk_root, app.root)
        app.root.report_callback_exception = Mock()
        app._theme, app._diagnostics, app._px = "light", None, int
        app.config, app.host = AppConfig(), Mock()
        with patch.object(gui.tk.Toplevel, "winfo_screenheight", return_value=480):
            app._open_node_settings()
        app.root.update()
        body = app._node_editor.winfo_children()[0]
        editor = body.children["peers"]
        self.assertEqual(int(editor["height"]), 2)
        editor.delete("1.0", "end")
        editor.insert("1.0", "  , \n ")
        body.children["shanghai"].invoke()
        app.root.update()

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        hint = next(w for w in widgets(body) if isinstance(w, gui.tk.Label) and "可单独测速" in w["text"])
        actions = {w._text: w for w in widgets(body) if isinstance(w, gui.Action)}
        with patch.object(gui.messagebox, "showwarning") as warn:
            actions["保存并生效"].invoke()
            warn.assert_called_once()
        actions["恢复默认节点"].invoke()
        app.root.update()
        self.assertEqual(editor.get("1.0", "end-1c").splitlines(), DEFAULT_EASYTIER_PEERS)
        self.assertIn("单节点", hint["text"])
        self.assertTrue(actions["保存并生效"].winfo_ismapped())
        app.host.save_settings.assert_not_called()
        app.root.report_callback_exception.assert_not_called()

    def test_unsaved_nodes_retest_theme_and_cancel_without_reconfiguring(self):
        if os.name != "nt":
            self.enterContext(patch.dict(sys.modules, {"input_win": Mock()}))
        import gui_app as gui
        app = gui.PureViewGUI.__new__(gui.PureViewGUI)
        app.root = gui.tk.Tk()
        self.addCleanup(destroy_tk_root, app.root)
        app.root.report_callback_exception = Mock()
        app.config = AppConfig(device_id="11112222", pin="888888")
        app.host, app.client_tunnel = Mock(server=None), None
        app._exiting = app.show_pin = False
        app._build_ui()
        app._open_node_settings()
        app.root.update()
        body = app._node_editor.winfo_children()[0]
        shanghai = next(w for w in body.winfo_children() if w.winfo_name() == "shanghai")
        shanghai.invoke()
        test = next(button for group in body.winfo_children() for button in group.winfo_children()
                    if getattr(button, "_text", "") == "节点测速")
        with patch.object(diagnostics, "probe_missing", return_value={SH: NodeMetric(13.5, 3)}) as probe:
            test.invoke()
            dialog = app._diagnostics
            deadline = time.monotonic() + 4
            while dialog.timer and time.monotonic() < deadline:
                app.root.update()
                time.sleep(.01)
            self.assertIsNone(dialog.timer)
            probe.assert_called_once_with([UDP, TCP, SH], dialog.stop)
            captions = [w["text"] for row in dialog.table.winfo_children() for w in row.winfo_children()]
            self.assertIn("13.5 ms", captions)
            self.assertIn("3%", captions)
            self.assertEqual(captions.count("暂无响应"), 2)
            app._theme = "light"
            app._paint_theme()
            self.assertEqual(dialog.window["bg"], "#f3f6fc")
            started = threading.Event()

            def wait_for_cancel(urls, stop):
                started.set()
                stop.wait(3)
                return {}

            probe.side_effect = wait_for_cancel
            dialog.again.invoke()
            self.assertTrue(started.wait(2))
            shanghai.invoke()
            app.root.update()
            self.assertTrue(dialog.stop.is_set())
            dialog.worker.join(2)
            self.assertFalse(dialog.worker.is_alive())
            self.assertIsNone(app._diagnostics)
        app.host.save_settings.assert_not_called()
        self.assertFalse(app.config.easytier.shanghai_relay)
        app.root.report_callback_exception.assert_not_called()
