"""Separate account and shared-key address books. No remote access credentials."""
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
from onedrive_folder import FolderStore, KeyFolderStore, discover_roots
from version_info import MICROSOFT_CLIENT_ID

ACCOUNT_MODES = ("account_folder", "account_graph")
LEGACY_MODES = ("folder", "graph")
KEY_MODES = (*LEGACY_MODES, "shared")
_NAMESPACE = b"PureViewRemote/OneDrive/v1\0"
_LOCAL_ERROR = "本机同步资料无法读取。请使用原 Windows 账户，或断开同步后重新设置。"
_MISSING = "同步文件尚未全部到达，已保留本机列表。请检查目录同步状态后刷新。"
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
    access_epoch: str = field(default="", repr=False)

    @property
    def uses_account(self):
        return self.mode in ACCOUNT_MODES

    @property
    def legacy(self):
        return self.mode in LEGACY_MODES


@dataclass(frozen=True, repr=False)
class FolderTransfer:
    """Held in memory only while the user confirms the destination in Tk."""
    source: Snapshot
    account: str
    identity: str
    destination: dict
    login: object
    store: object

    @property
    def additions(self):
        # A tombstone counts as present. Never restore a deleted device on import.
        return {did: label for did, label in self.source.items.items() if did not in self.destination}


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

    def _snapshot(self, data):
        items = directory.devices(data["records"])
        epoch = ""
        if data["mode"] == "account_graph" and self.did in items and data.get("access_host") == self.did:
            epoch = data.get("access_epoch", "")
            if not epoch or uuid.UUID(epoch).hex != epoch or not data.get("access_folder") or not data.get("access_file"):
                raise UserSyncError(_LOCAL_ERROR)
        return Snapshot(data["mode"], data["account"], items, data["checked"], access_epoch=epoch)

    def load(self):
        self.state = Snapshot()
        self._store = self._login = self._data = None
        try:
            data = self.local.read()
            if data is None:
                return
            mode = data["mode"]
            if mode in KEY_MODES:
                if directory.clean_key(data["key"]) != data["key"]:
                    raise ValueError
            elif mode not in ACCOUNT_MODES or "key" in data:
                raise ValueError
            if (uuid.UUID(data["writer"]).hex != data["writer"] or not isinstance(data["sources"], list)
                    or not isinstance(data["location"], str) or not data["location"]):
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
        if not self._data or self.state.mode not in KEY_MODES:
            raise UserSyncError("此同步方式没有同步密钥。")
        return self._data["key"]

    def _open(self, data, interactive=False):
        mode = data["mode"]
        if mode == "shared":
            return KeyFolderStore(data["location"]), None
        if mode == "account_folder":
            return FolderStore(data["location"], account=True), None
        if mode == "folder":
            return FolderStore(data["location"]), None
        if mode not in ("graph", "account_graph"):
            raise UserSyncError("请选择同步方式。")
        from onedrive_auth import MicrosoftLogin
        from onedrive_graph import GraphStore
        login = MicrosoftLogin(data["location"], data["cache"], data["identity"])
        if interactive:
            login.sign_in()
        if mode == "account_graph":
            return GraphStore(login.token, account=True), login
        return GraphStore(login.token), login

    def _save(self, data, login):
        if login:
            data.update(cache=login.serialize(), identity=login.home_id, account=login.username)
        if "access_host" in data and self.did not in directory.devices(data["records"]):
            for key in ("access_host", "access_folder", "access_epoch", "access_file"):
                data.pop(key, None)
        state = self._snapshot(data)
        # Avoid rewriting a profile for a timestamp alone.
        if self._data is None or dict(data, checked=self._data["checked"]) != self._data:
            self.local.write(data)
            self._data = data
        self.state = state

    def setup_account(self, mode, location, label):
        """An explicit enrollment does not require a second machine or any pairing secret."""
        if mode not in ACCOUNT_MODES:
            raise UserSyncError("请选择 OneDrive 账号来源。")
        self._enroll(mode, location, label)

    def setup(self, mode, location, key, label, create):
        if mode not in KEY_MODES:
            raise UserSyncError("请选择密钥同步目录。")
        self._enroll(mode, location, label, key, create)

    def _enroll(self, mode, location, label, key=None, create=False):
        if self._data or self.state.recovery:
            raise UserSyncError("请先断开当前同步。")
        with self.local.lock():
            self._check_current()
            self._setup(mode, location, key, label, create)

    def _setup(self, mode, location, key, label, create):
        if not location:
            raise UserSyncError("请选择同步目录或填写客户端 ID。")
        location = str(location)
        data = dict(mode=mode, location=location, account=location if mode not in ("graph", "account_graph") else "",
                    writer=uuid.uuid4().hex, cache="", identity="",
                    records={}, sources=[], checked=0)
        if mode in KEY_MODES:
            data["key"] = directory.clean_key(key)
        if label is None:
            raise UserSyncError("请设置本机名称。")
        label = directory.change({}, self.did, label)[self.did]["label"]
        store, login = self._open(data, interactive=True)
        blobs = store.read_all()
        if mode in KEY_MODES:
            if create and blobs:
                raise UserSyncError("已有加密列表。请选「加入已有列表」，输入原同步密钥。")
            if not create and not blobs:
                raise UserSyncError("还没找到加密列表。请确认两端选择了同一目录并等待文件同步完成。")
        records = self._merge(data, blobs)
        # Persist the protected profile (including any new key) before the first write.
        data.update(records=records, sources=sorted(blobs))
        self._save(data, login)
        self._store, self._login = store, login
        # A re-login must not replace an existing friendly name with the Windows hostname.
        existing = records.get(self.did, {}).get("label")
        self._apply(blobs, records, self.did, existing if mode in ACCOUNT_MODES and existing else label)

    def preview_folder_transfer(self):
        """Authenticate into a separate session. No device info leaves this PC yet."""
        if self.state.mode != "account_folder":
            raise UserSyncError("只能从本机 OneDrive 账号目录迁移。")
        with self.local.lock():
            self._check_current()
            self._refresh(False, None, None)
            source = self.state
        # Release the local lock while the user is in the browser.
        store, login = self._open(dict(mode="account_graph", location=MICROSOFT_CLIENT_ID,
                                       cache="", identity=""), interactive=True)
        records = directory.account_merge(store.read_all())
        if not login.username or not login.username.isprintable() or not login.home_id:
            raise UserSyncError("无法确认目标微软账号，已保留原目录。请重新登录。")
        return FolderTransfer(source, login.username, login.home_id, records, login, store)

    def transfer_folder(self, preview: FolderTransfer):
        """Commit only the reviewed transfer. No pairing records or credentials are copied."""
        changed = "账号或设备列表已变化，未迁移。请刷新后再次确认。"
        with self.local.lock():
            self._check_current()
            if self.state.mode != "account_folder" or self.state.account != preview.source.account:
                raise UserSyncError(changed)
            self._refresh(False, None, None)
            if self.state.items != preview.source.items:
                raise UserSyncError(changed)
            store, login = preview.store, preview.login
            blobs = store.read_all()
            records = directory.account_merge(blobs)
            if (records != preview.destination or login.home_id != preview.identity
                    or login.username != preview.account):
                raise UserSyncError(changed)
            data = dict(mode="account_graph", location=MICROSOFT_CLIENT_ID, writer=uuid.uuid4().hex)
            self._publish(data, store, blobs, records, preview.additions)
            try:
                self._save(data, login)
            except UserSyncError:
                raise UserSyncError("应用目录已更新，本机仍使用原目录。请检查本机存储后重新迁移。") from None
            self._store, self._login = store, login

    def migrate_account(self):
        """Explicit, one-way v1.6 upgrade on the original provider. Leave encrypted files untouched."""
        if not self.state.legacy:
            raise UserSyncError("仅能从已解锁的 v1.6 列表转入原 OneDrive 账号。")
        with self.local.lock():
            self._check_current()
            confirmed = self.state.items
            self._refresh(False, None, None)
            if self.state.items != confirmed:
                raise UserSyncError("原列表已有变更，请核对设备后重新确认。", retryable=True)
            old = self._data
            data = dict(mode="account_" + old["mode"], writer=uuid.uuid4().hex,
                        location=old["location"], account=old["account"],
                        cache=old["cache"], identity=old["identity"])
            store, login = self._open(data)
            blobs = store.read_all()
            records = directory.account_merge(blobs)
            # Preserve newer account-side choices, including explicit removals.
            missing = {did: label for did, label in confirmed.items() if did not in records}
            self._publish(data, store, blobs, records, missing)
            try:
                self._save(data, login)
            except UserSyncError:
                raise UserSyncError("账号目录已更新，但本机切换失败，仍保留原加密列表。请检查存储空间后重试。") from None
            self._store, self._login = store, login

    def refresh(self, *, sign_in=False, target=None, label=None):
        if not self._data:
            raise UserSyncError("请先设置同步。")
        with self.local.lock():
            self._check_current()
            self._refresh(sign_in, target, label)

    def publish_mobile(self, record):
        """Explicit account-only action. Never modify or re-enroll a directory entry."""
        from mobile_pairing import MobileRecord

        if not self.state.uses_account or not isinstance(record, MobileRecord) or record.did != self.did:
            raise UserSyncError("只能在账号同步中发布本机的手机配对信息。")
        with self.local.lock():
            self._check_current()
            if self.did not in self.state.items:
                raise UserSyncError("请先将本机添加到账号设备列表。")
            # Check for remote removals and provider conflicts before writing.
            self._refresh(False, None, None)
            if self.did not in self.state.items:
                raise UserSyncError("本机已从账号设备列表移除，未写入手机配对信息。")
            self._store.put_mobile(record)

    def _refresh(self, sign_in, target, label):
        if self._store is None or sign_in:
            self._store, self._login = self._open(self._data, sign_in)
        blobs = self._store.read_all()
        previous = self._data["records"]
        if not set(self._data["sources"]).issubset(blobs):
            raise UserSyncError(_MISSING, retryable=True)
        records = self._merge(self._data, blobs)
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
        edits = {target: label} if target is not None and records.get(target, {}).get("label") != label else {}
        self._publish(data, self._store, blobs, records, edits)
        self._save(data, self._login)

    @staticmethod
    def _merge(data, blobs):
        if data["mode"] in ACCOUNT_MODES:
            return directory.account_merge(blobs)
        return directory.merge(data["key"], blobs)

    def _publish(self, data, store, blobs, records, edits):
        if edits:
            account = data["mode"] in ACCOUNT_MODES
            writer = data["writer"]
            name = f"pva1-{writer}.pvlist" if account else f"pv1-{writer}.pvault"
            if name not in blobs and len(blobs) >= 64:
                raise UserSyncError("同步文件已达 64 个，不能再添加设备。")
            own = self._merge(data, {name: blobs[name]}) if name in blobs else {}
            for did, label in edits.items():
                records = directory.change(records, did, label)
                own[did] = records[did]
            payload = (directory.account_seal(writer, own) if account
                       else directory.seal(data["key"], writer, own))
            store.put(name, payload)
            blobs[name] = payload
        data.update(records=records, sources=sorted(blobs), checked=time.time())

    def toggle_account_access(self, enable, check_host):
        """Local consent lives only in the Windows user's encrypted profile."""
        from account_access import parse
        from account_mailbox import Mailbox

        with self.local.lock():
            self._check_current()
            if self.state.mode != "account_graph" or bool(self.state.access_epoch) == enable:
                raise UserSyncError(_CHANGED)
            if enable:
                check_host()
                self._refresh(False, None, None)
                if self.did not in self.state.items:
                    raise UserSyncError("请先将本机加入同步设备。")
                folder = self._store._folder
                box = Mailbox(self._login.token, self.did, folder)
                box.app_id = self._data["location"]
                box.verify_root()
                text, tag = box.read()
                if tag:
                    parse(text)  # Never replace unrelated files.
                epoch = uuid.uuid4().hex
                box.write("open|" + epoch, tag)
                check_host()
                self._save(dict(self._data, access_host=self.did, access_epoch=epoch,
                                access_folder=folder, access_file=box.file_id), self._login)
                return
            # Local revocation must work offline, even if cloud cleanup fails.
            old = self._data
            data = dict(old)
            for key in ("access_host", "access_folder", "access_epoch", "access_file"):
                data.pop(key, None)
            self._save(data, None)
        try:
            _, login = self._open(old)
            box = Mailbox(login.token, self.did, old["access_folder"])
            box.app_id = old["location"]
            box.file_id = old["access_file"]
            box.verify_root()
            text, tag = box.read()
            if tag and parse(text)[1] == old["access_epoch"]:
                box.delete(tag)
        except Exception:
            return "已在本机关闭。云端标记未清除，无法用于新连接。"
