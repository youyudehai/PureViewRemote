"""Session lifecycle tests using private local pipes, dummy SDL and simulated UDP."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import client_tunnel as tunnel
import native_viewer as viewer


TARGET = ("127.0.0.1", 18444)


def response(kind, **message):
    return viewer.MAGIC + bytes([kind]) + json.dumps(message).encode(), TARGET


class ViewerSignalTests(unittest.TestCase):
    def make_viewer(self, password=None):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            v = viewer.NativeRemoteViewer(*TARGET, "", client_name="test", password=password)
        parent, v._session_pipe = tunnel.Pipe()
        self.addCleanup(v._session_pipe.close)
        self.addCleanup(parent.close)
        return v, parent

    def test_password_success_is_reported_once_after_challenge_and_approval(self):
        v, parent = self.make_viewer(password="test-only password")
        v.sock.recvfrom.side_effect = [
            response(viewer.S_AUTH_PENDING, type="auth_challenge", proof_mode="password",
                     device_id="12345678", nonce="aa" * 32),
            response(viewer.S_AUTH_PENDING, message="pending"),
            response(viewer.S_AUTH_OK), response(viewer.S_AUTH_OK), OSError(),
        ]
        v._rx_loop()
        self.assertTrue(v.authenticated)
        self.assertTrue(parent.poll(1))
        self.assertEqual(parent.recv_bytes(1), b"A")
        self.assertFalse(parent.poll())

    def test_denial_pending_malformed_or_spoofed_success_never_saves_login(self):
        success = response(viewer.S_AUTH_OK)
        for password, packet in (
            ("test-only password", success),
            (None, response(viewer.S_AUTH_PENDING)),
            (None, response(viewer.S_AUTH_FAIL)),
            (None, (success[0][:3] + b"not-json", TARGET)),
            (None, response(viewer.S_AUTH_OK, monitors="invalid")),
            (None, (success[0], ("127.0.0.1", 9999))),
        ):
            with self.subTest(packet=packet):
                v, parent = self.make_viewer(password)
                v.sock.recvfrom.side_effect = [packet, OSError()]
                v._rx_loop()
                self.assertFalse(v.authenticated)
                self.assertFalse(parent.poll())

    def test_stop_during_pending_approval_sends_disconnect(self):
        v, parent = self.make_viewer()
        v._auth_sent = True
        v._init_audio = v._rx_loop = lambda: None

        def stop(*args):
            self.assertEqual(wait.call_count, 1, "viewer ignored the stop request")
            parent.send_bytes(b"X")
            return 0

        with (
            patch.dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software"),
            patch.object(viewer, "enable_dpi_awareness"),
            patch.object(viewer, "_render_status_splash_bgra", return_value=bytes(1280*720*4)),
            patch.object(viewer.sdl2, "SDL_WaitEventTimeout", side_effect=stop) as wait,
        ):
            self.assertEqual(v.run(), 0)
            wait.assert_called_once()
        v.sock.sendto.assert_called_once_with(viewer.MAGIC + bytes([viewer.C_DISCONNECT]), TARGET)
        v.sock.close.assert_called_once()

    def test_launcher_exit_also_closes_viewer(self):
        v, parent = self.make_viewer()
        self.assertFalse(v._launcher_requested_stop())
        parent.close()
        self.assertTrue(v._launcher_requested_stop())

    def test_real_child_inherits_both_pipes_without_stdin_or_network(self):
        program = """
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv.pop(1))
import native_viewer as v
sys.stdin = None

def run(self):
    self.sock.recvfrom.side_effect = [(v.MAGIC + bytes([v.S_AUTH_OK]) + b'{}', self.target), OSError()]
    self._rx_loop()
    assert self.authenticated
    assert self._session_pipe.poll(10) and self._launcher_requested_stop()
    return 0

with (patch.object(v.socket, 'socket'), patch.object(v, 'disable_udp_connreset'),
      patch.object(v, '_detect_preferred_hwaccel', return_value=None),
      patch.object(v.access_keys, 'load_controller_key', return_value=None),
      patch.object(v.logging, 'FileHandler'), patch.object(v.logging, 'basicConfig'),
      patch.object(v.NativeRemoteViewer, 'run', run)):
    sys.exit(v.main(sys.argv[1:]))
