"""Session-bound, paced file operations on the host's existing TLS port."""
from __future__ import annotations

import asyncio
from contextlib import closing, suppress
import hashlib
import hmac
import json
import re
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from websockets.exceptions import ConnectionClosed

from file_rate import Rate, health
from transfer_files import CHUNK, WINDOW, FileIssue, Incoming, available, open_outgoing, hash_prefix, valid_offset

RATE = 1024 * 1024
_DENIED = "文件收发不可用，请重新连接并确认电脑已开启文件收发"


def proof_bytes(nonce, pin):
    # Separate scope from remote-login signatures. A UDP observer sees the
    # challenge but never this proof, which is sent only over pinned TLS.
    if not (isinstance(nonce, str) and re.fullmatch("[a-f0-9]{64}", nonce)
            and isinstance(pin, str) and re.fullmatch("[a-zA-Z0-9+/]{43}=", pin)):
        raise ValueError("Invalid file session")
    return f"PureViewRemote/files/v1|{nonce}|{pin}".encode("ascii")


def _session(host, request):
    token = request.get("token")
    if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{64}", token):
        return None
    if "proof" not in request:
        # Only authenticated mobile and dedicated TLS sessions receive a bearer token.
        return next((s for sessions in (host.clients, host._file_sessions) for s in sessions.values()
                     if hmac.compare_digest(s.files_token, token)), None)
    proof = request["proof"]
    if not isinstance(proof, str) or not re.fullmatch("[a-f0-9]{128}", proof):
        return None
    for s in host.udp.clients.values():
        if not s.grant or not hmac.compare_digest(s.files_nonce, token):
            continue
        try:
            key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(s.grant.public_key))
            key.verify(bytes.fromhex(proof), proof_bytes(token, host.config.cert_spki_pin))
            return s
        except (ValueError, InvalidSignature):
            return None
    return None


def _active(host, session):
    cfg, grant = host.config, session.grant
    if (host._stopping or not cfg.use_tls or not cfg.file_transfer_enabled or not grant
            or grant.device_id != cfg.device_id or host._account_revoked(grant)):
        return False
    if grant.policy == "password" and (not cfg.password_active or cfg.password_public_key != grant.public_key):
        return False
    if grant.policy == "trusted" and not cfg.is_trusted(grant.public_key):
        return False
    if grant.policy == "unattended" and (not cfg.unattended_active or cfg.password_active):
        return False
    if hasattr(session, "addr"):
        return host.udp.clients.get(session.addr) is session
    return host.clients.get(session.ws) is session or host._file_sessions.get(session.ws) is session


async def _read(ws, timeout=15):
    raw = await asyncio.wait_for(ws.recv(), timeout)
    if not isinstance(raw, str) or len(raw) > 2048:
        raise FileIssue("无效的传输请求")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise FileIssue("无效的传输请求")
    return data


async def _send(ws, **message):
    await asyncio.wait_for(ws.send(json.dumps(message, ensure_ascii=False)), 15)


def _media_health(host):
    now = time.monotonic()
    if any(c.last_nack_time and now - c.last_nack_time < 0.8 for c in host.udp.clients.values()):
        return "bad"
    if any(c.rtt_ms > 180 or now - c.last_media_drop < 0.8 for c in host.clients.values()):
        return "bad"
    return "good"


async def _prepare(ws, request, target, check):
    size = request["size"]
    if request["op"] == "put":
        count = target.count
        await _send(ws, type="ready", size=size, offset=count, prefix=target.digest.hexdigest() if count else "")
        start = await _read(ws, 180)
        check()
        if start.get("type") != "start":
            raise FileIssue("未确认续传位置")
        await asyncio.to_thread(target.start, start.get("offset"))
        return target.count, target.digest

    count, prefix = request.get("offset"), request.get("prefix")
    if (not valid_offset(count, size) or not isinstance(prefix, str)
            or (not re.fullmatch("[a-f0-9]{64}", prefix) if count else prefix != "")):
        raise FileIssue("续传信息无效")
    digest = await asyncio.to_thread(hash_prefix, target, count)
    if count and not hmac.compare_digest(prefix, digest.hexdigest()):
        count = 0
        digest = await asyncio.to_thread(hash_prefix, target, 0)
    check()
    await _send(ws, type="ready", size=size, offset=count)
    return count, digest


