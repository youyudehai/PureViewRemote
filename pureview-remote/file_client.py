"""Windows file client. One pinned TLS connection per explicit operation."""
from __future__ import annotations

from contextlib import contextmanager
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import threading
import time

from websockets.sync.client import connect

from file_rate import Rate, health, MIB
from tls_cert import get_der_spki_pin
from transfer_files import (CHUNK, WINDOW, LIMIT, PARTIAL, FileIssue, checked_name, checked_size,
                            folder, hash_prefix, receive, valid_offset, _outgoing)


def _message(ws, expected, timeout=25):
    raw = ws.recv(timeout=timeout)
    if not isinstance(raw, str):
        raise FileIssue("文件传输响应无效")
    data = json.loads(raw)
    if isinstance(expected, str):
        expected = (expected,)
    if isinstance(data, dict) and data.get("type") in expected:
        return data
    if isinstance(data, dict) and data.get("type") in ("error", "auth_fail"):
        error = data.get("message") or data.get("reason")
        if isinstance(error, str):
            raise FileIssue(error[:100])
    raise FileIssue("文件传输响应无效")


def _send(ws, data):
    ws.send(json.dumps(data, ensure_ascii=False))


def _connect(cfg, path, check=lambda: None):
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,253}", cfg["host"]) or not 1 <= cfg["port"] <= 65535:
        raise FileIssue("文件传输地址无效")
    url = f"wss://{cfg['host']}:{cfg['port']}/ws/{path}"
    # Self-signed certificates. Compare SPKI before sending data.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Only retry opening the socket. Never replay credentials, a body or a commit.
    for timeout in (4, 8):
        check()
        try:
            return connect(url, ssl=ctx, compression=None, proxy=None, max_size=131072, max_queue=4,
                           open_timeout=timeout, close_timeout=1)
        except TimeoutError:
            if timeout == 8:
                raise FileIssue("文件通道连接超时，请检查线路后重试") from None