"""
        cmd = [sys.executable, "-B", "-c", program, str(Path(viewer.__file__).parent),
               "--host", TARGET[0], "--port", str(TARGET[1])]
        parent, child = tunnel.Pipe()
        with parent:
            with child, patch.object(tunnel.subprocess, "Popen", wraps=subprocess.Popen) as launch:
                proc = tunnel._launch_viewer(cmd, "test-only code", False, "", child.fileno())
            try:
                self.assertNotIn("test-only code", str(launch.call_args))
                self.assertTrue(parent.poll(15))
                self.assertEqual(parent.recv_bytes(1), b"A")
                parent.send_bytes(b"X")
                self.assertEqual(proc.wait(timeout=10), 0)
            finally:
                tunnel.EasyTierClientTunnel._terminate(proc)


class LauncherLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.messages = []
        self.client = tunnel.EasyTierClientTunnel(
            "12345678", "test-only", on_status=lambda *args: self.messages.append(args),
        )

    def test_direct_and_lan_close_drain_any_final_success_and_never_reopen(self):
        for target, authorized in (("127.0.0.1", True), ("12345678", False)):
            self.messages.clear()
            c = tunnel.EasyTierClientTunnel(target, "test-only", on_status=self.client.on_status)
            parent, child = tunnel.Pipe()
            proc = Mock()
            proc.poll.return_value = 0
            if authorized:
                child.send_bytes(b"A")
            with (
                patch.object(tunnel, "discover_host_on_lan", return_value=("192.0.2.1", 8443, True)),
                patch.object(tunnel, "_probe_udp_hello", return_value=True),
                patch.object(tunnel, "Pipe", return_value=(parent, child)),
                patch.object(tunnel, "_launch_viewer", return_value=proc) as launch,
            ):
                c._worker(True)
                self.assertFalse(c.open_window())
                launch.assert_called_once()
            states = [s for s, _ in self.messages]
            self.assertEqual(states, ["connecting", "connected"] + ["authenticated"] * authorized + ["stopped"])
            self.assertEqual(self.messages[-1][1], "远控窗口已关闭，连接已断开。")
            self.assertNotIn("test-only", str(self.messages))
            self.assertFalse(c.connected)
            self.assertTrue(parent.closed and child.closed)
            self.assertIsNone(c._viewer_proc)

    def test_abnormal_exit_reports_only_the_unsigned_code_once(self):
        for status, code in ((1, "0x00000001"), (-1073741819, "0xC0000005"), (3221225477, "0xC0000005")):
            with self.subTest(status=status):
                messages = []
                client = tunnel.EasyTierClientTunnel(
                    "12345678", "test-only", on_status=lambda *args: messages.append(args))
                client._viewer_proc = proc = Mock()
                proc.args = ["viewer", "--name", "PRIVATE_NAME"]
                proc.poll.return_value = status
                client.connected = True
                with self.assertLogs(tunnel.log, "WARNING") as records:
                    self.assertFalse(client._viewer_active())
                    self.assertFalse(client._viewer_active())
                    client._emit("stopped", "stale stop")
                self.assertFalse(client.connected)
                self.assertEqual(len(messages), 1)
                self.assertEqual(messages[0][0], "error")
                self.assertIn("异常退出", messages[0][1])
                self.assertIn(code, messages[0][1])
                self.assertEqual(len(records.output), 1)
                self.assertIn(code, records.output[0])
                for private in ("12345678", "test-only", "PRIVATE_NAME"):
                    self.assertNotIn(private, str(records.output) + str(messages))

    def test_cancel_racing_nonzero_exit_does_not_report_a_crash(self):
        c = self.client
        c._viewer_proc = proc = Mock()

        def poll():
            c.cancel()
            return 1

        proc.poll.side_effect = poll
        with self.assertNoLogs(tunnel.log, "WARNING"):
            self.assertFalse(c._viewer_active())
        self.assertEqual(self.messages, [])

    def test_mesh_close_during_route_query_stops_core_without_late_update(self):
        c = self.client
        c.local_udp_port = 18444
        c._proc = core = Mock()
        core.poll.return_value = None
        proc = Mock()
        proc.poll.return_value = None
        parent, child = tunnel.Pipe()
        child.send_bytes(b"A")
        scene = iter([(True, True, False, "中继转发"), (True, True, True, "P2P")])
        now = 0.0

        def inspect(*args, **kwargs):
            snapshot = next(scene)
            if snapshot[2]:
                proc.poll.return_value = 0
            return snapshot

        def wait(seconds):
            nonlocal now
            now += seconds
            self.assertLess(now, 5)

        with (
            patch.object(c, "_run", side_effect=lambda auto: c._mesh_ready(auto, 0)),
            patch.object(c, "_inspect_easytier_progress", side_effect=inspect),
            patch.object(c._stop_evt, "wait", side_effect=wait),
            patch.object(tunnel, "time", Mock(monotonic=lambda: now)),
            patch.object(tunnel, "Pipe", return_value=(parent, child)),
            patch.object(tunnel, "_launch_viewer", return_value=proc) as launch,
        ):
            c._worker(True)
        launch.assert_called_once()
        core.terminate.assert_called_once()
        self.assertIsNone(c._channel)
        self.assertIsNone(c._proc)
        self.assertEqual([s for s, _ in self.messages], ["connected", "authenticated", "stopped"])

    def test_cancel_signals_viewer_before_mesh_teardown_and_ignores_late_success(self):
        c = self.client
        c._viewer_proc = proc = Mock()
        c._proc = core = Mock()
        proc.poll.return_value = core.poll.return_value = None
        c._session_pipe, child = tunnel.Pipe()
        child.send_bytes(b"A")

        def finish(timeout):
            self.assertTrue(child.poll(1))
            self.assertEqual(child.recv_bytes(1), b"X")
            core.terminate.assert_not_called()
            proc.poll.return_value = 0

        proc.wait.side_effect = finish
        with child, patch.object(c, "_run", side_effect=lambda auto: c.cancel()):
            c._worker(True)
        proc.terminate.assert_not_called()
        core.terminate.assert_called_once()
        self.assertEqual(self.messages, [])

    def test_hung_viewer_does_not_keep_tunnel_alive(self):
        c = self.client
        c._viewer_proc = proc = Mock()
        c._proc = core = Mock()
        proc.poll.return_value = core.poll.return_value = None
        c._session_pipe, child = tunnel.Pipe()
        proc.wait.side_effect = [subprocess.TimeoutExpired("viewer", 0.75), 0]
        with child, patch.object(c, "_run", side_effect=lambda auto: c.cancel()):
            c._worker(True)
        proc.terminate.assert_called_once()
        core.terminate.assert_called_once()
        self.assertFalse(c.open_window())
        self.assertEqual(self.messages, [])
