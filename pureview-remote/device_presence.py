"""Display-only availability hints. Never use a marker for access or discovery."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import threading
import time

import requests

from cloud_errors import UserSyncError
from cloud_sync import ACCOUNT_MODES, LocalProfile, SyncService
from device_history import device_id
import onedrive_folder as folder
import onedrive_graph as graph


_INTERVAL = 60
_EXPIRE = 150
_DATA = re.compile(rb"PV1\|(1|00)\|([0-9]{10})")
_FIELDS = "id,name,parentReference,size,file,eTag,folder,deleted,remoteItem,lastModifiedDateTime"


def _name(did):
    if not did or device_id(did) != did or did.startswith("PV"):
        raise ValueError
    return f"pvonline1-{did}.pvstatus"


def _encode(running):
    value = "1" if running else "00"
    data = f"PV1|{value}|{int(time.time())}".encode("ascii")
    if not _DATA.fullmatch(data):
        raise ValueError
    return data


def _decode(data):
    match = _DATA.fullmatch(data)
    if match and int(match[2]) >= 1_000_000_000:
        return match[1] == b"1", int(match[2])


def _status(marker, now):
    if marker is None or marker[1] > now + 60:
        return "unknown"
    return "online" if marker[0] and now - marker[1] <= _EXPIRE else "offline"


class _Folder:
    """Separate file inventory. Reuse registered-root and atomic replacement checks."""

    def __init__(self, store, did, sources):
        self.store = store
        self.name = _name(did)
        self.sources = tuple(sources)

    def _check_sources(self):
        # Signing a different user into OneDrive can reuse the same local path.
        # The existing account list must still be there. No hydration required.
        for name in self.sources:
            if not folder._ACCOUNT_RECORD.fullmatch(name):
                raise ValueError
            folder._record_info(self.store._folder / name)

    def scan(self, names):
        store = self.store
        # Never restore a missing account directory from the presence worker.
        self.original = folder._directory(store._folder)
        self._check_sources()
        choices = "|".join(re.escape(name) for name in names)
        store._record = re.compile(choices)
        store._copy = re.compile(choices, re.IGNORECASE | re.ASCII)
        self.records = store.read_all()
        return {names[name]: _decode(data) for name, data in self.records.items()}

    def put(self, name, running, current):
        if name != self.name or name in self.records and not _decode(self.records[name]):
            return False
        self.store._verify_folder(self.original)
        self._check_sources()
        if current():
            data = _encode(running)
            self.store.put(name, data)
            self.records[name] = data
            return True
        return False


def _metadata(item, name, parent):
    reference = item.get("parentReference")
    if (item.get("name") != name or not isinstance(reference, dict) or reference.get("id") != parent
            or item.get("deleted") is not None or item.get("size") not in (16, 17)
            or not item.get("eTag")):
        raise UserSyncError(graph._INVALID)
    # PUT responses sometimes include cTag even when the requested listing
    # and GET fields do not. Compare only the actual eTag used by If-Match.
    return graph._File.parse(dict(item, cTag=None))


class _Graph:
    """One paginated metadata scan, independent of the number of peers."""

    def __init__(self, store, did):
        self.token = store._token()
        self.name = _name(did)
        self.writable = False
        self.verified = None

    def scan(self, names):
        self.writable = False
        self.files = {}
        with requests.Session() as session:
            session.trust_env = False
            root = graph._json(graph._fetch(session, self.token, graph._DRIVE +
                                           "/special/approot?$select=id,folder,remoteItem,deleted"))
            if (not isinstance(root.get("folder"), dict) or root.get("remoteItem") is not None
                    or root.get("deleted") is not None):
                raise UserSyncError(graph._INVALID)
            self.parent = graph._id(root)
            children = graph._ITEMS + self.parent + "/children"
            url = f"{children}?$select={_FIELDS}&$top=100"
            visited, ids, result = set(), set(), {}
            folded = {name.casefold(): name for name in names}
            while url:
                if url in visited or len(visited) >= 8:
                    raise UserSyncError(graph._PAGE_LINK)
                visited.add(url)
                page = graph._json(graph._fetch(session, self.token, url))
                if not isinstance(page.get("value"), list):
                    raise UserSyncError(graph._INVALID)
                for item in page["value"]:
                    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                        raise UserSyncError(graph._INVALID)
                    name = folded.get(item["name"].casefold())
                    if not name or item.get("deleted") is not None:
                        continue
                    if name in self.files:
                        raise UserSyncError(graph._CONFLICT)
                    # Reserve even malformed entries so a later write cannot
                    # replace unrelated data occupying this device's filename.
                    self.files[name] = None
                    try:
                        meta = _metadata(item, name, self.parent)
                        modified = datetime.fromisoformat(item["lastModifiedDateTime"].replace("Z", "+00:00"))
                        if not modified.tzinfo:
                            continue
                        stamp = int(modified.timestamp())
                        if not 1_000_000_000 <= stamp < 10_000_000_000:
                            continue
                    except (UserSyncError, ValueError, AttributeError, KeyError, OverflowError, OSError):
                        continue
                    if meta.item_id in ids:
                        raise UserSyncError(graph._CONFLICT)
                    ids.add(meta.item_id)
                    self.files[name] = meta
                    result[names[name]] = meta.size == 16, stamp
                url = page.get("@odata.nextLink")
                if url is not None and (not graph._safe_url(url) or
                                        not url.replace("%21", "!").startswith(children + "?")):
                    raise UserSyncError(graph._PAGE_LINK)
            self.writable = self.name in names
            return result

    def _receipt(self, session, item, name, meta, data):
        # Some personal drives return only a subset of the driveItem fields.
        # Resolve an incomplete receipt by its ID, never by path or another PUT.
        item_id = graph._id(item)
        parent, tag = item.get("parentReference"), item.get("eTag")
        if ((meta and meta.item_id != item_id)
                or item.get("name") not in (None, name)
                or item.get("size") is not None and (type(item["size"]) is not int or item["size"] != len(data))
                or parent is not None and (not isinstance(parent, dict) or parent.get("id") not in (None, self.parent))
                or item.get("file") is not None and not isinstance(item["file"], dict)
                or any(item.get(field) is not None for field in ("folder", "deleted", "remoteItem"))):
            raise UserSyncError(graph._INVALID)
        if (not parent or not parent.get("id")
                or any(item.get(key) is None for key in ("name", "file", "size", "eTag"))):
            url = graph._ITEMS + item_id
            live = graph._json(graph._fetch(session, self.token, url + "?$select=" + _FIELDS))
            receipt = _metadata(live, name, self.parent)
            if (receipt.item_id != item_id or receipt.size != len(data)
                    or tag is not None and receipt.tag != tag
                    or graph._fetch(session, self.token, url + "/content", content=True) != data):
                raise UserSyncError(graph._INVALID)
            return receipt
        return _metadata(item, name, self.parent)

    def put(self, name, running, current):
        if name != self.name or not self.writable:
            return False
        meta = self.files.get(name)
        with requests.Session() as session:
            session.trust_env = False
            if meta:
                base = graph._ITEMS + meta.item_id
                url, match = base + "/content", meta.tag
                if self.verified != (self.parent, meta):
                    body = graph._fetch(session, self.token, url, content=True)
                    if len(body) != meta.size or not _decode(body):
                        return False
                # Item IDs survive renames and moves. Check again immediately
                # before the conditional write, including on a final sign-out.
                live = graph._json(graph._fetch(session, self.token, base + "?$select=" + _FIELDS))
                if _metadata(live, name, self.parent) != meta:
                    return False
            elif name in self.files:
                return False
            else:
                url = f"{graph._ITEMS}{self.parent}:/{name}:/content?@microsoft.graph.conflictBehavior=fail"
                match = None
            if not current():
                return False
            data = _encode(running)
            item = graph._json(graph._fetch(session, self.token, url, data=data, match=match))
            receipt = self._receipt(session, item, name, meta, data)
            self.files[name] = receipt
            self.verified = self.parent, receipt
            return True


@dataclass(frozen=True, repr=False)
class _Account:
    path: Path
    did: str
    mode: str
    writer: str
    location: str
    identity: str

    @classmethod
    def select(cls, service):
        if service is None or service.state.mode not in ACCOUNT_MODES:
            return None
        data = service._data
        if (not data or data["mode"] != service.state.mode or not service.local.path
                or data["mode"] == "account_graph" and not service.graph_login):
            return None
        return cls(service.local.path, service.did, data["mode"], data["writer"],
                   data["location"], data.get("identity", ""))

    def load(self):
        service = SyncService(self.did, LocalProfile(self.path))
        service.load()
        if self.select(service) != self:
            raise UserSyncError("账号已变化。")
        return service


class Presence:
    """One serialized worker per launcher. Tk reads a small in-memory snapshot."""

    def __init__(self):
        self._wake = threading.Condition()
        self._request = None
        self._worker = None
        self._markers = {}
        self._read_at = 0.
        self._retry_at = 0.

    def update(self, service=None, running=False, *, refresh=False):
        account = _Account.select(service)
        request = (account, bool(running), frozenset(service.state.items)) if account else None
        with self._wake:
            if not request or not self._request or self._request[0] != account:
                self._markers = {}
            else:
                self._markers = {did: mark for did, mark in self._markers.items() if did in request[2]}
            if self._request != request or refresh:
                self._request = request
                if request and self._worker is None:
                    self._worker = threading.Thread(target=self._loop, name="DevicePresence", daemon=True)
                    self._worker.start()
                self._wake.notify()
        return account is not None

    def status(self, did):
        with self._wake:
            if not self._request or did not in self._request[2]:
                return "unknown"
            if did == self._request[0].did:
                return "online" if self._request[1] else "offline"
            state = _status(self._markers.get(did), int(time.time()))
            if state == "online" and time.monotonic() - self._read_at > _EXPIRE:
                return "offline"
            return state

    def host_changed(self, running):
        """A directory task may be busy, so leave its mutable profile alone."""
        with self._wake:
            if self._request and self._request[1] != running:
                self._request = self._request[0], running, self._request[2]
                self._wake.notify()

    def _loop(self):
        active = channel = last_request = cached = None
        due = publish_at = 0.
        while True:
            with self._wake:
                request = self._request
                now = time.monotonic()
                if request is None and active is None:
                    self._worker = None
                    return
                delay = max(self._retry_at, due if request is last_request else 0) - now
                if request and delay > 0:
                    self._wake.wait(min(delay, _INTERVAL))
                    continue
                last_request = request
            started = time.monotonic()
            due = started + _INTERVAL
            try:
                if active and (not request or active != request[0] or active.did not in request[2]):
                    # A final conditional write uses only the previously checked
                    # file and session. Never prompt, reauthenticate or recreate.
                    old, active, previous, channel = active, None, channel, None
                    publish_at = 0.
                    if started >= self._retry_at:
                        previous.put(_name(old.did), False, lambda: True)
                if request is None:
                    continue
                account, running, items = request
                service = account.load()
                names = {_name(did): did for did in items.intersection(service.state.items)}
                login = account, service._data.get("cache")
                if cached != login:
                    store, _ = service._open(service._data)
                    cached = login
                backend = (_Graph(store, account.did) if account.mode == "account_graph"
                           else _Folder(store, account.did, service._data["sources"]))
                markers = backend.scan(names)
                if self._request is not request:
                    continue
                if account.did in names.values() and (running and started >= publish_at or not running and active):
                    if isinstance(backend, _Graph) and channel:
                        backend.verified = channel.verified

                    def current():
                        return self._request is request and account.did in account.load().state.items

                    if backend.put(_name(account.did), running, current):
                        active, channel = (account, backend) if running else (None, None)
                        publish_at = started + _INTERVAL if running else 0.
                # Manual reads should not push the next heartbeat into the future.
                if running and publish_at > started:
                    due = min(due, publish_at)
            except Exception as error:
                cached = None
                markers = {}
                if isinstance(error, UserSyncError):
                    self._retry_at = time.monotonic() + max(error.retry_after, 0.)
            with self._wake:
                if request is self._request:
                    now = int(time.time())
                    self._read_at = time.monotonic()
                    self._markers = {did: mark for did, mark in markers.items() if _status(mark, now) != "unknown"}
