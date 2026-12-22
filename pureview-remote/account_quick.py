"""Local Windows credentials for an already verified Microsoft account pair."""

from dataclasses import dataclass
import re

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from access_keys import public_key_hex
from account_access import Connection
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, SyncService


class _Vault(LocalProfile):
    # Separate DPAPI domain and file. The sync profile, directory, history
    # and cloud requests never receive the per-target signing seed.
    namespace = b"PureViewRemote/ControllerTrust/v1\0"

    def __init__(self, profile):
        super().__init__(profile.path.with_suffix(".controller-trust.bin"))

    def records(self, login):
        data = self.read() or {}
        if data.get("login") != list(login) or type(data.get("targets")) is not dict:
            return {}
        return data["targets"]

    def save(self, login, targets):
        if targets:
            self.write(dict(login=list(login), targets=targets))
        else:
            self.clear()


def prune(profile, login=None, removed=()):
    """Called under the sync profile lock, including when signing out."""
    if not profile.path:
        return
    vault = _Vault(profile)
    with vault.lock():
        if login is None:
            vault.clear()
        else:
            targets = vault.records(login)
            if targets.keys() & set(removed):
                vault.save(login, {k: v for k, v in targets.items() if k not in removed})


def _current(service, login, did):
    if not login or not service.local.path or service.graph_login != login or did == service.did:
        return False
    # Use a separate reader so a callback cannot mutate the sync worker's
    # revision. A second launcher may have signed out or changed accounts.
    disk = SyncService(service.did, LocalProfile(service.local.path))
    disk.load()
    return (disk.graph_login == login and did in disk.state.items and
            did in service.state.items and service.graph_login == login)


@dataclass(frozen=True, repr=False)
class Attempt:
    login: tuple
    connection: Connection
    resume: bool = False
    candidate: str = ""

    def proof(self):
        if self.resume or not self.candidate:
            return None
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(self.candidate))
        public = public_key_hex(key)
        one_use = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(self.connection.seed))
        message = f"PureViewRemote/trust/v1|{self.connection.did}|{public}".encode("ascii")
        return dict(trust_key=public, trust_sig=one_use.sign(message).hex())

    def confirm(self, service):
        """Only called by the tunnel after the host acknowledged enrollment."""
        if self.resume or not self.candidate or not service.local.path:
            return False
        conn = self.connection
        vault = _Vault(service.local)
        with vault.lock():
            if not _current(service, self.login, conn.did):
                return False
            targets = vault.records(self.login)
            # The last key records the most recently acknowledged device.
            # Keep that hint inside the existing local, user-protected vault.
            targets.pop(conn.did, None)
            targets[conn.did] = dict(seed=self.candidate, port=conn.port, mesh=conn.mesh)
            vault.save(self.login, targets)
        return True

    def mark_used(self, service):
        """Only a successful resume may update the most recent target."""
        if not self.resume or not service.local.path:
            return
        vault = _Vault(service.local)
        did = self.connection.did
        try:
            with vault.lock():
                targets = vault.records(self.login)
                item = targets.get(did)
                if (isinstance(item, dict) and item.get("seed") == self.connection.seed
                        and next(reversed(targets)) != did and _current(service, self.login, did)):
                    targets[did] = targets.pop(did)
                    vault.save(self.login, targets)
        except UserSyncError:
            pass  # A history update is optional and must never block a session.

    def forget(self, service):
        """A delayed rejection must not delete a newer enrollment."""
        if not self.resume or not service.local.path:
            return
        vault = _Vault(service.local)
        with vault.lock():
            targets = vault.records(self.login)
            item = targets.get(self.connection.did)
            if type(item) is dict and item.get("seed") == self.connection.seed:
                del targets[self.connection.did]
                vault.save(self.login, targets)


def prepare(service, login, connection):
    if not connection or not login:
        return connection
    if not _current(service, login, connection.did):
        raise UserSyncError("微软账号或设备已变化，请重新连接。")
    key = Ed25519PrivateKey.generate()
    return Attempt(login, connection, candidate=key.private_bytes_raw().hex())


def recent(service, login):
    """Select one local device. No network lookup or unlock of the cloud mailbox."""
    if not login or not service.local.path or service.graph_login != login:
        return None
    targets = _Vault(service.local).records(login)
    did = next(reversed(targets), None)
    if did and _current(service, login, did):
        return _validated(login, did, targets[did])


def resume(service, login, did):
    if not _current(service, login, did):
        return None
    try:
        data = _Vault(service.local).records(login).get(did)
    except UserSyncError:
        # A damaged vault cannot authorize a session. Let the caller use
        # the full OneDrive path without overwriting unreadable records.
        return None
    return _validated(login, did, data)


def _validated(login, did, data):
    if (type(data) is not dict or type(data.get("port")) is not int
            or not 1 <= data["port"] <= 65534 or type(data.get("seed")) is not str
            or not re.fullmatch("[0-9a-f]{64}", data["seed"]) or type(data.get("mesh")) is not str
            or not re.fullmatch("[0-9a-f]{24}", data["mesh"])):
        return None
    return Attempt(login, Connection(did, data["port"], data["seed"], data["mesh"]), resume=True)