async def _transfer(ws, request, check, host):
    op = request.get("op")
    if op == "list":
        listing = await asyncio.to_thread(available)
        check()
        await _send(ws, **listing)
        return
    version = request.get("v", 1)
    if op not in ("get", "put") or type(version) is not int or version not in (1, 2):
        raise FileIssue("不支持的文件操作")
    modern = version == 2
    name, size = request.get("name"), request.get("size")
    options = {}
    if modern and op == "put":
        sender = request.get("sender")
        if not isinstance(sender, str) or not re.fullmatch("[a-f0-9]{32}(?:[a-f0-9]{32})?", sender):
            raise FileIssue("无效的文件来源标识")
        options = dict(scope="put|" + sender, restart=request.get("restart") is True)
    target = await asyncio.to_thread(Incoming if op == "put" else open_outgoing, name, size, **options)
    with closing(target):
        check()
        if modern:
            offset, digest = await _prepare(ws, request, target, check)
        else:
            offset, digest = 0, hashlib.sha256()
            await _send(ws, type="ready", size=size)
        count = offset
        deadline = time.monotonic()
        initial = health(_media_health(host), request.get("health", "good"))
        rate = Rate(media=host._has_media_client(), initial=initial)
        while count < size:
            check()
            if op == "put":
                chunk = await asyncio.wait_for(ws.recv(), 20)
                check()
                await asyncio.to_thread(target.write, chunk)
            else:
                chunk = await asyncio.to_thread(target.read, min(CHUNK, size - count))
                if len(chunk) != min(CHUNK, size - count):
                    raise FileIssue("源文件已改变，请重新选择")
                if modern:
                    delay = rate.wait(time.monotonic(), len(chunk))
                    if delay:
                        await asyncio.sleep(delay)
                check()
                digest.update(chunk)
                await asyncio.wait_for(ws.send(chunk), 15)
            count += len(chunk)
            if not modern:
                now = time.monotonic()
                deadline = max(deadline, now - 0.05) + len(chunk) / RATE
                await asyncio.sleep(max(0, deadline - now))
            if count < size and (count - offset) % (WINDOW * CHUNK) == 0:
                if op == "put":
                    await _send(ws, type="ack", bytes=count, health=_media_health(host))
                elif modern:
                    sent = time.monotonic()
                    reply = await _read(ws)
                    if reply.get("type") != "ack" or reply.get("bytes") != count:
                        raise FileIssue("对端文件进度不一致")
                    now = time.monotonic()
                    rate.media = host._has_media_client()
                    rate.ack(now, now - sent, health(_media_health(host), reply.get("health")))
        check()
        if op == "put":
            end = await _read(ws)
            if end.get("type") != "finish":
                raise FileIssue("传输未完成")
            check()
            saved = await asyncio.to_thread(target.commit, end.get("sha256"))
            await _send(ws, type="done", name=saved, sha256=target.digest.hexdigest())
        else:
            await _send(ws, type="done", sha256=digest.hexdigest())


async def serve_files(host, ws):
    if (not host.config.use_tls or ws.transport is None
            or ws.transport.get_extra_info("ssl_object") is None):
        await ws.close(4003, "TLS required")
        return
    try:
        request = await _read(ws)
        session = _session(host, request)
        if session is None:
            raise FileIssue(_DENIED)

        def check():
            if not _active(host, session):
                raise FileIssue(_DENIED)

        check()
        if session.files_ws is not None:
            raise FileIssue("正在传输，请稍后重试")
        session.files_ws = ws
        try:
            await _transfer(ws, request, check, host)
            if host.on_event and request["op"] in ("put", "get"):
                direction = "收到" if request["op"] == "put" else "发出"
                host.on_event(f"文件收发 · 已{direction} 1 个文件（{request['size']:,} 字节）")
        finally:
            session.files_ws = None
        return
    except ConnectionClosed:
        return
    except FileIssue as exc:
        message = str(exc)
    except (ValueError, OSError, EOFError, RecursionError):
        message = "传输中断，请检查文件、网络和磁盘空间"
    with suppress(ConnectionClosed, OSError):
        await _send(ws, type="error", message=message)


def disconnect_files(session):
    if session.files_ws is not None:
        asyncio.create_task(session.files_ws.close(4003, "Session ended"))
