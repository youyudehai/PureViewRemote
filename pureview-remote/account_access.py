"""One-time controller credentials exchanged through Microsoft Graph.

The mailbox authenticates membership. X25519 and authenticated encryption keep
the credential out of file history. Only a short-lived public key reaches the
host's grant registry. Both endpoints discard the exchange keys after use.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import re
import secrets
from threading import Event
import time
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from access_keys import public_key_hex
from cloud_errors import UserSyncError
from mobile_pairing import MobileRecord
from pairing import derive_easytier_credentials


_INVALID = "无法验证同账号连接信息，请核对设备并刷新列表。"
_CHANGED = "本次同账号连接请求已失效或被替换，请重新连接。"
_TIMEOUT = "电脑未及时响应。请确认两端已登录同一微软个人账号，且被控服务正在运行。"
# Only during an outstanding request. Check often through the first few
# host polling cycles, then resume the two-second interval for offline hosts.
_REPLY_DELAYS = (0.4, 0.6, 0.8, 1, 1, 1, 1, 1.5)
_KEY = re.compile("[0-9a-f]{64}")
_MARKER = re.compile(r"(?:open\|[0-9a-f]{32}|ask\|[0-9a-f]{32}\|[0-9a-f]{64}"
                     r"|ok\|[0-9a-f]{32}\|[0-9a-f]{64}\|[0-9a-f]{64}\|[0-9a-f]{24}\|[A-Za-z0-9_-]{22,768})")


@dataclass(frozen=True, repr=False)
class Connection:
    did: str
    port: int
    seed: str
    mesh: str


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise UserSyncError(_INVALID) from None


def parse(text: str) -> list[str]:
    """Do not overwrite unknown, malformed, or future-format records."""
    if not isinstance(text, str) or len(text) > 1024 or not _MARKER.fullmatch(text):
        raise UserSyncError(_INVALID)
    fields = text.split("|")
    if fields[0] == "ok" and _encode(_decode(fields[-1])) != fields[-1]:
        raise UserSyncError(_INVALID)
    return fields


def _cipher(private: X25519PrivateKey, peer: str, epoch: str, client: str, host: str):
    info = f"PureViewRemote/account/v1|{epoch}|{client}|{host}".encode()
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(peer)))
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=bytes.fromhex(epoch), info=info).derive(shared)
        return AESGCM(key), info
    except ValueError:
        raise UserSyncError(_INVALID) from None


def _open(text, epoch, client, private, did):
    parts = parse(text)
    if parts[:3] != ["ok", epoch, client]:
        raise UserSyncError(_CHANGED)
    host, nonce, data = parts[3:]
    cipher, info = _cipher(private, host, epoch, client, host)
    try:
        plain = cipher.decrypt(bytes.fromhex(nonce), _decode(data), info)
        seed, mesh, url = plain.decode("utf-8").split("|")
        if not _KEY.fullmatch(seed) or not re.fullmatch("[0-9a-f]{24}", mesh):
            raise ValueError
        MobileRecord(did, url.encode("utf-8"))
        port = urlsplit(url).port
        if port is None or not 1 <= port <= 65534:
            raise ValueError
        return Connection(did, port, seed, mesh)
    except (InvalidTag, ValueError, UserSyncError):
        raise UserSyncError(_INVALID) from None


def request(box, did: str, cancel: Event, progress=None, *, root=None) -> Connection | None:
    """Only a missing marker permits the caller's ordinary manual login flow."""
    deadline = time.monotonic() + 45

    def remaining():
        if cancel.is_set():
            raise UserSyncError("已取消同账号连接。")
        left = deadline - time.monotonic()
        if left <= 0:
            raise UserSyncError(_TIMEOUT)
        return left

    def stage(name):
        remaining()
        if progress is not None:
            progress(name)
            remaining()

    if not isinstance(did, str) or not re.fullmatch("(?!PV)[A-Z0-9]{4,32}", did):
        raise UserSyncError(_INVALID)
    stage("verify")
    if root is None:
        box.verify_root()
    else:
        box.verify_root(root)
    remaining()
    item = box.read()
    remaining()
    if item == ("", ""):
        return None
    if not item or not item[1]:
        raise UserSyncError(_INVALID)
    text, etag = item
    epoch = parse(text)[1]
    private = X25519PrivateKey.generate()
    client = private.public_key().public_bytes_raw().hex()
    ask = f"ask|{epoch}|{client}"
    stage("send")
    submitted = box.write(ask, etag)
    if not submitted or submitted == etag:
        raise UserSyncError(_CHANGED)
    stage("wait")
    # A sparse PUT receipt may have already delivered the host's verified
    # reply. Otherwise use short initial checks, backing off to the old rate.
    delays = iter(_REPLY_DELAYS)
    delay = 0 if getattr(box, "reply_ready", False) is True else next(delays)
    while True:
        if delay:
            cancel.wait(min(delay, remaining()))
        remaining()
        reply = box.read(submitted)
        remaining()
        if reply is None or reply[0] == ask:
            delay = next(delays, 2)
            continue
        if not reply[1] or reply[1] == submitted:
            raise UserSyncError(_CHANGED)
        stage("confirm")
        result = _open(reply[0], epoch, client, private, did)
        remaining()
        return result


def respond(box, item, epoch, config, grants, check, *, directory=None):
    """Handle a newly observed request only while this enrollment remains active."""
    text, etag = item
    parts = parse(text)
    if parts[1] != epoch or not etag:
        raise UserSyncError(_CHANGED)
    if parts[0] != "ask":
        return etag
    root = directory() if directory is not None else None
    if root is None:
        box.verify_root()
    else:
        box.verify_root(root)
    if check() is False:
        raise UserSyncError(_CHANGED)
    pairing = MobileRecord.from_host(config, running=True)
    if not config.easytier.no_tun or config.port > 65534 or not config.pin:
        raise UserSyncError(_INVALID)
    client = parts[2]
    private = X25519PrivateKey.generate()
    host = private.public_key().public_bytes_raw().hex()
    cipher, info = _cipher(private, client, epoch, client, host)
    signing_key = Ed25519PrivateKey.generate()
    seed = signing_key.private_bytes_raw().hex()
    _, mesh = derive_easytier_credentials(config.device_id, config.pin)
    nonce = secrets.token_bytes(12)
    data = cipher.encrypt(nonce, f"{seed}|{mesh}|".encode() + pairing.payload, info)
    reply = f"ok|{epoch}|{client}|{host}|{nonce.hex()}|{_encode(data)}"

    # The client can receive the reply before Graph returns the PUT response.
    public = public_key_hex(signing_key)
    if grants.issue(epoch, public) is False:
        raise UserSyncError(_CHANGED)
    try:
        saved = box.write(reply, etag)
        if not saved or saved == etag:
            raise UserSyncError(_CHANGED)
        return saved
    except Exception:
        grants.release(public)
        raise
