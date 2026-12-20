"""Microsoft Graph storage for device records in a personal OneDrive app folder.

Use one GraphStore per signed-in account with delegated Files.ReadWrite.AppFolder.
Only the selected namespace and its version tags are cached in memory. The caller
owns the retry budget and must repeat the complete read/merge/write on conflicts.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import json
import re
import time
from urllib.parse import urlsplit

import requests

from cloud_errors import UserSyncError


_DRIVE = "https://graph.microsoft.com/v1.0/me/drive"
_ITEMS = _DRIVE + "/items/"
_MAX_FILE = 65536
_MAX_FILES = 64
_INVALID = "OneDrive 返回的设备目录信息无效，已停止同步。"
_CONFLICT = "OneDrive 存在设备目录冲突副本或文件名异常。请先备份并处理冲突，再重新同步。"
_CHANGED = "OneDrive 文件正在变化，请稍后重新同步。"
_TOO_MANY = "OneDrive 中的设备目录文件超过 64 个，已停止同步。"
_OVERSIZE = "OneDrive 中的设备目录文件超过 64 KiB，已停止同步。"
_UNSAFE = "OneDrive 返回了无法验证的链接，已停止同步。"
_LOGIN = "OneDrive 登录已失效，请重新登录个人 Microsoft 账户。"


def _retry_after(value: str, fallback: int) -> float:
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return fallback


def _failure(status, headers):
    # Never include response bodies, signed URLs or request headers in errors.
    if status == 401:
        raise UserSyncError(_LOGIN)
    if status == 403:
        raise UserSyncError("无法访问 OneDrive 应用文件夹。请检查个人账户授权。")
    if status == 507:
        raise UserSyncError("OneDrive 空间不足，请释放空间后重新同步。")
    if status in (404, 409, 412):
        raise UserSyncError(_CHANGED, retryable=True)
    if status in (408, 423, 429) or 500 <= status < 600:
        delay = _retry_after(headers.get("Retry-After", ""), 60 if status == 429 else 0)
        raise UserSyncError("OneDrive 暂时繁忙，请稍后重试。", retryable=True, retry_after=delay)
    raise UserSyncError(_UNSAFE if 300 <= status < 400 else _INVALID)


def _download_host(url: str) -> bool:
    """Only the one preauthenticated redirect from /content is allowed."""
    if not isinstance(url, str) or len(url) > 16384 or re.search(r"[\\\x00-\x20\x7f]", url):
        return False
    try:
        link = urlsplit(url)
    except ValueError:
        return False
    return (link.scheme == "https" and not link.fragment
            and re.fullmatch(r"[A-Za-z0-9.-]+", link.netloc) is not None
            and link.netloc.lower().endswith((".1drv.com", ".files.live.com", ".storage.live.com",
                                              ".onedrive.live.com", ".sharepoint.com")))


def _fetch(session, token, url, *, data=None, match=None, content=False) -> bytes:
    if not url.startswith(_DRIVE + "/"):
        raise UserSyncError(_UNSAFE)
    headers = {"Authorization": "Bearer " + token, "Accept-Encoding": "identity"}
    if data is not None:
        headers["Content-Type"] = "application/octet-stream"
        if match:
            headers["If-Match"] = match
        else:
            headers["If-None-Match"] = "*"
    limit = _MAX_FILE if content else 512 * 1024
    try:
        for attempt in range(2):
            with session.request("PUT" if data is not None else "GET", url, data=data,
                                 headers=headers, timeout=(5, 12), stream=True,
                                 allow_redirects=False) as response:
                if response.status_code == 302 and content and not attempt:
                    url = response.headers.get("Location")
                    if not _download_host(url):
                        raise UserSyncError(_UNSAFE)
                    headers = {"Accept-Encoding": "identity"}  # No bearer token on the CDN.
                    continue
                if response.status_code not in ((200, 201) if data is not None else (200,)):
                    _failure(response.status_code, response.headers)
                body = bytearray()
                for chunk in response.iter_content(16384):
                    if len(body) + len(chunk) > limit:
                        raise UserSyncError(_OVERSIZE if content else _INVALID)
                    body.extend(chunk)
                return bytes(body)
    except (requests.RequestException, OSError, ValueError):
        raise UserSyncError("无法连接 OneDrive，请检查网络后重试。", retryable=True) from None


def _json(body):
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        raise UserSyncError(_INVALID) from None
    if not isinstance(value, dict):
        raise UserSyncError(_INVALID)
    return value


def _id(item):
    value = item.get("id")
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9!_-]{1,256}", value):
        raise UserSyncError(_INVALID)
    return value


@dataclass(frozen=True)
class _File:
    item_id: str
    size: int
    tag: str
    content_tag: str

    @classmethod
    def parse(cls, item):
        size = item.get("size")
        if (not isinstance(item.get("file"), dict) or item.get("remoteItem") is not None
                or item.get("folder") is not None or type(size) is not int or size <= 0):
            raise UserSyncError(_INVALID)
        if size > _MAX_FILE:
            raise UserSyncError(_OVERSIZE)
        tag = item.get("eTag") or item.get("cTag")
        content_tag = item.get("cTag") or tag
        # Never reflect wildcard conditions, newlines or multiple entity tags.
        for value in (tag, content_tag):
            if not isinstance(value, str) or not re.fullmatch(r'"[!#-~]{1,512}"|[a-zA-Z0-9_:!.{}-]{1,512}', value):
                raise UserSyncError(_INVALID)
        return cls(_id(item), size, tag, content_tag)


@dataclass(frozen=True)
class _Namespace:
    prefix: str
    suffix: str

    def matches(self, name: str) -> bool:
        return (name.startswith(self.prefix) and name.endswith(self.suffix)
                and re.fullmatch(r"[0-9a-f]{32}", name[len(self.prefix):-len(self.suffix)]) is not None)

    def conflict(self, name: str) -> bool:
        normalized = name.lower()
        return normalized.startswith(self.prefix) or normalized.endswith(self.suffix)


_VAULT = _Namespace("pv1-", ".pvault")
_ACCOUNT = _Namespace("pva1-", ".pvlist")


def _inventory(session, token, folder, namespace):
    children = _ITEMS + folder + "/children"
    url = children + "?$select=id,name,size,file,eTag,cTag,folder,remoteItem,deleted&$top=100"
    files, ids, visited = {}, set(), set()
    while url:
        if url in visited or len(visited) >= 8:
            raise UserSyncError(_INVALID)
        visited.add(url)
        page = _json(_fetch(session, token, url))
        if not isinstance(page.get("value"), list):
            raise UserSyncError(_INVALID)
        for item in page["value"]:
            if not isinstance(item, dict):
                raise UserSyncError(_INVALID)
            if item.get("deleted") is not None:
                continue
            name = item.get("name")
            if not isinstance(name, str):
                raise UserSyncError(_INVALID)
            if not namespace.matches(name):
                if namespace.conflict(name):
                    raise UserSyncError(_CONFLICT)
                continue
            record = _File.parse(item)
            if name in files or record.item_id in ids:
                raise UserSyncError(_CONFLICT)
            if len(files) >= _MAX_FILES:
                raise UserSyncError(_TOO_MANY)
            files[name] = record
            ids.add(record.item_id)
        url = page.get("@odata.nextLink")
        if url is not None and (not isinstance(url, str) or len(url) > 16384
                                or not url.replace("%21", "!").startswith(children + "?")
                                or re.search(r"[#\\\x00-\x20\x7f]", url)):
            raise UserSyncError(_UNSAFE)
    return files


class GraphStore:
    def __init__(self, access_token: Callable[[], str], *, account: bool = False):
        self._access_token = access_token
        self._namespace = _ACCOUNT if account else _VAULT
        self._folder = None
        self._cache: dict[str, tuple[_File, bytes]] = {}

    def put_mobile(self, record):
        from mobile_pairing import MobileRecord

        if self._namespace != _ACCOUNT or not isinstance(record, MobileRecord):
            raise UserSyncError("手机配对文件只能写入账号目录。")
        # Reuse conditional writes and rename checks, with a separate cache
        # scoped to the single device and the just-verified app folder.
        mobile = GraphStore(self._access_token, account=True)
        mobile._namespace = record
        previous = mobile.read_all().get(record.name)
        if self._folder is None or mobile._folder != self._folder:
            raise UserSyncError(_CHANGED, retryable=True)
        if record.needs_update(previous):
            mobile.put(record.name, record.payload)

    def _token(self):
        try:
            token = self._access_token()
        except UserSyncError:
            raise
        except Exception:
            raise UserSyncError(_LOGIN) from None
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise UserSyncError(_LOGIN)
        return token

    def read_all(self) -> dict[str, bytes]:
        # Resolve the app's folder first, including initial creation by Graph.
        previous, self._folder = self._folder, None
        token = self._token()
        with requests.Session() as session:
            session.trust_env = False  # Prevent implicit .netrc credentials on CDN requests.
            root = _json(_fetch(session, token, _DRIVE + "/special/approot?$select=id,folder"))
            if not isinstance(root.get("folder"), dict) or root.get("remoteItem") is not None:
                raise UserSyncError(_INVALID)
            folder = _id(root)
            files = _inventory(session, token, folder, self._namespace)
            records = {}
            for name, meta in files.items():
                cached = self._cache.get(name) if previous == folder else None
                if (cached and cached[0].item_id == meta.item_id and cached[0].size == meta.size
                        and cached[0].content_tag == meta.content_tag):
                    data = cached[1]
                else:
                    data = _fetch(session, token, _ITEMS + meta.item_id + "/content", content=True)
                    if len(data) != meta.size:
                        raise UserSyncError(_CHANGED, retryable=True)
                records[name] = meta, data
        self._folder, self._cache = folder, records
        return {name: data for name, (_, data) in records.items()}

    def put(self, name: str, data: bytes) -> None:
        if not isinstance(name, str) or not self._namespace.matches(name) or not isinstance(data, bytes) or not data:
            raise UserSyncError("设备目录文件名或内容格式无效。")
        if len(data) > _MAX_FILE:
            raise UserSyncError(_OVERSIZE)
        if self._folder is None:
            self.read_all()
            if name in self._cache and self._cache[name][1] != data:
                self._folder = None
                raise UserSyncError(_CHANGED, retryable=True)
        existing = self._cache.get(name)
        if existing:
            meta, current = existing
            if current == data:
                return
            url = _ITEMS + meta.item_id + "/content"
            match = meta.tag
        else:
            if len(self._cache) >= _MAX_FILES:
                raise UserSyncError(_TOO_MANY)
            url = f"{_ITEMS}{self._folder}:/{name}:/content?@microsoft.graph.conflictBehavior=fail"
            match = None
        token = self._token()
        with requests.Session() as session:
            session.trust_env = False
            if existing:
                # A driveItem ID survives renames and moves. Check the current
                # parent, filename and version before sending bytes as well as
                # asking Graph to enforce the condition on the PUT itself.
                check = _ITEMS + meta.item_id + "?$select=id,name,parentReference,eTag,cTag,size,file"
                live = _json(_fetch(session, token, check))
                parent = live.get("parentReference")
                if (not isinstance(parent, dict) or parent.get("id") != self._folder
                        or live.get("name") != name or _File.parse(live) != meta):
                    raise UserSyncError(_CHANGED, retryable=True)
            saved = _json(_fetch(session, token, url, data=data, match=match))
            updated = _File.parse(saved)
            if (saved.get("name") != name or updated.size != len(data)
                    or existing and updated.item_id != existing[0].item_id):
                raise UserSyncError(_CONFLICT)
            self._cache[name] = updated, data
