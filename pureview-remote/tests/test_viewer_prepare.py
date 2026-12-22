"""Separate import from admission. No real sign-in, transport or GPU required."""
import json
import sys
import unittest
from unittest.mock import Mock, patch

import client_tunnel as tunnel
import native_viewer as viewer
from tests.test_account_controller import DEVICE, SEED, client


def request():
    return dict(args=["--host", "127.0.0.1", "--port", "18444", "--relay", "--route-channel", "test",
                      "--resolution-mode", "remote", "--resolution-override", "--relay-option", "Node"],
                device_id=DEVICE, account_seed=SEED, account_resume=True)


class StandbyProcessTests(unittest.TestCase):
    def setUp(self):
        self.control = Mock()
        self.control.poll.return_value = True
        opened = self.enterContext(patch.object(viewer, "_open_session_pipe"))
        opened.return_value.__enter__.return_value = self.control
        self.create = self.enterContext(patch.object(viewer, "NativeRemoteViewer"))
        self.enterContext(patch.object(viewer.logging, "basicConfig"))
        self.enterContext(patch.object(viewer.logging, "FileHandler"))

    def dispatch(self, data):
        self.control.recv_bytes.return_value = data
        return viewer.main(["--standby", "123"])

    def test_cancel_and_timeout_do_not_open_a_window_or_start_a_session(self):
        self.assertEqual(self.dispatch(b"X"), 0)
        self.control.send_bytes.assert_called_once_with(b"R")
        self.control.recv_bytes.assert_called_once_with(4096)
        self.control.poll.return_value = False
        self.assertEqual(self.dispatch(json.dumps(request()).encode()), 0)
        self.control.poll.assert_called_with(24)
        self.control.recv_bytes.assert_called_once()
        self.create.assert_not_called()

    def test_standby_requires_trusted_local_mesh_and_same_private_pipe(self):
        for changed in ({"account_resume": 1}, {"account_seed": "bad"}, {"device_id": ""},
                        {"trust_key": SEED}, {"args": 1}, {"args": ["--host", "192.0.2.1", "--port", "99"]},
                        {"args": ["--host", "127.0.0.1", "--port", "0"]},
                        *({"args": request()["args"] + [field, "4"]}
                          for field in ("--auth-pipe", "--session-pipe", "--pin"))):
            with self.subTest(fields=list(changed)):
                self.assertEqual(self.dispatch(json.dumps({**request(), **changed}).encode()), 2)
        self.assertEqual(self.dispatch(b"not json"), 2)
        self.control.recv_bytes.side_effect = EOFError()
        self.assertEqual(self.dispatch(None), 2)
        self.create.assert_not_called()

    def test_trusted_activation_attaches_original_pipe_and_viewer_settings(self):
        self.create.return_value.run.return_value = 0
        data = request()
        data["args"] += ["--relay-enabled", "1"]
        self.assertEqual(self.dispatch(json.dumps(data).encode()), 0)
        args = self.create.call_args.kwargs
        self.assertEqual(args["device_id"], DEVICE)
        self.assertEqual(args["account_key"].private_bytes_raw().hex(), SEED)
        self.assertTrue(args["is_relay"] and args["resolution_override"] and args["account_resume"])
        self.assertIs(self.create.return_value._session_pipe, self.control)
        self.assertEqual(self.create.return_value._relay_options, ("Node",))
        self.assertEqual(self.create.return_value._relay_enabled, 1)
        self.create.return_value.run.assert_called_once_with()


class EarlyLaunchTests(unittest.TestCase):
    def setUp(self):
        self.c = client(account_resume=True)
        self.c.local_udp_port = 18444
        self.proc, self.pipe = Mock(), Mock()
        self.proc.poll.return_value = None
        self.enterContext(patch.object(tunnel, "is_frozen", return_value=True))
        self.prepare = self.enterContext(patch.object(tunnel, "_prepare_viewer", return_value=(self.proc, self.pipe)))

    def test_preparation_contains_no_secret_and_only_one_viewer_is_used_after_retry(self):
        c = self.c
        c._prepare_resume()
        self.prepare.assert_called_once_with([sys.executable, "--viewer"])
        self.pipe.send_bytes.assert_not_called()
        self.assertIsNone(c._viewer_proc)
        c.local_udp_port += 20
        self.assertTrue(c.open_window())
        self.assertTrue(c.open_window())
        self.pipe.send_bytes.assert_called_once()
        data = json.loads(self.pipe.send_bytes.call_args.args[0])
        self.assertEqual(data["account_seed"], SEED)
        self.assertNotIn(c._account_mesh, str(data))
        self.assertEqual(data["args"][data["args"].index("--port")+1], "18464")
        self.assertIs(c._viewer_proc, self.proc)
        self.assertIsNone(c._account_seed)
        self.assertIsNone(c._prepared)

    def test_cancel_without_hello_closes_pipe_and_terminates_process(self):
        c = self.c
        with patch.object(c, "_run", side_effect=lambda _: c._prepare_resume()):
            c._worker(True)
        self.pipe.send_bytes.assert_not_called()
        self.pipe.close.assert_called_once()
        self.proc.terminate.assert_called_once()
        self.assertIsNone(c._prepared)
        self.assertIsNone(c._account_seed)

    def test_first_login_and_non_account_sessions_have_no_standby(self):
        client()._prepare_resume()
        tunnel.EasyTierClientTunnel(DEVICE, "1234")._prepare_resume()
        self.c.cancel()
        self.c._prepare_resume()
        self.prepare.assert_not_called()

    def test_unavailable_preload_falls_back_before_sending_credentials(self):
        self.c._prepare_resume()
        self.proc.poll.return_value = 1
        with patch.object(tunnel, "_launch_viewer") as regular:
            self.assertTrue(self.c.open_window())
            self.addCleanup(self.c._session_pipe.close)
        self.pipe.close.assert_called_once()
        self.pipe.send_bytes.assert_not_called()
        regular.assert_called_once()
        self.assertTrue(regular.call_args.kwargs["account_resume"])
        self.assertEqual(regular.call_args.kwargs["account_seed"], SEED)
