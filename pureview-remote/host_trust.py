"""Per-Windows-user host trust. Only distinct controller public keys are persisted."""

import hashlib
import json
import re
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from access_keys import valid_public_key
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile


def enrollment_key(did, one_use, request):
    """The cloud proof holder must explicitly authorize this key for this host."""
    public = request.get("trust_key")
    signature = request.get("trust_sig")
    if (not valid_public_key(public) or public == one_use or not isinstance(signature, str)
            or not re.fullmatch("[0-9a-f]{128}", signature)):
        return None
    try:
        issuer = Ed25519PublicKey.from_public_bytes(bytes.fromhex(one_use))
        issuer.verify(bytes.fromhex(signature), f"PureViewRemote/trust/v1|{did}|{public}".encode("ascii"))
        return public
    except (InvalidSignature, ValueError, TypeError):
        return None


def _digest(values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


class _TrustProfile(LocalProfile):
    namespace = b"PureViewRemote/host-trust/v1\0"


class Registry:
    """Use the local profile's DPAPI, atomic replace and cross-process lock.

    The login includes this installation's random writer, rotated on every
    sign-in. A record copied from another login or app folder cannot be used.
    """

    def __init__(self, path, login):
        self.file = _TrustProfile(path.with_suffix(".host-trust.bin"))
        self.owner = _digest(("PureViewRemote/host-trust/v1", login))

    def scope(self, folder, marker, mesh):
        return _digest((self.owner, folder, marker, mesh))

    def read(self, scope=None):
        data = self.file.read()
        if not data or data.get("owner") != self.owner or scope and data.get("scope") != scope:
            return {}
        rows = data.get("devices")
        if (not isinstance(rows, dict) or len(rows) > 32 or not isinstance(data.get("scope"), str)
                or any(not valid_public_key(key) or not isinstance(entry, dict)
                       or entry.get("key") != key or not isinstance(entry.get("name"), str)
                       or not 1 <= len(entry["name"]) <= 48 or not entry["name"].isprintable()
                       or type(entry.get("created")) is not int or not 0 < entry["created"] < 2**36
                       for key, entry in rows.items())):
            raise UserSyncError("无法读取本机的同账号信任记录，请退出账号后重新登录。")
        return rows

    def enroll(self, scope, key, name):
        with self.file.lock():
            rows = self.read(scope)
            if key in rows or len(rows) >= 32:
                return False
            rows[key] = dict(name=name, key=key, created=int(time.time()))
            self.file.write(dict(owner=self.owner, scope=scope, devices=rows))
            return True

    def remove(self, key=None):
        with self.file.lock():
            try:
                data = self.file.read()
            except UserSyncError:
                if key is not None:
                    raise
                # A damaged trust file must not trap a user in a login.
                self.file.clear()
                return True
            if not data or data.get("owner") != self.owner:
                return False
            if key is None:
                self.file.clear()
                return True
            if not isinstance(data.get("devices"), dict) or not data["devices"].pop(key, None):
                return False
            self.file.write(data)
            return True
