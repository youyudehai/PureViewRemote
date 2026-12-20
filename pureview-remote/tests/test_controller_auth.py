"""Exercise native viewer authentication without real hosts, desktop windows or DPAPI writes."""

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import access_keys
import client_tunnel as tunnel
import native_viewer as viewer


DEVICE = "12345678"
PASSWORD = "  测试Password_2026!  "
PIN = "718654"
NONCE = "a0" * 32
TARGET = ("127.0.0.1", 18444)


def response(kind, body=None, addr=TARGET):
    return viewer.MAGIC + bytes([kind]) + json.dumps(body or {}).encode(), addr


def challenge(mode="password", nonce=NONCE, device=DEVICE, addr=TARGET):
    return response(viewer.S_AUTH_PENDING, {
        "type": "auth_challenge", "proof_mode": mode, "nonce": nonce, "device_id": device,
    }, addr)


class ControllerAuthTests(unittest.TestCase):
    def exchange(self, *replies, device=DEVICE, password=None, key=None, first_delay=0.1):
        with (
            patch.object(viewer.socket, "socket"),
            patch.object(viewer, "disable_udp_connreset"),
            patch.object(viewer, "_detect_preferred_hwaccel", return_value=None),
        ):
            v = viewer.NativeRemoteViewer(*TARGET, PIN, client_name="测试", controller_key=key,
                                          device_id=device, password=password)
        with patch.object(viewer, "time") as clock:
            # Advance with network events, independent of clock read count.
            responses = iter(enumerate([*replies, OSError()]))
            def receive(*_):
                index, reply = next(responses)
                clock.monotonic.return_value = first_delay + index / 10
                if isinstance(reply, BaseException):
                    raise reply
                return reply
            clock.monotonic.return_value = 0.0
            v.sock.recvfrom.side_effect = receive
            clock.perf_counter.return_value = 1.0
            v._rx_loop()
        sent = [call.args[0] for call in v.sock.sendto.call_args_list]
        return v, [json.loads(pkt[3:]) for pkt in sent if pkt[2] == viewer.C_AUTH]

    def test_delayed_challenge_does_not_immediately_duplicate_proof(self):
        v, sent = self.exchange(challenge(), response(viewer.S_AUTH_OK), password=PASSWORD, first_delay=0.8)
        self.assertTrue(v.authenticated)
        self.assertEqual(len(sent), 2)
        self.assertIn("signature", sent[-1])

    def test_normal_pin_offers_device_proof_and_waits_for_approval(self):
        key = access_keys.Ed25519PrivateKey.generate()
        v, sent = self.exchange(challenge("device"), response(viewer.S_AUTH_PENDING),
                                response(viewer.S_AUTH_OK), key=key)
        self.assertTrue(v.authenticated)
        initial, proof = sent
        self.assertEqual((initial["pin"], initial["proof_mode"]), (PIN, "device"))
        self.assertEqual(initial["public_key"], access_keys.public_key_hex(key))
        self.assertEqual(proof, dict(initial, nonce=NONCE, signature=proof["signature"]))
        self.assertTrue(access_keys.verify_signature(initial["public_key"], "device", DEVICE,
                                                     NONCE, proof["signature"]))

    def test_old_hosts_and_missing_dpapi_still_accept_pin(self):
        for key in (None, access_keys.Ed25519PrivateKey.generate()):
            v, (request,) = self.exchange(response(viewer.S_AUTH_OK), key=key)
            self.assertTrue(v.authenticated)
            self.assertEqual(request["pin"], PIN)
            self.assertEqual("proof_mode" in request, key is not None)
            self.assertEqual("public_key" in request, key is not None)

    def test_direct_ip_password_uses_challenged_id_once_and_retries_exact_proof(self):
        with patch.object(access_keys, "sign_challenge", wraps=access_keys.sign_challenge) as sign:
            # Five 100 ms timeouts after the last response exceed the 450 ms retry threshold.
            v, sent = self.exchange(challenge(), challenge(), *[TimeoutError()] * 5,
                                    response(viewer.S_AUTH_OK), password=PASSWORD, device="")
        self.assertTrue(v.authenticated)
        sign.assert_called_once()
        key = access_keys.password_key(PASSWORD, DEVICE)
        initial, proof, duplicate, retry = sent
        self.assertEqual(initial["proof_mode"], "password")
        self.assertFalse({"pin", "token", "public_key", "nonce", "signature"} & initial.keys())
        self.assertNotIn(PASSWORD, str(sent))
        self.assertEqual(proof, dict(initial, nonce=NONCE, signature=proof["signature"]))
        self.assertEqual(duplicate, proof)
        self.assertEqual(retry, proof)
        self.assertTrue(access_keys.verify_signature(access_keys.public_key_hex(key), "password",
                                                     DEVICE, NONCE, proof["signature"]))

    def test_unexpected_or_malformed_challenge_never_signs_or_falls_back(self):
        for reply in (challenge(device="11223344"), challenge(mode="device"),
                      challenge(nonce="bad"), challenge(nonce="AA" * 32),
                      challenge(device=["not a string"]), response(viewer.S_AUTH_OK),
                      response(viewer.S_AUTH_PENDING), response(viewer.S_AUTH_FAIL)):
            with self.subTest(reply=reply), patch.object(access_keys, "password_key") as derive:
                v, (request,) = self.exchange(reply, password=PASSWORD)
                self.assertFalse(v.authenticated)
                self.assertTrue(v.auth_error)
                self.assertNotIn("pin", request)
                derive.assert_not_called()

    def test_spoofed_endpoint_ignored_and_second_nonce_rejected(self):
        key = access_keys.Ed25519PrivateKey.generate()
        with patch.object(access_keys, "sign_challenge", wraps=access_keys.sign_challenge) as sign:
            v, sent = self.exchange(challenge("device", "00" * 32, addr=("127.0.0.1", 5555)),
                                    challenge("device"), challenge("device", "ff" * 32), key=key)
        sign.assert_called_once_with(key, "device", DEVICE, NONCE)
        self.assertTrue(v.auth_error)
        self.assertEqual(len(sent), 2)

    def test_denied_password_never_retries_as_pin(self):
        clipboard = response(viewer.S_CTRL_JSON, {"type": "clipboard", "text": "early"})
        v, sent = self.exchange(challenge(), clipboard, response(viewer.S_AUTH_FAIL), password=PASSWORD)
        self.assertEqual(len(sent), 2)
        self.assertFalse(v.authenticated)
        self.assertTrue(v.auth_error)
        self.assertIsNone(v._pending_clipboard_text)
        self.assertTrue(all(msg["proof_mode"] == "password" and "pin" not in msg for msg in sent))


