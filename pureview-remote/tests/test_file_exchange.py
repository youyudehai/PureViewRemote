"""Loopback TLS and isolated inbox tests. No real accounts, desktop or files."""
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

import file_channel
from file_client import Operation
import transfer_files as disk
from tls_cert import ensure_tls_cert, get_cert_spki_pin
from tests import test_signed_access as access
from udp_proto import S_AUTH_OK


class Folders(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(disk, "_ROOT", self.base / "root"))

    def test_reject_paths_reserved_names_and_invalid_sizes(self):
        for name in ("", "../escape", "/x", r"a\b", "c:ads", ".temp", "foo.", "nul.doc", "com1",
                     "a.lnk", "foo.PART", "con .txt", "a\x00c", "a\u202ebc", "图" * 74, [], None):
            with self.subTest(name=name), self.assertRaises(disk.FileIssue):
                disk.checked_name(name)
        for size in (-1, True, "12", 4.5, disk.MAX_BYTES + 1):
            with self.assertRaises(disk.FileIssue):
                disk.checked_size(size)
        self.assertEqual(disk.checked_name("报告 2026.pdf"), "报告 2026.pdf")

    def test_status_files_overwrite_and_bad_hash(self):
        inbox = disk.folder(disk.INBOX)
        (inbox / "报告.txt").write_bytes(b"original")
        for _ in range(2):
            with disk.receive("报告.txt", 0) as f:
                f.commit(hashlib.sha256().hexdigest())
        self.assertEqual((inbox / "报告.txt").read_bytes(), b"original")
        self.assertEqual((inbox / "报告 (2).txt").read_bytes(), b"")
        with self.assertRaises(disk.FileIssue), disk.receive("bad", 3) as f:
            f.write(b"yes")
            f.commit("0" * 64)
        with self.assertRaises(disk.FileIssue), disk.receive("too-big", 3) as f:
            f.write(b"more")
        self.assertEqual(len(list(inbox.iterdir())), 3)
        self.assertEqual(disk.available()["files"], [])

    def test_list_only_regular_files_no_links_no_subdirs(self):
        root = disk.folder(disk.OUTBOX)
        (root / "dir").mkdir()
        (root / "dir" / "private").write_text("private")
        (root / "safe").write_bytes(b"x")
        (root / "file.part").touch()
        outside = self.base / "private"
        outside.write_bytes(b"secret")
        os.link(outside, root / "link")
        with suppress(OSError):
            (root / "symlink").symlink_to(outside)
        self.assertEqual(disk.available()["files"], [dict(name="safe", size=1)])
        with self.assertRaises(disk.FileIssue):
            disk.open_outgoing("link", 6)
        with self.assertRaises(disk.FileIssue):
            disk.open_outgoing("safe", 3)
        with self.assertRaises(disk.FileIssue):
            disk.open_outgoing("../private", 6)

    def test_redirected_root_and_bounds(self):
        try:
            disk._ROOT.symlink_to(self.base, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(disk.FileIssue):
            disk.available()
        self.assertFalse((self.base / disk.OUTBOX).exists())

    def test_outbox_limit(self):
        box = disk.folder(disk.OUTBOX)
        with patch.object(disk, "LIMIT", 2):
            for i in range(3):
                (box / str(i)).touch()
            self.assertTrue(disk.available()["more"])
            self.assertEqual(len(disk.available()["files"]), 2)


class Transfers(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cert, key = ensure_tls_cert(certs_dir=Path(cls.temp.name))
        cls.pin = get_cert_spki_pin(cert)
        cls.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.tls.load_cert_chain(cert, key)
        cls.client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        cls.client_tls.check_hostname = False
        cls.client_tls.verify_mode = ssl.CERT_NONE
        access.SignedAccessTests.setUpClass()

    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(disk, "_ROOT", self.base / "sandbox"))
        self.enterContext(patch.object(file_channel, "RATE", 128 * 1024**2))
        self.fx = fx = access.SignedAccessTests()
        fx.setUp()
        fx.cfg.cert_spki_pin = self.pin
        self.host = h = fx.host
        self.net = await self.enterAsyncContext(serve(
            h._handle_ws, "127.0.0.1", 0, process_request=h._process_request, ssl=self.tls, compression=None))
        self.port = self.net.sockets[0].getsockname()[1]
        self.url = f"wss://127.0.0.1:{self.port}/ws"

    async def desktop(self):
        req = dict(self.fx.password_request, files_v=1)
        challenge = await self.fx.challenge(req)
        self.assertEqual(challenge["files_pin"], self.pin)
        answer = access.signed(req, challenge, self.fx.password)
        self.assertEqual(await self.fx.udp_auth(answer), S_AUTH_OK)
        self.assertNotIn("files_token", self.fx.last_payload)
        self.assertEqual(self.fx.last_payload["files_v"], 1)
        nonce = challenge["nonce"]
        proof = self.fx.password.sign(file_channel.proof_bytes(nonce, self.pin)).hex()
        self.assertNotEqual(answer["signature"], proof)
        return dict(host="127.0.0.1", port=self.port, token=nonce, proof=proof, pin=self.pin)

    async def run_job(self, cfg, op="list", item=None):
        return await asyncio.to_thread(Operation(cfg, Mock()).run, op, item)

    async def mobile(self):
        ws = await self.enterAsyncContext(connect(self.url, ssl=self.client_tls, proxy=None))
        req = dict(self.fx.password_request, type="auth", files_v=1, mobile_video=1, audio=False)
        await ws.send(json.dumps(req))
        challenge = json.loads(await ws.recv())
        await ws.send(json.dumps(access.signed(req, challenge, self.fx.password)))
        msg = json.loads(await ws.recv())
        self.assertEqual(msg["type"], "auth_ok")
        self.assertNotEqual(msg["files_token"], msg["session_id"])
        return ws, msg["files_token"]

    async def wire(self, **request):
        ws = await self.enterAsyncContext(connect(self.url + "/files", ssl=self.client_tls, proxy=None))
        await ws.send(json.dumps(request))
        return ws

    async def test_windows_pinned_tls_round_trip_including_window_ack_and_empty(self):
        cfg = await self.desktop()
        for size in (disk.WINDOW * disk.CHUNK + 77, 0):
            content = os.urandom(size)
            path = self.base / f"报告{size}.bin"
            path.write_bytes(content)
            self.assertEqual(await self.run_job(cfg, "put", path), path.name)
            inbox, outbox = disk.folder(disk.INBOX), disk.folder(disk.OUTBOX)
            sent = inbox / path.name
            self.assertEqual(sent.read_bytes(), content)
            sent.replace(outbox / path.name)
            files, more = await self.run_job(cfg)
            self.assertFalse(more)
            self.assertIn((path.name, size), files)
            self.assertEqual(await self.run_job(cfg, "get", (path.name, size)), path.name)
            self.assertEqual(sent.read_bytes(), content)

    async def test_bad_pin_proof_nonce_disabled_and_disconnect(self):
        cfg = await self.desktop()
        for changed in (dict(pin="b" * 43 + "="), dict(proof="b" * 128), dict(token="b" * 64)):
            with self.assertRaises(disk.FileIssue):
                await self.run_job({**cfg, **changed})
        self.fx.cfg.file_transfer_enabled = False
        with self.assertRaises(disk.FileIssue):
            await self.run_job(cfg)
        self.fx.cfg.file_transfer_enabled = True
        self.fx.udp._drop_client(self.fx.addr)
        with self.assertRaises(disk.FileIssue):
            await self.run_job(cfg)
        self.assertFalse(disk._ROOT.exists())

    async def test_android_bound_to_active_mobile_session(self):
        control, token = await self.mobile()
        content = b"from Android"
        ws = await self.wire(op="put", token=token, name="mobile.txt", size=len(content))
        self.assertEqual(json.loads(await ws.recv())["type"], "ready")
        await ws.send(content)
        await ws.send(json.dumps(dict(type="finish", sha256=hashlib.sha256(content).hexdigest())))
        self.assertEqual(json.loads(await ws.recv())["type"], "done")
        self.assertEqual((disk.folder(disk.INBOX) / "mobile.txt").read_bytes(), content)
        (disk.folder(disk.OUTBOX) / "a.txt").write_bytes(content)
        ws = await self.wire(op="get", token=token, name="a.txt", size=len(content))
        self.assertEqual(json.loads(await ws.recv())["type"], "ready")
        self.assertEqual(await ws.recv(), content)
        self.assertEqual(json.loads(await ws.recv())["sha256"], hashlib.sha256(content).hexdigest())
        await control.close()
        ws = await self.wire(op="list", token=token)
        self.assertEqual(json.loads(await ws.recv())["type"], "error")

    async def test_mid_upload_cancel_hash_mismatch_and_retry(self):
        _, token = await self.mobile()
        folder = disk.folder(disk.INBOX)
        for abort in (True, False):
            ws = await self.wire(token=token, op="put", name="empty.bin", size=0)
            self.assertEqual(json.loads(await ws.recv())["type"], "ready")
            if abort:
                await ws.close()
            else:
                await ws.send(json.dumps(dict(type="finish", sha256="0" * 64)))
                self.assertEqual(json.loads(await ws.recv())["type"], "error")
            for _ in range(50):
                if not list(folder.iterdir()) and not next(iter(self.host.clients.values())).files_ws:
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(list(folder.iterdir()))

    async def test_one_operation_disconnect_cleans_incomplete_and_denies_traversal(self):
        main, token = await self.mobile()
        bad = await self.wire(token=token, op="put", name="../a", size=1)
        self.assertEqual(json.loads(await bad.recv())["type"], "error")
        ws = await self.wire(token=token, op="put", name="incomplete", size=2 * disk.CHUNK)
        self.assertEqual(json.loads(await ws.recv())["type"], "ready")
        await ws.send(b"b" * disk.CHUNK)
        second = await self.wire(token=token, op="list")
        self.assertEqual(json.loads(await second.recv())["type"], "error")
        await main.close()
        with self.assertRaises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 3)
        self.net.close()
        await self.net.wait_closed()
        self.assertEqual(list(disk.folder(disk.INBOX).iterdir()), [])
