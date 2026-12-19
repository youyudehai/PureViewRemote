"""Single-worker OneDrive address book. No host, control or viewer dependencies."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import uuid

from access_keys import _dpapi
import cloud_directory as directory
from cloud_errors import UserSyncError
from onedrive_folder import FolderStore, discover_roots

_NAMESPACE = b"PureViewRemote/OneDrive/v1\0"
_LOCAL_ERROR = "本机同步资料无法读取。请使用原 Windows 账户，或断开同步后用同步密钥重新加入。"
_MISSING = "同步文件尚未全部到达，已保留本机列表。请检查 OneDrive 同步状态后刷新。"
_CHANGED = "另一窗口已更改本机同步资料。已重新读取，请确认后重试。"


def retry_delay(failures: int, error: UserSyncError | None) -> int | None:
    if not error:
        return 180
    if not error.retryable:
        return None
    return int(max(30 * 2 ** min(5, failures), error.retry_after + 1))


@dataclass(frozen=True)
class Snapshot:
    mode: str = ""
    account: str = ""
    items: dict[str, str] = field(default_factory=dict)
    checked: float = 0
    recovery: bool = False


class LocalProfile:
    """Bind both the sync key and the optional OAuth cache to the Windows user."""

    def __init__(self, path=None):
        base = os.environ.get("LOCALAPPDATA")
        self.path = Path(path) if path else (
            Path(base) / "PureViewRemote" / "onedrive.bin" if base and Path(base).is_absolute() else None
        )
        self.revision = None

    @contextmanager
    def lock(self):
        # Use a stable sibling, not the profile inode replaced by each save.
        # Do not remove it on release. Closing the handle releases the OS lock.
        if not self.path:
            raise UserSyncError(_LOCAL_ERROR)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.with_suffix(".lock").open("a+b")
        except OSError:
            raise UserSyncError("无法锁定本机同步资料，请检查文件权限。") from None
        with handle:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise UserSyncError("另一窗口正在同步，请稍后重试。", retryable=True) from None
            yield

    def read(self):
        self.revision = None
        if self.path is None:
            return None
        try:
            try:
                file = self.path.open("rb")
            except FileNotFoundError:
                return None
            with file:
                payload = file.read(4 * 1024 * 1024 + 1)
                size = os.fstat(file.fileno()).st_size
            self.revision = (size, hashlib.sha256(payload).digest())
            if len(payload) > 4 * 1024 * 1024:
                raise ValueError
            decoded = _dpapi(payload, protect=False)
            if not decoded.startswith(_NAMESPACE):
                raise ValueError
            data = json.loads(decoded[len(_NAMESPACE):])
            if not isinstance(data, dict):
                raise ValueError
            return data
        except Exception:
            raise UserSyncError(_LOCAL_ERROR) from None

    def write(self, data):
        try:
            if not self.path:
                raise OSError
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            secured = _dpapi(_NAMESPACE + raw, protect=True)
            if not secured or len(secured) > 4 * 1024 * 1024:
                raise ValueError
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".pv-config-", delete=False)
            try:
                with temp:
                    temp.write(secured)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp.name, self.path)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        except Exception:
            raise UserSyncError("无法安全保存同步资料，请检查 Windows 账户和本机存储空间。") from None

    def clear(self):
        if self.path:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                raise UserSyncError("无法清除本机同步资料，请检查文件权限。") from None


class SyncService:
    """All calls are serialized off Tk. Never write an edit based on a failed read."""

    def __init__(self, device_id, profile=None):
        self.did = device_id
        self.local = profile or LocalProfile()
        self.state = Snapshot()
        self._data = self._store = self._login = None

    @staticmethod
    def roots():
        return [str(path) for path in discover_roots()]

    @staticmethod
    def _snapshot(data):
        return Snapshot(data["mode"], data["account"], directory.devices(data["records"]), data["checked"])

    def load(self):
        self.state = Snapshot()
        self._store = self._login = self._data = None
        try:
            data = self.local.read()
            if data is None:
                return
            if (data["mode"] not in ("graph", "folder") or directory.clean_key(data["key"]) != data["key"]
                    or uuid.UUID(data["writer"]).hex != data["writer"] or not isinstance(data["sources"], list)):
                raise ValueError
            self.state = self._snapshot(data)
            self._data = data
        except Exception:
            self.state = Snapshot(recovery=True)
            self._damaged_revision = self.local.revision
            raise UserSyncError(_LOCAL_ERROR) from None

    def _check_current(self):
        # As a second launch may have outlived a tray instance, validate the
        # complete persisted state before using cached tokens or writing edits.
        try:
            if self.local.read() == self._data:
                return
        except UserSyncError:
            pass
        self.load()
        raise UserSyncError(_CHANGED)

    def unlink(self):
        with self.local.lock():
            if self.state.recovery:
                # Explicit recovery must never erase a replacement profile.
                try:
                    self.local.read()
                except UserSyncError:
                    pass
                if not self._damaged_revision or self.local.revision != self._damaged_revision:
                    self.load()
                    raise UserSyncError(_CHANGED)
            else:
                self._check_current()
            self.local.clear()
            self._store = self._login = self._data = None
            self.state = Snapshot()

    def key(self):
        return self._data["key"]

    def _open(self, data, interactive=False):
        if data["mode"] == "folder":
            return FolderStore(data["location"]), None
        from onedrive_auth import MicrosoftLogin
        from onedrive_graph import GraphStore
        login = MicrosoftLogin(data["location"], data["cache"], data["identity"])
        if interactive:
            login.sign_in()
        return GraphStore(login.token), login

    def _save(self, data, login):
        if login:
            data.update(cache=login.serialize(), identity=login.home_id, account=login.username)
        state = self._snapshot(data)
        # Avoid rewriting a profile for a timestamp alone.
        if self._data is None or dict(data, checked=self._data["checked"]) != self._data:
            self.local.write(data)
            self._data = data
        self.state = state

    def setup(self, mode, location, key, label, create):
        if self._data or self.state.recovery or mode not in ("folder", "graph"):
            raise UserSyncError("请先断开当前同步。")
        with self.local.lock():
            self._check_current()
            self._setup(mode, location, key, label, create)

    def _setup(self, mode, location, key, label, create):
        data = dict(mode=mode, location=location, account=location if mode == "folder" else "",
                    key=directory.clean_key(key), writer=uuid.uuid4().hex, cache="", identity="",
                    records={}, sources=[], checked=0)
        if label is None:
            raise UserSyncError("请设置本机名称。")
        directory.change({}, self.did, label)
        store, login = self._open(data, interactive=True)
        blobs = store.read_all()
        if create and blobs:
            raise UserSyncError("已有加密列表。请选「加入已有列表」，输入第一台电脑上的同步密钥。")
        if not create and not blobs:
            raise UserSyncError("还没找到列表。请确认两端账户和方式一致，等 OneDrive 同步完成再加入。")
        records = directory.merge(data["key"], blobs)
        # Persist the only local copy of the key BEFORE publishing anything.
        data.update(records=records, sources=sorted(blobs))
        self._save(data, login)
        self._store, self._login = store, login
        self._apply(blobs, records, self.did, label)

    def refresh(self, *, sign_in=False, target=None, label=None):
        if not self._data:
            raise UserSyncError("请先设置同步。")
        with self.local.lock():
            self._check_current()
            self._refresh(sign_in, target, label)

    def _refresh(self, sign_in, target, label):
        if self._store is None or sign_in:
            self._store, self._login = self._open(self._data, sign_in)
        blobs = self._store.read_all()
        previous = self._data["records"]
        if not set(self._data["sources"]).issubset(blobs):
            raise UserSyncError(_MISSING, retryable=True)
        records = directory.merge(self.key(), blobs)
        for did, old in previous.items():
            new = records.get(did)
            if (not new or new["seq"] < old["seq"] or
                    (new["seq"] == old["seq"] and old["label"] is None and new["label"] is not None)):
                raise UserSyncError(_MISSING, retryable=True)
        if target is not None:
            if target != self.did and target not in self.state.items:
                raise UserSyncError("只能添加本机，其他电脑须在各自的客户端加入。")
            if previous.get(target) != records.get(target):
                self._apply(blobs, records)
                raise UserSyncError("另一台电脑已修改该设备，列表已更新。请确认后重试。", retryable=True)
        self._apply(blobs, records, target, label)

    def _apply(self, blobs, records, target=None, label=None):
        data = dict(self._data)
        if target is not None and records.get(target, {}).get("label") != label:
            records = directory.change(records, target, label)
            writer = data["writer"]
            name = f"pv1-{writer}.pvault"
            if name not in blobs and len(blobs) >= 64:
                raise UserSyncError("同步文件已达 64 个，不能再添加设备。")
            # Never republish another writer's entries under a new identifier.
            own = directory.merge(data["key"], {name: blobs[name]}) if name in blobs else {}
            own[target] = records[target]
            payload = directory.seal(data["key"], writer, own)
            self._store.put(name, payload)
            blobs[name] = payload
        data.update(records=records, sources=sorted(blobs), checked=time.time())
        self._save(data, self._login)