@contextmanager
def file_session(cfg, login, confirm, pending):
    """No video or control request. The caller holds this socket for the panel lifetime."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import access_keys

    password = login["password"]
    mode = "password" if password else "device"
    auth = dict(type="auth", client_name=socket.gethostname(), proof_mode=mode)
    if not password:
        key = access_keys.load_controller_key() or Ed25519PrivateKey.generate()
        auth.update(public_key=access_keys.public_key_hex(key), pin=login["secret"])
    with _connect(cfg, "file-session") as ws:
        pin = get_der_spki_pin(ws.socket.getpeercert(binary_form=True))
        if cfg["lan"] and not confirm(pin):
            raise FileIssue("未确认电脑证书，已停止连接")
        _send(ws, auth)
        challenge = _message(ws, "auth_challenge")
        device = challenge.get("device_id")
        if (challenge.get("proof_mode") != mode or not isinstance(device, str)
                or not re.fullmatch("[A-Z0-9]{4,32}", device) or cfg["device"] and device != cfg["device"]):
            raise FileIssue("设备验证失败，请核对设备码")
        if password:
            key = access_keys.password_key(login["secret"], device)
        login.clear()
        nonce = challenge["nonce"]
        signature = access_keys.sign_challenge(key, "files-" + mode, device, nonce)
        _send(ws, dict(auth, nonce=nonce, signature=signature))
        del key, auth
        result = _message(ws, ("auth_ok", "auth_pending"))
        if result["type"] == "auth_pending":
            pending()
            result = _message(ws, "auth_ok", 40)
        token = result.get("files_token")
        if result.get("files_v") != 2 or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
            raise FileIssue("请升级被控端后再使用独立文件传输")
        yield ws, dict(cfg, pin=pin, device=device, token=token, v=2)


def _sender():
    # Random cache partition, never a credential or a device identifier.
    path = folder(PARTIAL) / ".sender"
    try:
        with path.open("x", encoding="ascii") as out:
            value = secrets.token_hex(16)
            out.write(value)
            return value
    except FileExistsError:
        info = path.lstat()
        if _outgoing(info) and info.st_size == 32:
            value = path.read_text(encoding="ascii")
            if re.fullmatch("[0-9a-f]{32}", value):
                return value
    raise FileIssue("无法读取本机续传标识，请检查未完成文件夹")


def local_path(item):
    path = Path(item)
    if (not path.is_absolute() or ".." in path.parts or
            (os.name == "nt" and (not re.fullmatch("[A-Za-z]:", path.drive) or ":" in str(path)[2:]))):
        raise FileIssue("请拖入本机普通文件")
    checked_name(path.name)
    return path


class Operation:
    def __init__(self, options, progress, feedback=lambda: "good"):
        self.options = options
        self.progress = progress
        self.feedback = feedback
        self.modern = options.get("v") == 2
        self.cancelled = threading.Event()
        self.socket = None

    def cancel(self):
        self.cancelled.set()
        sock = self.socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _check(self):
        if self.cancelled.is_set():
            raise FileIssue("已取消传输")

    def run(self, op, item=None):
        cfg = self.options
        request = dict(op=op, token=cfg["token"])
        if "proof" in cfg:
            request["proof"] = cfg["proof"]
        if self.modern:
            request.update(v=2)
        self._check()
        if op == "get":
            name, size = checked_name(item[0]), checked_size(item[1])
            scope = f"get|{cfg['pin']}|{cfg.get('device', '')}" if self.modern else None
            with receive(name, size, scope=scope, check=self._check) as target:
                request.update(name=name, size=size)
                if self.modern:
                    request.update(offset=target.count, health=self.feedback(),
                                   prefix=target.digest.hexdigest() if target.count else "")
                return self._run(request, target)
        if op == "put":
            path = local_path(item)
            info = path.lstat()
            if not _outgoing(info):
                raise FileIssue("请选择普通文件，不支持目录或链接")
            request.update(name=path.name, size=checked_size(info.st_size))
            if self.modern:
                request.update(sender=_sender())
            with path.open("rb") as source:
                current = os.fstat(source.fileno())
                if not _outgoing(current) or not os.path.samestat(info, current):
                    raise FileIssue("文件已更改，请重新选择")
                return self._run(request, source)
        if op == "list":
            return self._run(request)
        raise FileIssue("不支持的文件操作")

    def _run(self, request, stream=None):
        self._check()
        with _connect(self.options, "files", self._check) as ws:
            self.socket = ws.socket
            pin = get_der_spki_pin(ws.socket.getpeercert(binary_form=True))
            if not hmac.compare_digest(pin, self.options["pin"]):
                raise FileIssue("电脑证书不匹配，已停止传输")
            self._check()
            _send(ws, request)
            if request["op"] == "list":
                data = _message(ws, "list")
                rows = data.get("files")
                if not isinstance(rows, list) or len(rows) > LIMIT or not all(isinstance(x, dict) for x in rows):
                    raise FileIssue("文件列表无效")
                return [(checked_name(x.get("name")), checked_size(x.get("size"))) for x in rows], data.get("more") is True
            ready = _message(ws, "ready", 180 if self.modern else 25)
            size = request["size"]
            if ready.get("size") != size:
                raise FileIssue("文件大小已更改，请刷新")
            if request["op"] == "put":
                return self._upload(ws, stream, size, ready)
            return self._download(ws, stream, size, ready)

    def _upload(self, ws, source, size, ready):
        offset = ready.get("offset") if self.modern else 0
        if not valid_offset(offset, size):
            raise FileIssue("对端续传位置无效")
        digest = hash_prefix(source, offset, self._check)
        if self.modern:
            if offset and ready.get("prefix") != digest.hexdigest():
                offset = 0
                digest = hash_prefix(source, 0)
            _send(ws, dict(type="start", offset=offset))
        count = offset
        self.progress(count, size)
        rate = Rate(media=not self.options.get("files_only"), initial=self.feedback())
        if not self.modern:
            rate.rate = MIB
        while count < size:
            self._check()
            chunk = source.read(min(CHUNK, size - count))
            if len(chunk) != min(CHUNK, size - count):
                raise FileIssue("源文件已改变，请重新选择")
            digest.update(chunk)
            if self.cancelled.wait(rate.wait(time.monotonic(), len(chunk))):
                self._check()
            ws.send(chunk)
            count += len(chunk)
            if count < size and (count - offset) % (WINDOW * CHUNK) == 0:
                sent = time.monotonic()
                ack = _message(ws, "ack")
                if ack.get("bytes") != count:
                    raise FileIssue("对端文件进度不一致")
                if self.modern:
                    now = time.monotonic()
                    rate.ack(now, now - sent, health(self.feedback(), ack.get("health")))
            self.progress(count, size)
        if source.read(1):
            raise FileIssue("源文件已改变，请重新选择")
        self._check()
        _send(ws, dict(type="finish", sha256=digest.hexdigest()))
        result = _message(ws, "done")
        if result.get("sha256") != digest.hexdigest():
            raise FileIssue("对端校验失败")
        saved = result.get("name")
        if not isinstance(saved, str) or len(saved) > 255 or not saved.isprintable():
            raise FileIssue("文件名响应无效")
        return saved

    def _download(self, ws, target, size, ready):
        offset = ready.get("offset") if self.modern else 0
        target.start(offset)
        self.progress(offset, size)
        while target.count < size:
            self._check()
            target.write(ws.recv(timeout=25))
            if self.modern and target.count < size and (target.count - offset) % (WINDOW * CHUNK) == 0:
                _send(ws, dict(type="ack", bytes=target.count, health=self.feedback()))
            self.progress(target.count, size)
        end = _message(ws, "done")
        self._check()
        return target.commit(end.get("sha256"))
