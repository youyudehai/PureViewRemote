"""Live route titles with a local mapping and dummy SDL, without opening a network."""
import ctypes
import mmap
import os
import unittest
from unittest.mock import Mock, patch

import native_viewer as viewer
import route_channel as channel
from native_viewer import sdl2


DEFAULT = "默认 183.230.36.171:11010"
SHANGHAI = "上海电信 225284.xyz:11010"


class RouteTitleTests(unittest.TestCase):
    def setUp(self):
        self.channel = channel.RouteChannel()
        self.addCleanup(self.channel.close)
        if os.name == "nt":
            self.assertTrue(self.channel.name)
            self.reader = channel.open_reader(self.channel.name)
        else:
            # Exercise the identical binary layout without a Windows tagname.
            self.channel._mapping = mmap.mmap(-1, channel._SIZE)
            self.reader = channel.RouteReader(self.channel._mapping)

    def make_viewer(self):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            v = viewer.NativeRemoteViewer(
                "localhost", 0, "", client_name="test", link_label="1234 5678·中继", is_relay=True,
            )
        v._read_route = self.reader
        return v

    def test_coherent_snapshot_legacy_mode_and_version_wrap(self):
        self.assertEqual(self.reader(), "")
        for label in (DEFAULT, SHANGHAI, "relay.example:443", "[2001:db8::1]:8443") * 65:
            self.channel.publish("relay", label)
            self.assertEqual(self.reader(), "relay")
            self.assertEqual(self.reader.snapshot(), ("relay", label))
        self.channel.publish("direct", DEFAULT)
        self.assertEqual(self.reader.snapshot(), ("direct", ""))
        self.channel.publish("relay")
        self.assertEqual(self.reader.snapshot(), ("relay", ""))
        self.channel.publish("", SHANGHAI)
        self.assertEqual(self.reader.snapshot(), ("", ""))

    def test_concurrent_publication_retries_whole_snapshot(self):
        self.channel.publish("relay", DEFAULT)
        mapping = self.channel._mapping

        def read(key):
            value = mapping[key]
            if isinstance(key, slice) and DEFAULT.encode() in value:
                self.channel.publish("relay", SHANGHAI)
            return value

        proxy = Mock()
        proxy.__getitem__ = Mock(side_effect=read)
        self.assertEqual(channel.RouteReader(proxy).snapshot(), ("relay", SHANGHAI))

    def test_unsafe_or_unverified_labels_never_reach_the_title(self):
        for label in (
            "user:secret@relay.example:123", "tcp://relay.example:123", "relay.example:123?token=secret",
            "relay.example:123\nP2P", "relay.example:123\x00secret", "上海电信 relay.example:123",
            "relay.example:0", "relay.example:65536", "\u202erelay.example:123",
            "a" * 60 + "." + "b" * 40 + ":123", None,
        ):
            with self.subTest(label=label):
                self.channel.publish("relay", label)
                self.assertEqual(self.reader.snapshot(), ("relay", ""))
                self.assertNotIn(b"secret", self.channel._mapping[:])
        # Reject a malformed label even if a writer bypasses publication checks.
        record = bytearray(self.channel._mapping[:])
        record[channel._offset(record[0]) + 1] = 0xff
        self.assertEqual(channel.RouteReader(record).snapshot(), ("relay", ""))

    def test_relay_change_and_uncertainty_preserve_live_video_state(self):
        v = self.make_viewer()
        v.authenticated = True
        v._relay_trial_rate = 8
        v._relay_overrides = {"bitrate_mbps": (15, 10)}
        v._high_rtt_streak = 2
        v._rtt_samples.append((1, 73))
        for route, label, expected in (
            ("relay", DEFAULT, f"中继（{DEFAULT}）"),
            ("relay", SHANGHAI, f"中继（{SHANGHAI}）"),
            ("relay", "", "中继"),
            ("", DEFAULT, "路径待确认"),
            ("relay", DEFAULT, f"中继（{DEFAULT}）"),
        ):
            self.channel.publish(route, label)
            v._poll_route(5)
            self.assertEqual(v.link_label, "1234 5678·" + expected)
            self.assertTrue(v.is_relay)
            self.assertEqual(v._relay_trial_rate, 8)
            self.assertEqual(v._relay_overrides, {"bitrate_mbps": (15, 10)})
            self.assertEqual(v._high_rtt_streak, 2)
            self.assertEqual(list(v._rtt_samples), [(1, 73)])
        v.sock.sendto.assert_not_called()

    def test_sdl_title_changes_before_and_after_auth_without_waiting_for_telemetry(self):
        v = self.make_viewer()
        v._init_audio = v._rx_loop = lambda: None
        self.channel.publish("relay", DEFAULT)
        updates = iter([
            (10, False, "relay", DEFAULT), (10.1, False, "relay", SHANGHAI),
            (11, True, "relay", SHANGHAI), (11.1, True, "direct", DEFAULT),
            (11.2, True, "", SHANGHAI),
        ])

        def tick(ptr, timeout):
            item = next(updates, None)
            if item is None:
                ctypes.cast(ptr, ctypes.POINTER(sdl2.SDL_Event)).contents.type = sdl2.SDL_QUIT
                return 1
            stamp, v.authenticated, route, label = item
            clock.perf_counter.return_value = stamp
            self.channel.publish(route, label)
            v._poll_route(stamp)
            return 0

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "time") as clock,
            patch.object(sdl2, "SDL_WaitEventTimeout", tick),
            patch.object(sdl2, "SDL_CreateWindow", wraps=sdl2.SDL_CreateWindow) as create,
            patch.object(sdl2, "SDL_SetWindowTitle", wraps=sdl2.SDL_SetWindowTitle) as rename,
        ):
            self.assertEqual(v.run(), 0)
        self.assertIn(DEFAULT, create.call_args.args[0].decode())
        titles = [call.args[1].decode() for call in rename.call_args_list]
        self.assertEqual(len(titles), 5)
        self.assertIn(DEFAULT, titles[0])
        self.assertIn(SHANGHAI, titles[1])
        self.assertIn(SHANGHAI, titles[2])
        self.assertIn("网络 RTT", titles[2])
        self.assertIn("P2P直连", titles[3])
        self.assertIn("路径待确认", titles[4])
        self.assertNotIn("11010", "".join(titles[3:]))
