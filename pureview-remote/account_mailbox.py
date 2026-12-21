"""Conditional storage of one short, single-use authorization exchange per host.

Only the opt-in personal Microsoft app-folder mode uses this file. The caller
verifies the live app root on enrollment and before starting each connection.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re

import requests

from cloud_errors import UserSyncError
import account_privacy
import onedrive_graph as graph


_LIMIT = 1024
_TEXT = re.compile(r"[A-Za-z0-9|_.-]{1,1024}")
_ETAG = re.compile(r'"[!#-~]{1,512}"')
_ROOT = "OneDrive 应用目录已变化，请刷新设备后重试。（AC-ROOT）"
_LOCATION = "授权文件名称或所在目录不匹配，请刷新后重试。（AC-FILE）"
_RECEIPT = "写入后未能核对 OneDrive 账号授权文件，请刷新后重试。（AC-CHECK）"
_READY = "reply-ready"  # Local cursor, never an HTTP validator.
_CHANGED_FILE = "同账号授权文件已被替换，请在本机关闭后重新开启。"
_IDENTITY = "无法确认授权文件由同一微软用户创建和修改，已拒绝账号连接。（AC-AUTH）"
_INVALID = "账号授权信息无效，请重新发起连接。（AC-DATA）"
_NETWORK = "暂时无法访问 OneDrive 账号授权文件，请稍后重试。"
_FIELDS = "id,name,parentReference,eTag,size,file,folder,deleted,remoteItem,shared,createdBy,lastModifiedBy,lastModifiedDateTime"


def _check_tag(tag: str) -> None:
    # Only a single strong validator, including the surrounding quotation marks.
    if not isinstance(tag, str) or not _ETAG.fullmatch(tag):
        raise UserSyncError(_INVALID)


def _actors(item: dict) -> bool:
    def user(field):
        identity = item.get(field)
        if identity is None:
            return None
        if not isinstance(identity, dict):
            raise UserSyncError(_IDENTITY)
        # Some personal drives report an application instead of a user.
        principal = identity.get("user")
        if principal is None:
            return None
        if not isinstance(principal, dict):
            raise UserSyncError(_IDENTITY)
        value = principal.get("id")
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value)):
            raise UserSyncError(_IDENTITY)
        return value

    creator, editor = user("createdBy"), user("lastModifiedBy")
    if creator and editor and creator != editor:
        raise UserSyncError(_IDENTITY)
    return bool(creator and editor)


@dataclass(frozen=True)
class _Entry:
    item_id: str
    size: int
    tag: str
    confirmed_user: bool
    modified: str


def _body(response, limit: int) -> bytes:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise UserSyncError(_INVALID)
    raw = bytearray()
    for chunk in response.iter_content(min(8192, limit + 1)):
        if len(raw) + len(chunk) > limit:
            raise UserSyncError(_INVALID)
        raw.extend(chunk)
    return bytes(raw)


class Mailbox:
    def __init__(self, token: Callable[[], str], did: str, folder: str):
        if not isinstance(did, str) or not re.fullmatch(r"(?!PV)[A-Z0-9]{4,32}", did):
            raise UserSyncError(_INVALID)
        self._folder = graph._id({"id": folder})
        self._name = f"pvs1-{did}.pvaccess"
        self._path = f"{graph._ITEMS}{self._folder}:/{self._name}"
        self._token = token
        self.file_id = ""
        self.pool = None
        self.app_id = ""
        self._pending = None

    @contextmanager
    def _connection(self):
        try:
            token = graph.GraphStore(self._token)._token()
        except Exception:
            raise UserSyncError(graph._LOGIN) from None
        try:
            if self.pool is not None:
                self.pool.cookies.clear()
                yield self.pool, token
                return
            with requests.Session() as session:
                session.trust_env = False  # No environment proxy or implicit .netrc credentials.
                yield session, token
        except UserSyncError:
            raise
        except Exception:
            # Transport exceptions can contain signed URLs.
            raise UserSyncError(_NETWORK, retryable=True) from None

    def verify_root(self) -> None:
        url = graph._DRIVE + "/special/approot?$select=id,folder,file,deleted,remoteItem,shared,createdBy,lastModifiedBy,lastModifiedDateTime"
        with self._connection() as (session, token):
            root = graph._json(graph._fetch(session, token, url))
            if (graph._id(root) != self._folder or not isinstance(root.get("folder"), dict)
                    or root.get("file") is not None):
                raise UserSyncError(_ROOT)
            account_privacy.verify(root, self.app_id, session, token)

    def _file(self, item, session, token) -> _Entry:
        verified = _actors(item)
        parent = item.get("parentReference")
        if (item.get("name") != self._name or not isinstance(parent, dict)
                or parent.get("id") != self._folder):
            raise UserSyncError(_LOCATION)
        _check_tag(item.get("eTag"))
        meta = graph._File.parse(item)
        if meta.item_id == self._folder or meta.size > _LIMIT:
            raise UserSyncError(_INVALID)
        if self.file_id and self.file_id != meta.item_id:
            raise UserSyncError(_CHANGED_FILE)
        account_privacy.verify(item, self.app_id, session, token)
        return _Entry(meta.item_id, meta.size, meta.tag, verified, item.get("lastModifiedDateTime"))

    def _lookup(self, session, token, previous="", *, fresh=False) -> _Entry | None:
        headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity", "Cache-Control": "no-cache"}
        if previous:
            headers["If-None-Match"] = previous
        with session.request("GET", self._path + "?$select=" + _FIELDS, headers=headers,
                             stream=True, timeout=(5, 12), allow_redirects=False) as response:
            if response.status_code == 404:
                return None
            if response.status_code == 304 and previous:
                raise _Unchanged
            _expect(response, 200)
            entry = self._file(graph._json(_body(response, 65536)), session, token)
            if fresh:
                # Stale requests left behind while the PC was off must not issue new grants.
                try:
                    date = response.headers.get("Date")
                    now = parsedate_to_datetime(date) if date else datetime.now(timezone.utc)
                    start = datetime.fromisoformat(entry.modified.replace("Z", "+00:00"))
                    if not -5 <= (now - start).total_seconds() <= 60:
                        raise ValueError
                except (AttributeError, TypeError, OverflowError, ValueError):
                    raise UserSyncError("同账号请求已过期，请从控制端重新连接。") from None
            return entry

    def read(self, previous: str = "") -> tuple[str, str] | None:
        if previous == _READY and self._pending is not None:
            reply, self._pending = self._pending, None
            return reply
        if previous != "":
            _check_tag(previous)
        with self._connection() as (session, token):
            try:
                meta = self._lookup(session, token, previous)
            except _Unchanged:
                return None
            if meta is None:
                return "", ""
            if meta.tag == previous:
                return None
            return self._download(session, token, meta), meta.tag

    def _download(self, session, token, meta):
        url = graph._ITEMS + meta.item_id + "/content"
        headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity", "If-Match": meta.tag}
        for hop in range(2):
            with session.request("GET", url, headers=headers, stream=True, timeout=(5, 12),
                                 allow_redirects=False) as response:
                if response.status_code == 302 and not hop:
                    url = response.headers.get("Location")
                    if (not graph._download_host(url) or response.raw is not None
                            and len(response.raw.headers.getlist("Location")) != 1):
                        raise UserSyncError(graph._DOWNLOAD_LINK)
                    session.cookies.clear()
                    headers = {"Accept-Encoding": "identity"}
                    continue
                _expect(response, 200, cdn=bool(hop))
                data = _body(response, meta.size)
                if len(data) != meta.size:
                    raise UserSyncError(graph._CHANGED, retryable=True)
                if not data.isascii():
                    raise UserSyncError(_INVALID)
                text = data.decode("ascii")
                if not _TEXT.fullmatch(text):
                    raise UserSyncError(_INVALID)
                if text.startswith(("ask|", "ok|")) and not meta.confirmed_user:
                    raise UserSyncError(_IDENTITY)
                return text

    def _confirm(self, session, token, receipt, text, etag, current):
        # A successful Graph PUT can omit fields. Correlate the receipt to the
        # existing path, version and exact content, without submitting it twice.
        item_id = graph._id(receipt)
        parent = receipt.get("parentReference")
        tag = receipt.get("eTag")
        if (item_id == self._folder or current and item_id != current.item_id
                or self.file_id and item_id != self.file_id or receipt.get("folder") is not None
                or "name" in receipt and receipt["name"] != self._name
                or "file" in receipt and not isinstance(receipt["file"], dict)
                or "size" in receipt and (type(receipt["size"]) is not int or receipt["size"] != len(text))
                or parent is not None and (not isinstance(parent, dict)
                                            or parent.get("id") not in (None, self._folder))):
            raise UserSyncError(_RECEIPT)
        if tag is not None:
            _check_tag(tag)
            if tag == etag:
                raise UserSyncError(_RECEIPT)
        _actors(receipt)
        account_privacy.verify(receipt, self.app_id, session, token)
        saved = self._lookup(session, token)
        if not saved or item_id != saved.item_id or saved.tag == etag:
            raise UserSyncError(_RECEIPT)
        content = self._download(session, token, saved)
        if content == text and (tag is None or tag == saved.tag):
            self.file_id = item_id
            return saved.tag
        # A fast host can replace the request before the verification GET.
        # Preserve its actual version for the normal authenticated response parser.
        if text.startswith("ask|") and content.startswith("ok|" + text[4:] + "|") and tag != saved.tag:
            self.file_id = item_id
            self._pending = (content, saved.tag)
            return _READY
        raise UserSyncError(_RECEIPT)

    def write(self, text: str, etag: str) -> str:
        if not isinstance(text, str) or not _TEXT.fullmatch(text):
            raise UserSyncError(_INVALID)
        grant = text.startswith("ok|")
        if grant or etag != "":
            _check_tag(etag)
        with self._connection() as (session, token):
            current = None
            if etag:
                current = self._lookup(session, token, fresh=grant)
                if not current or current.tag != etag:
                    raise UserSyncError(graph._CHANGED, retryable=True)
                if grant and not current.confirmed_user:
                    raise UserSyncError(_IDENTITY)
                url = graph._ITEMS + current.item_id + "/content"
            else:
                url = self._path + ":/content?@microsoft.graph.conflictBehavior=fail"
            receipt = graph._json(graph._fetch(session, token, url, data=text.encode("ascii"), match=etag))
            parent = receipt.get("parentReference")
            if (not isinstance(parent, dict) or parent.get("id") is None
                    or any(receipt.get(k) is None for k in ("eTag", "name", "size", "file"))):
                return self._confirm(session, token, receipt, text, etag, current)
            saved = self._file(receipt, session, token)
            if saved.size != len(text) or saved.tag == etag or (current and saved.item_id != current.item_id):
                raise UserSyncError(graph._CHANGED, retryable=True)
            self.file_id = saved.item_id
            return saved.tag

    def delete(self, etag: str) -> None:
        _check_tag(etag)
        with self._connection() as (session, token):
            current = self._lookup(session, token)
            if current is None:
                return
            if current.tag != etag:
                raise UserSyncError(graph._CHANGED, retryable=True)
            headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity", "If-Match": etag}
            with session.request("DELETE", graph._ITEMS + current.item_id, headers=headers, stream=True,
                                 timeout=(5, 12), allow_redirects=False) as response:
                _expect(response, 204)


class _Unchanged(Exception):
    """Graph honored the metadata If-None-Match poll."""


def _expect(response, success: int, *, cdn=False) -> None:
    if 300 <= response.status_code < 400:
        raise UserSyncError(graph._EXTRA_LINK if cdn else graph._GRAPH_LINK)
    if response.status_code != success:
        graph._failure(response.status_code, response.headers)