class LauncherTests(unittest.TestCase):
    def test_private_pipe_works_without_stdin_in_a_real_child(self):
        # Use a child with the same inherited handle, but skip PyAV/SDL initialization and networking.
        check = (
            "import hashlib,sys; import native_viewer as v; sys.stdin=None; "
            "code,mode,did=v._read_viewer_auth(int(sys.argv[-1])); "
            "assert hashlib.sha256(code.encode()).hexdigest()==sys.argv[1]; "
            "assert str(mode)==sys.argv[2] and did==sys.argv[3]"
        )
        popen = subprocess.Popen
        for target, code, mode, expected in (("1234 5678", PASSWORD, True, DEVICE),
                                             ("127.0.0.1", PIN, False, "")):
            client = tunnel.EasyTierClientTunnel(target, code, password_mode=mode)
            client.local_udp_port = TARGET[1]

            def child(cmd, **kwargs):
                self.assertNotIn(code, str(cmd))
                self.assertNotIn("--pin", cmd)
                self.assertEqual(cmd[-2], "--auth-pipe")
                digest = hashlib.sha256(code.encode()).hexdigest()
                return popen([sys.executable, "-B", "-c", check, digest, str(mode), expected, *cmd[-2:]],
                             cwd=Path(viewer.__file__).parent, **kwargs)

            with self.subTest(target=target), patch.object(subprocess, "Popen", side_effect=child):
                self.assertTrue(client.open_window())
                self.assertEqual(client._viewer_proc.wait(timeout=20), 0)

    def test_cli_pin_loads_key_and_password_pipe_does_not(self):
        with (
            patch.object(viewer.logging, "FileHandler"),
            patch.object(viewer.logging, "basicConfig"),
            patch.object(viewer, "NativeRemoteViewer") as create,
            patch.object(access_keys, "load_controller_key") as load,
            patch.object(viewer, "_read_viewer_auth", return_value=(PASSWORD, True, DEVICE)),
        ):
            args = ["--host", TARGET[0], "--port", str(TARGET[1])]
            viewer.main([*args, "--pin", PIN])
            load.assert_called_once()
            self.assertEqual(create.call_args.kwargs["pin"], PIN)
            self.assertIs(create.call_args.kwargs["controller_key"], load.return_value)
            viewer.main([*args, "--auth-pipe", "123"])
            load.assert_called_once()
            self.assertEqual(create.call_args.kwargs["password"], PASSWORD)
            self.assertEqual(create.call_args.kwargs["pin"], "")

    def test_no_browser_password_fallback_or_pin_url(self):
        with patch.object(tunnel.webbrowser, "open") as launch:
            for code, password_mode in ((PASSWORD, True), (PIN, False)):
                client = tunnel.EasyTierClientTunnel(DEVICE, code, password_mode=password_mode)
                client.local_tcp_port = 18443
                self.assertEqual(client.open_browser_window(), not password_mode)
            launch.assert_called_once()
            self.assertNotIn(PIN, str(launch.call_args))

    def test_password_mesh_uses_derived_pin_only(self):
        client = tunnel.EasyTierClientTunnel(DEVICE, PASSWORD, password_mode=True)
        with (
            patch.object(tunnel, "discover_host_on_lan", return_value=None),
            patch.object(tunnel, "find_easytier_binaries", return_value=(Path("fake"), None)),
            patch.object(tunnel, "derive_easytier_credentials", side_effect=InterruptedError) as derive,
            self.assertRaises(InterruptedError),
        ):
            client._run(False)
        derive.assert_called_once_with(DEVICE, access_keys.password_pin(access_keys.password_key(PASSWORD, DEVICE)))

    def test_invalid_password_never_uses_pin_to_join_mesh(self):
        client = tunnel.EasyTierClientTunnel(DEVICE, "", password_mode=True)
        with (
            patch.object(tunnel, "discover_host_on_lan", return_value=None),
            patch.object(tunnel, "find_easytier_binaries", return_value=(Path("fake"), None)),
            patch.object(tunnel, "derive_easytier_credentials") as derive,
        ):
            client._run(False)
        derive.assert_not_called()
