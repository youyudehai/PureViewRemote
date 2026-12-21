"""Explicit, conditional PureView profile edits in a personal OneDrive AppFolder."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
import json
import threading

from PIL import Image
import requests

import account_privacy as privacy
from cloud_errors import UserSyncError
from cloud_sync import LocalProfile, SyncService
import onedrive_graph as graph


_NAME = "pureview-profile-v1.json"
_LIMIT = 65_536
_AVATAR_LIMIT = 45_000
_FIELDS = "id,name,parentReference,eTag,size,file,folder,deleted,remoteItem,shared,createdBy,lastModifiedBy"
_ACCOUNT = "微软账号或应用目录已变化，请重新打开个人资料。"
_INVALID = "昵称或头像格式不受支持，未覆盖云端资料。请检查昵称并重新选择头像。"
_OWNER = "无法确认这份资料属于当前微软账号。请检查 OneDrive 应用目录。"
_CHANGED = "个人资料已在其他设备上更改，请刷新后再编辑。"
_NETWORK = "暂时无法同步个人资料，请检查 OneDrive 连接后重试。"
_RECEIPT = "无法确认个人资料是否已保存，请刷新后核对。"


class ProfileConflict(UserSyncError):
    def __init__(self):
        super().__init__(_CHANGED)


@dataclass(frozen=True, repr=False)
class ProfileRecord:
    nickname: str
    avatar: bytes = b""
    etag: str = ""


def _validate(record):
    from account_profile import nickname

    try:
        if not isinstance(record, ProfileRecord) or nickname(record.nickname) != record.nickname:
            raise ValueError
        data = record.avatar
        if not isinstance(data, bytes) or len(data) > _AVATAR_LIMIT:
            raise ValueError
        if data:
            if not data.endswith(b"\xff\xd9"):
                raise ValueError
            with Image.open(BytesIO(data), formats=("JPEG",)) as image:
                if image.format != "JPEG" or image.size != (192, 192) or "exif" in image.info:
                    raise ValueError
                image.load()
        return record
    except Exception:
        raise UserSyncError(_INVALID) from None


def _encode(record):
    _validate(record)
    body = {"v": 1, "nickname": record.nickname, "avatar": base64.b64encode(record.avatar).decode("ascii")}
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > _LIMIT:
        raise UserSyncError(_INVALID)
    return encoded


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _decode(data, tag):
    try:
        if not 0 < len(data) <= _LIMIT:
            raise ValueError
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        if (not isinstance(obj, dict) or obj.keys() != {"v", "nickname", "avatar"}
                or type(obj["v"]) is not int or obj["v"] != 1 or not isinstance(obj["avatar"], str)):
            raise ValueError
        text = obj["avatar"].encode("ascii")
        avatar = base64.b64decode(text, validate=True)
        if base64.b64encode(avatar) != text:
            raise ValueError
        return _validate(ProfileRecord(obj["nickname"], avatar, tag))
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise UserSyncError(_INVALID) from None


class ProfileCloud:
    """One instance per login. Construction is safe on Tk, all I/O is worker-only."""

    def __init__(self, service):
        self.binding = service.graph_login
        self._path = service.local.path
        self._lock = threading.Lock()
        self._folder = self._owner = self._cache = None
        self._store = self._login_cache = None

    def _current(self):
        if not self.binding or not self._path:
            raise UserSyncError(_ACCOUNT)
        service = SyncService(self.binding[0], LocalProfile(self._path))
        service.load()
        if service.graph_login != self.binding:
            raise UserSyncError(_ACCOUNT)
        return service

    @contextmanager
    def _session(self):
        with self._lock:
            try:
                service = self._current()
                if self._store is None or self._login_cache != service._data["cache"]:
                    self._store, _ = service._open(service._data)
                    self._login_cache = service._data["cache"]
                token = self._store._token()
                with requests.Session() as session:
                    session.trust_env = False
                    url = graph._DRIVE + "/special/approot?$select=id,folder,file,deleted,remoteItem,shared"
                    root = graph._json(graph._fetch(session, token, url))
                    folder = graph._id(root)
                    if (not isinstance(root.get("folder"), dict) or root.get("file") is not None
                            or self._folder and self._folder != folder):
                        raise UserSyncError(_ACCOUNT)
                    owner = privacy._owner(root)  # Reject remote items, including shared shortcuts.
                    if self._owner and owner and owner != self._owner:
                        raise UserSyncError(_OWNER)
                    self._folder = folder
                    self._base = graph._ITEMS + folder + ":/" + _NAME
                    yield session, token, root
                    self._current()
            except UserSyncError as error:
                if str(error) == graph._CHANGED:
                    raise ProfileConflict() from None
                if str(error) in (_ACCOUNT, _INVALID, _OWNER, _CHANGED, _RECEIPT, graph._LOGIN):
                    raise
                message = _OWNER if str(error).startswith("无法确认授权文件") or "（AC-" in str(error) else _NETWORK
                raise UserSyncError(message, retryable=error.retryable, retry_after=error.retry_after) from None
            except Exception:
                raise UserSyncError(_NETWORK, retryable=True) from None

    def _lookup(self, session, token, root, *, editing=False):
        headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
        with session.request("GET", self._base + "?$select=" + _FIELDS, headers=headers,
                             timeout=(5, 12), stream=True, allow_redirects=False) as response:
            if response.status_code == 404:
                item = None
            else:
                if response.status_code != 200:
                    graph._failure(response.status_code, response.headers)
                raw = bytearray()
                for chunk in response.iter_content(8192):
                    if len(raw) + len(chunk) > _LIMIT:
                        raise UserSyncError(_INVALID)
                    raw.extend(chunk)
                item = graph._json(raw)
        # An absent profile is a normal first login. No probe or profile is
        # written just because the local Windows user has chosen a portrait.
        if item is None and not editing:
            return None
        self._owner = privacy.identify(root, session, token, self._owner)
        if item is None:
            return None
        meta = self._file(item)
        if not privacy.actors(item, self._owner):
            # Some personal drives omit the actor fields on projected queries.
            full = graph._json(graph._fetch(session, token, graph._ITEMS + meta.item_id))
            if self._file(full) != meta or not privacy.actors(full, self._owner):
                raise UserSyncError(_OWNER)
        return meta

    def _file(self, item):
        parent = item.get("parentReference")
        if (item.get("name") != _NAME or not isinstance(parent, dict) or parent.get("id") != self._folder
                or not isinstance(item.get("eTag"), str) or not privacy.ETAG.fullmatch(item["eTag"])
                or item.get("id") == self._folder or item.get("folder") is not None
                or item.get("remoteItem") is not None or item.get("deleted") is not None):
            raise UserSyncError(_OWNER)
        return graph._File.parse(dict(item, cTag=None))

    def _load(self, context, meta, *, written=None):
        if written is None and self._cache and self._cache[0] == meta:
            return self._cache[1]
        session, token, _ = context
        url = graph._ITEMS + meta.item_id + "/content"
        data = graph._fetch(session, token, url, content=True)
        if written is not None and data != written:
            raise UserSyncError(_RECEIPT)
        # A signed CDN redirect may not enforce the original item version.
        if len(data) != meta.size or self._lookup(*context) != meta:
            raise ProfileConflict()
        record = _decode(data, meta.tag)
        self._cache = meta, record
        return record

    def profile(self) -> ProfileRecord | None:
        with self._session() as context:
            meta = self._lookup(*context)
            if not meta:
                self._cache = None
                return None
            return self._load(context, meta)

    def publish_profile(self, record: ProfileRecord, expected_tag: str | None) -> ProfileRecord:
        """Call only for an explicit user save. A missing version can only create."""
        data = _encode(record)
        with self._session() as context:
            session, token, _ = context
            meta = self._lookup(*context, editing=True)
            if meta:
                if (expected_tag != meta.tag or self._cache and self._cache[0].item_id != meta.item_id):
                    raise ProfileConflict()
                self._load(context, meta)  # Never replace an unknown format.
                url, match = graph._ITEMS + meta.item_id + "/content", meta.tag
            elif expected_tag:
                raise ProfileConflict()
            else:
                url, match = self._base + ":/content?@microsoft.graph.conflictBehavior=fail", None
            self._current()
            receipt = graph._json(graph._fetch(session, token, url, data=data, match=match))
            # Accept a sparse receipt only after rechecking the exact app path,
            # item, actors, new version and body. Never retry an ambiguous PUT.
            parent = receipt.get("parentReference")
            item_id = graph._id(receipt)
            if (meta and meta.item_id != item_id or receipt.get("name", _NAME) != _NAME
                    or "file" in receipt and not isinstance(receipt["file"], dict)
                    or receipt.get("folder") is not None
                    or "size" in receipt and (type(receipt["size"]) is not int or receipt["size"] != len(data))
                    or parent is not None and (not isinstance(parent, dict) or parent.get("id") not in (None, self._folder))):
                raise UserSyncError(_RECEIPT)
            privacy.actors(receipt, self._owner)
            saved = self._lookup(*context)
            if (not saved or saved.item_id != item_id or saved.tag == match
                    or saved.size != len(data) or receipt.get("eTag", saved.tag) != saved.tag):
                raise UserSyncError(_RECEIPT)
            return self._load(context, saved, written=data)
