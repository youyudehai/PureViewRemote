"""Local pipe, authenticated transport migration and frame delivery regression tests."""
import itertools
import json
from multiprocessing.connection import Pipe
from pathlib import Path
import struct
import unittest
from unittest.mock import Mock, patch

from client_tunnel import EasyTierClientTunnel
from native_viewer import NativeRemoteViewer
from node_metrics import NodeMetric
from relay_control import RelayControl
from tests.test_relay_choice import PEERS, TARGET, snapshot
import session_path
import udp_proto as udp


AUTO = ("127.0.0.1", 18001)
MANUAL = ("127.0.0.1", 18101)


class ViewerPathTests(unittest.TestCase):
    def setUp(self):
        with (patch("native_viewer.socket.socket"), patch("native_viewer.disable_udp_connreset"),
              patch("native_viewer._detect_preferred_hwaccel", return_value=None)):
            self.v = NativeRemoteViewer(*AUTO, "", client_name="test", password="only local test")
        self.c = EasyTierClientTunnel("12345678", "unused")
        self.c._viewer_proc = Mock()
        self.c._viewer_proc.poll.return_value = None
        self.c._session_pipe, self.v._session_pipe = Pipe()
        self.addCleanup(self.c._session_pipe.close)
        self.addCleanup(self.v._session_pipe.close)
        self.c._relays = RelayControl(Path("unused"), "test", "unused", "10.0.0.2", "10.0.0.1",
                                      8444, AUTO[1], ["tcp://example.test:11010"], {})
        self.addCleanup(self.c._relays.close)
        self.v._relay_options = self.c._relays.captions
        manual = patch("relay_control.ManualPath")
        self.path = manual.start().return_value
        self.addCleanup(manual.stop)
        self.path.port = MANUAL[1]
        self.host = session_path.SessionPath(b"test")
        self.now = 100.0

    def login(self, key=True):
        def response(kind, **fields):
            return udp.MAGIC + bytes([kind]) + json.dumps(fields).encode(), AUTO
        self.v.sock.recvfrom.side_effect = [
            response(udp.S_AUTH_PENDING, type="auth_challenge", device_id="12345678",
                     proof_mode="password", nonce="ab" * 32),
            response(udp.S_AUTH_OK, path_key=self.host.key.hex() if key else None),
            OSError(),
        ]
        self.v._rx_loop()
        self.assertTrue(self.v.authenticated)
        self.assertEqual(self.v._relay_available, key)
        self.assertTrue(self.c._viewer_active())
        self.assertTrue(self.c._auth_reported)
        auth = [json.loads(call.args[0][3:]) for call in self.v.sock.sendto.call_args_list
                if call.args[0][2] == udp.C_AUTH]
        self.assertEqual([msg.get("path_v") for msg in auth], [1, 1])
        self.v.sock.sendto.reset_mock()

    def cycle(self, advance=0.1):
        self.now += advance
        with patch("client_tunnel.time", Mock(monotonic=lambda: self.now)):
            self.v._path_tick(self.now)
            self.assertTrue(self.c._viewer_active())
            self.assertFalse(self.v._launcher_requested_stop())
            self.v._path_tick(self.now)

    def respond(self, endpoint, *, drop=False):
        data, source = self.v.sock.sendto.call_args.args
        self.assertEqual(source, endpoint)
        reply, moved = self.host.handle(data, source, self.now)
        if not drop:
            self.v._path_reply(reply, endpoint, self.now)
        return reply, moved

    def switch(self):
        self.v._choose_relay(1)
        self.assertTrue(self.v._relay_pending)
        self.cycle()
        self.cycle(0.6)
        self.assertEqual(self.v.target, AUTO)
        self.assertEqual(self.c._relays.selected, 0)
        self.respond(MANUAL)

    def automatic_relay(self, peers=PEERS):
        self.c._relays.close()
        self.c._relays = RelayControl(Path("unused"), "test", "unused", "10.126.126.2", TARGET,
                                      8444, AUTO[1], peers, {})
        self.addCleanup(self.c._relays.close)
        self.v._relay_options = self.c._relays.captions
        self.login()
        self.v._next_playback_report = self.v._playback_since = 0
        self.v.is_relay = self.v._user_manual_config = True
        self.v.server_fps = 60
        self.v.video_config.update(width=3840, height=2160, bitrate_mbps=30, fps=60, codec="hevc")
        self.path.metric = NodeMetric(24, 0)
        self.routes = snapshot()
        self.routes[-1]["route"]["next_hop_peer_id"] = 2
        for i, row in enumerate(self.routes[:2]):
            for conn in row["peer"]["conns"]:
                conn.update(stats={"latency_us": (4000, 24000)[i]}, loss_rate=0)
        self.c._active_nodes = peers
        self.c.connected = True
        self.c._query_cli_json = Mock(side_effect=lambda *a, **kw: self.routes if kw.get("verbose")
                                      else [{"ipv4": TARGET, "cost": "relay(2)"}])

    def playback(self, stalls):
        # Render six 1-second windows with low PINGs. No network loss is
        # visible to the heartbeats (e.g. TCP retransmits hidden below them).
        self.v._playback.presented(self.now)
        for window in range(1, 7):
            for i in range(1, 61):
                if window not in stalls or i <= 15 or i > 45:
                    self.v._playback.presented(self.now + i / 60)
            self.now += 1
            self.v._path_last_live = self.now
            self.v._decode_samples.append((self.now, 2))
            self.v._rtt_samples.append((self.now, 7))
            with patch("native_viewer.time", Mock(perf_counter=lambda: self.now)):
                self.v._report_playback(self.now)
            if window in (1, 3, 6):
                if self.c._relays.selected:
                    self.c._relays.observe(self.routes, self.now)
                else:
                    with patch("client_tunnel.time", Mock(monotonic=lambda: self.now)):
                        self.c._inspect_easytier_progress(self.now + 1, check_connector=False)
            self.cycle(0)

    def confirm_smart(self, endpoint):
        self.assertTrue(self.v._relay_pending)
        with patch("native_viewer.time", Mock(perf_counter=lambda: self.now)):
            self.respond(endpoint)
            self.respond(endpoint)
        self.cycle()
        self.assertEqual(self.v.target, endpoint)
        self.assertTrue(self.c._relays.automatic)
        self.assertEqual(self.v._relay_selected, 0)
        self.assertFalse(self.v._relay_pending)

    def test_actual_presentations_switch_and_revert_with_one_login_and_no_video_edit(self):
        self.automatic_relay()
        profile = self.v.video_config.copy()
        self.playback({2, 5})
        self.assertEqual(self.c._relays.pending, 2)
        self.cycle(0.6)
        self.assertEqual(self.v.target, AUTO)
        self.confirm_smart(MANUAL)
        self.assertIn("画面多次卡顿", self.v._relay_status)
        self.assertEqual(self.c._relays.selected, 2)
        self.assertEqual(self.v._path_active, 2)
        self.playback({2, 5})
        self.confirm_smart(AUTO)
        self.path.close.assert_called_once()
        self.assertIn("未改善", self.v._relay_status)
        self.assertEqual(self.v.video_config, profile)
        self.assertEqual({c.args[0][2] for c in self.v.sock.sendto.call_args_list},
                         {session_path.PROBE, session_path.COMMIT})

    def test_better_playback_stays_on_alternate_until_direct_confirmed_twice(self):
        self.automatic_relay()
        self.playback({3, 6})
        self.cycle(0.6)
        self.confirm_smart(MANUAL)
        self.playback(set())
        self.assertEqual(self.v.target, MANUAL)
        self.assertIsNone(self.c._relays.pending)
        self.routes[-1]["route"].update(cost=1, next_hop_peer_id=4)
        self.routes[-1]["peer"] = {"peer_id": 4, "conns": [{"is_closed": False}]}
        for _ in range(2):
            self.assertIsNone(self.c._relays.pending)
            self.now += 2.5
            self.v._path_last_live = self.now
            self.c._relays.observe(self.routes, self.now)
            self.cycle(0)
        self.confirm_smart(AUTO)
        self.assertIn("直连", self.v._relay_status)

    def test_unconfigured_shanghai_is_never_contacted_by_automatic_selection(self):
        self.automatic_relay(PEERS[:2])
        self.assertIn("上海", self.c._relays.captions[1])
        self.playback({2, 3, 5})
        self.path.start.assert_not_called()
        self.v.sock.sendto.assert_not_called()

    def test_candidate_with_bad_heartbeat_keeps_original_port(self):
        self.automatic_relay()
        self.path.metric = NodeMetric(6, 15)
        self.playback({2, 5})
        self.cycle(0.6)
        self.path.close.assert_called_once()
        self.v.sock.sendto.assert_not_called()
        self.assertFalse(self.v._relay_pending)
        self.assertEqual(self.v.target, AUTO)

    def test_alternate_that_delivers_pongs_but_no_decodable_frames_falls_back(self):
        self.automatic_relay()
        self.v._ever_decoded = True
        self.playback({3, 5})
        self.cycle(0.6)
        self.confirm_smart(MANUAL)
        self.now += 5
        self.v._path_last_live = self.now
        self.cycle(0)
        self.assertIn("未收到画面", self.v._relay_status)
        self.respond(AUTO)
        self.respond(AUTO)
        self.cycle()
        self.assertEqual(self.v.target, AUTO)
        self.assertEqual(self.v._relay_selected, 0)
        self.path.close.assert_called_once()

    def test_user_choice_preempts_background_preparation_and_stays_manual(self):
        self.automatic_relay()
        self.playback({3, 5})
        self.assertEqual(self.c._relays.pending, 2)
        self.v._choose_relay(1)
        self.cycle()
        self.cycle(0.6)
        self.respond(MANUAL)
        self.respond(MANUAL)
        self.cycle()
        self.assertEqual(self.v._relay_selected, 1)
        self.assertFalse(self.c._relays.automatic)
        self.playback({1, 3, 5})
        self.assertIsNone(self.c._relays.pending)

    def test_switch_and_return_use_same_authenticated_viewer_and_no_new_login(self):
        self.login()
        self.v._rtt_samples.append((100, 90))
        profile = self.v.video_config.copy()
        self.switch()
        ack, moved = self.respond(MANUAL, drop=True)
        self.assertTrue(moved)
        self.v._path_reply(ack, AUTO, self.now)
        self.v._path_reply(ack[:-1], MANUAL, self.now)
        self.assertEqual(self.v.target, AUTO)
        self.cycle(0.15)
        self.assertEqual(self.respond(MANUAL), (ack, False))
        self.assertFalse(self.v._rtt_samples)
        self.assertEqual(self.v.target, MANUAL)
        self.cycle()
        self.assertEqual(self.c._relays.selected, 1)
        self.assertFalse(self.v._relay_pending)
        self.v._choose_relay(0)
        self.cycle()
        self.respond(AUTO)
        self.path.close.assert_not_called()
        self.respond(AUTO)
        self.cycle()
        self.path.close.assert_called_once()
        self.assertEqual(self.c._relays.selected, 0)
        self.assertEqual(self.v.target, AUTO)
        self.assertEqual(self.v.video_config, profile)
        self.assertTrue(self.v.authenticated)
        self.assertEqual({call.args[0][2] for call in self.v.sock.sendto.call_args_list},
                         {session_path.PROBE, session_path.COMMIT})

    def test_unreachable_candidate_or_all_ack_lost(self):
        self.login()
        self.switch()
        delayed, _ = self.respond(MANUAL, drop=True)
        self.cycle(2.1)
        self.assertTrue(self.v._rollback)
        self.respond(AUTO)
        self.respond(AUTO)
        self.v._path_reply(delayed, MANUAL, self.now)
        self.cycle()
        self.assertEqual(self.host.address, AUTO)
        self.assertEqual(self.v.target, AUTO)
        self.assertEqual(self.c._relays.selected, 0)
        self.assertIn("恢复原线路", self.v._relay_status)
        self.path.close.assert_called_once()
        self.path.alive.return_value = False
        self.v._choose_relay(1)
        self.cycle()
        self.assertFalse(self.v._relay_pending)
        self.assertIsNone(self.c._relays.pending)
        self.assertIn("未切换", self.v._relay_status)

    def test_loss_of_media_and_heartbeat_initiates_automatic_return(self):
        self.login()
        self.switch()
        self.respond(MANUAL)
        self.cycle()
        self.cycle(2.2)
        self.respond(AUTO)
        self.respond(AUTO)
        self.cycle()
        self.assertEqual(self.c._relays.selected, 0)
        self.assertFalse(self.v._relay_pending)

    def test_disabled_on_old_host_and_before_authentication(self):
        self.v._choose_relay(1)
        self.assertFalse(self.v._relay_pending)
        self.login(key=False)
        self.v._choose_relay(1)
        self.cycle()
        self.path.start.assert_not_called()
        self.v.sock.sendto.assert_not_called()

    def test_receive_loop_ignores_old_port_and_drains_repaired_chain(self):
        self.login()
        v = self.v
        v._choose_relay(1)
        v._decode_assembled_frame = Mock()
        offer = b"M" + struct.pack(">BH", 1, MANUAL[1])
        v._path_queue.put(offer)
        def video(fid):
            return udp.pack_video_chunks(b"frame", frame_id=fid, is_keyframe=fid == 1,
                                         codec_id=udp.CODEC_H264, stream_gen=1, capture_ts_ms=0)[0]
        def packets():
            for kind in (session_path.PROBE, session_path.COMMIT):
                pkt = next(c.args[0] for c in v.sock.sendto.call_args_list if c.args[0][2] == kind)
                yield self.host.handle(pkt, MANUAL, 100)[0], MANUAL
            yield udp.MAGIC + bytes([udp.S_AUTH_FAIL]) + b"{}", AUTO
            for fid in (1, 3, 2):
                yield video(fid), MANUAL
            yield OSError()
        v.sock.recvfrom.side_effect = packets()
        with patch("native_viewer.time") as clock:
            clock.monotonic.side_effect = itertools.count(100, 0.001).__next__
            clock.perf_counter.return_value = 100
            v._rx_loop()
        self.assertEqual([c.args[0].frame_id for c in v._decode_assembled_frame.call_args_list], [1, 2, 3])
        self.assertFalse(v.auth_error)
        self.assertEqual(v.target, MANUAL)
