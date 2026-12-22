"""Windows file client. One pinned TLS connection per explicit operation."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import re
import socket
import ssl
import threading
import time

from websockets.sync.client import connect

from tls_cert import get_der_spki_pin
from transfer_files import CHUNK, WINDOW, LIMIT, FileIssue, checked_name, checked_size, receive


def _message(ws, expected):
    raw = ws.recv(timeout=25)
    if not isinstance(raw, str):
        raise FileIssue("文件传输响应无效")
    data = json.loads(raw)
    if isinstance(data, dict) and data.get("type") == expected:
        return data
    if isinstance(data, dict) and data.get("type") == "error" and isinstance(data.get("message"), str):
        raise FileIssue(data["message"][:100])
    raise FileIssue("文件传输响应无效")


def _send(ws, data):
    ws.send(json.dumps(data, ensure_ascii=False))


class Operation:
    def __init__(self, options, progress):
        self.options = options
        self.progress = progress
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
        if not re.fullmatch(r"[a-zA-Z0-9._-]{1,253}", cfg["host"]) or not 1 <= cfg["port"] <= 65535:
            raise FileIssue("文件传输地址无效")
        url = f"wss://{cfg['host']}:{cfg['port']}/ws/files"
        # PureView uses self-signed certificates. Check the exact SPKI from
        # the session before sending any credentials, name or user content.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self._check()
        with connect(url, ssl=ctx, compression=None, proxy=None, max_size=131072, max_queue=4,
                     open_timeout=8, close_timeout=1) as ws:
            self.socket = ws.socket
            pin = get_der_spki_pin(ws.socket.getpeercert(binary_form=True))
            if not hmac.compare_digest(pin, cfg["pin"]):
                raise FileIssue("电脑证书不匹配，已停止传输")
            self._check()
            request = dict(op=op, token=cfg["token"], proof=cfg["proof"])
            if op == "list":
                _send(ws, request)
                data = _message(ws, "list")
                rows = data.get("files")
                if not isinstance(rows, list) or len(rows) > LIMIT or not all(isinstance(x, dict) for x in rows):
                    raise FileIssue("文件列表无效")
                return [(checked_name(x.get("name")), checked_size(x.get("size"))) for x in rows], data.get("more") is True
            if op == "put":
                path = Path(item)
                name, size = checked_name(path.name), checked_size(path.stat().st_size)
            else:
                name, size = checked_name(item[0]), checked_size(item[1])
            _send(ws, dict(request, name=name, size=size))
            if _message(ws, "ready").get("size") != size:
                raise FileIssue("文件大小已更改，请刷新")
            if op == "put":
                return self._upload(ws, path, size)
            return self._download(ws, name, size)

    def _upload(self, ws, path, size):
        digest = hashlib.sha256()
        count = 0
        next_send = time.monotonic()
        with path.open("rb") as source:
            while count < size:
                self._check()
                chunk = source.read(min(CHUNK, size - count))
                if len(chunk) != min(CHUNK, size - count):
                    raise FileIssue("源文件已改变，请重新选择")
                digest.update(chunk)
                # Acknowledgments bound the window. Space writes within a
                # window too, so a half-megabyte burst cannot starve input.
                if self.cancelled.wait(max(0, next_send - time.monotonic())):
                    raise FileIssue("已取消传输")
                ws.send(chunk)
                next_send = time.monotonic() + len(chunk) / (1024 * 1024)
                count += len(chunk)
                if count < size and count % (WINDOW * CHUNK) == 0:
                    if _message(ws, "ack").get("bytes") != count:
                        raise FileIssue("对端文件进度不一致")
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

    def _download(self, ws, name, size):
        with receive(name, size) as target:
            while target.count < size:
                self._check()
                target.write(ws.recv(timeout=25))
                self.progress(target.count, size)
            end = _message(ws, "done")
            self._check()
            return target.commit(end.get("sha256"))
