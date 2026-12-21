"""Same-account controller authentication. No real Graph account, network or desktop."""
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import access_keys
import client_tunnel as tunnel
import native_viewer as viewer
from tests.test_controller_auth import DEVICE, NONCE, TARGET, challenge, response


SEED = "ab" * 32
MESH = "cd" * 12
KEY = access_keys.Ed25519PrivateKey.from_private_bytes(bytes.fromhex(SEED))
PUBLIC = access_keys.public_key_hex(KEY)


def client(**overrides):
    args = dict(device_id=DEVICE, auth_code="", account_seed=SEED, account_mesh=MESH)
    return tunnel.EasyTierClientTunnel(**{**args, **overrides})


class AccountTunnelTests(unittest.TestCase):
    def test_invalid_or_mixed_grant_is_rejected_before_launch(self):
        for options in (dict(account_seed=None), dict(account_mesh=None), dict(account_mesh=MESH.upper()),
                        dict(account_seed=SEED + " "), dict(auth_code="1234"), dict(password_mode=True),
                        dict(device_id="127.0.0.1"), dict(device_id=""), dict(remote_port=65535)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                client(**options)

    def test_private_mesh_is_required_even_if_lan_responds(self):
        c = client()
        c.local_tcp_port = 18443
        core = Path("easytier-core.exe")
        with (patch.object(tunnel, "discover_host_on_lan") as discover,
              patch.object(tunnel, "find_easytier_binaries", return_value=(core, None)),
              patch.object(c, "_connect_mesh") as connect,
              patch.object(tunnel.webbrowser, "open") as browser):
            self.assertFalse(c.open_browser_window())
            c._worker(True)
            c._run(True)  # A spent grant must never fall back to PIN or LAN.
            discover.assert_not_called()
            browser.assert_not_called()
            connect.assert_called_once_with(core, tunnel.derive_easytier_credentials(DEVICE, "unused")[0], MESH, True)
            self.assertIsNone(c._account_seed)
            self.assertIsNone(c._account_mesh)

    def test_mesh_receives_only_the_derived_secret_in_its_environment(self):
        c = client()
        with (patch.object(tunnel, "_find_free_port", side_effect=lambda port, **kw: port),
              patch.object(tunnel, "mesh_process_options", return_value={"env": {"ET_PEERS": "ignored"}}),
              patch.object(tunnel.subprocess, "Popen") as launch):
            c._start_mesh(Path("core"), "group", MESH, "10.126.126.2", "0.0.0.0", False, [], False, set())
        self.assertEqual(launch.call_args.kwargs["env"], {"ET_NETWORK_SECRET": MESH})
        self.assertNotIn(MESH, str(launch.call_args.args))
        self.assertNotIn(SEED, str(launch.call_args))

    def test_real_viewer_pipe_transports_only_the_signing_seed_and_target(self):
        c = client()
        c.local_udp_port = TARGET[1]
        popen = subprocess.Popen
        check = (
            "import sys,native_viewer as v,access_keys as keys; "
            "key,password,did=v._read_viewer_auth(int(sys.argv[-1])); "
            "assert keys.public_key_hex(key)==sys.argv[1] and not password and did==sys.argv[2]"
        )

        def child(cmd, **kwargs):
            for secret in (SEED, MESH):
                self.assertNotIn(secret, str((cmd, kwargs)))
            self.assertEqual(cmd[-2], "--auth-pipe")
            return popen([sys.executable, "-B", "-c", check, PUBLIC, DEVICE, *cmd[-2:]],
                         cwd=Path(viewer.__file__).parent, **kwargs)

        with patch.object(tunnel.subprocess, "Popen", side_effect=child):
            self.assertTrue(c.open_window())
            self.addCleanup(c._session_pipe.close)
            self.assertEqual(c._viewer_proc.wait(timeout=20), 0)
            self.assertIsNone(c._account_seed)

    def test_malformed_pipe_message_cannot_choose_a_fallback(self):
        for extra in (dict(account_seed="invalid"), dict(device_id=""), dict(password_mode=False),
                      dict(auth_code="1234"), dict(account_mesh=MESH)):
            data = json.dumps({**dict(account_seed=SEED, device_id=DEVICE), **extra}).encode()
            with (patch.object(viewer.os, "name", "posix"),
                  patch.object(viewer.os, "fdopen", return_value=io.BytesIO(data)),
                  self.assertRaises(ValueError)):
                viewer._read_viewer_auth(1)

    def test_viewer_launcher_keeps_account_key_separate_from_saved_identity(self):
        with (patch.object(viewer.logging, "FileHandler"), patch.object(viewer.logging, "basicConfig"),
              patch.object(viewer, "NativeRemoteViewer") as create,
              patch.object(viewer, "_open_session_pipe"),
              patch.object(viewer, "_read_viewer_auth", return_value=(KEY, False, DEVICE)),
              patch.object(access_keys, "load_controller_key") as load):
            args = ["--port", "18444", "--auth-pipe", "3", "--session-pipe", "4"]
            self.assertEqual(viewer.main([*args, "--host", "192.0.2.1"]), 2)
            create.assert_not_called()
            viewer.main([*args, "--host", TARGET[0]])
            load.assert_not_called()
            fields = create.call_args.kwargs
            self.assertIs(fields["account_key"], KEY)
            self.assertEqual((fields["pin"], fields["controller_key"], fields["password"]), ("", None, None))


class AccountProofTests(unittest.TestCase):
    def exchange(self, *replies):
        with (patch.object(viewer.socket, "socket"), patch.object(viewer, "disable_udp_connreset"),
              patch.object(viewer, "_detect_preferred_hwaccel", return_value=None)):
            v = viewer.NativeRemoteViewer(*TARGET, "", account_key=KEY, device_id=DEVICE)
        v.sock.recvfrom.side_effect = [*replies, OSError()]
        v._receive_packets()
        packets = [call.args[0] for call in v.sock.sendto.call_args_list]
        return v, [json.loads(pkt[3:]) for pkt in packets if pkt[2] == viewer.C_AUTH]

    def test_proves_ownership_once_and_caches_only_the_response_for_retries(self):
        with patch.object(access_keys, "sign_challenge", wraps=access_keys.sign_challenge) as sign:
            v, sent = self.exchange(challenge("account"), challenge("account"), response(viewer.S_AUTH_OK))
        self.assertTrue(v.authenticated)
        self.assertIsNone(v._account_key)
        sign.assert_called_once_with(KEY, "account", DEVICE, NONCE)
        initial, proof, retry = sent
        self.assertEqual(initial["proof_mode"], "account")
        self.assertEqual(initial["public_key"], PUBLIC)
        self.assertFalse({"pin", "token", "password", "nonce", "signature"} & initial.keys())
        self.assertEqual(proof, dict(initial, nonce=NONCE, signature=proof["signature"]))
        self.assertEqual(retry, proof)
        self.assertNotIn(SEED, str(sent))
        self.assertTrue(access_keys.verify_signature(PUBLIC, "account", DEVICE, NONCE, proof["signature"]))
        self.assertFalse(access_keys.verify_signature(PUBLIC, "device", DEVICE, NONCE, proof["signature"]))

    def test_wrong_challenge_unsolicited_success_and_downgrade_are_denied(self):
        early = response(viewer.S_CTRL_JSON, {"type": "clipboard", "text": "early"})
        for reply in (challenge("device"), challenge("password"), challenge("account", nonce="xx"),
                      challenge("account", device="11112222"), response(viewer.S_AUTH_OK),
                      response(viewer.S_AUTH_PENDING), response(viewer.S_AUTH_FAIL)):
            with self.subTest(reply=reply), patch.object(access_keys, "sign_challenge") as sign:
                v, (request,) = self.exchange(early, reply)
                sign.assert_not_called()
                self.assertFalse(v.authenticated)
                self.assertTrue(v.auth_error)
                self.assertIsNone(v._pending_clipboard_text)
                self.assertEqual(request["proof_mode"], "account")
                self.assertNotIn("pin", request)
