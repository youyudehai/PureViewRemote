"""Runtime grants bound to one running server and a verified personal Microsoft login."""
from dataclasses import dataclass, field
import secrets
import threading
import time

import requests

from cloud_errors import UserSyncError


class Grants:
    """One-use grants and separate account-bound, revocable public keys.

    Keep the hot packet path memory-only. Registry work runs separately from
    the session lock, so DPAPI and file writes cannot block input or logout.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._io = threading.Lock()
        self._registry = None
        self._clear(None)

    def _clear(self, epoch):
        self._epoch = epoch
        self._pending = {}
        # Bind each live session to its own response hash. A late close must
        # not tear down a new session with the same trusted public key.
        self._active = {}
        self._trusted = set()
        self._scope = None
        self._check = None
        self._generation = object()

    def __deepcopy__(self, memo):
        # AppConfig is copied for editing. Runtime fields are never serialized.
        return self

    def reset(self, epoch=None, *, service=None):
        with self._lock:
            self._clear(epoch)
            if service is not None:
                self._registry = self._profile(service)

    @staticmethod
    def _profile(service):
        from host_trust import Registry
        login = service.graph_login
        return Registry(service.local.path, login) if login and service.local.path else None

    def current(self, epoch):
        with self._lock:
            return self._epoch == epoch

    def revoke(self, epoch):
        # A worker finishing after a restart must not clear the new server's grants.
        with self._lock:
            if self._epoch == epoch:
                self._clear(None)

    def publish(self, epoch, folder, marker, mesh, check):
        """Only the live monitor may activate a registry after Graph verification."""
        with self._io:
            with self._lock:
                registry = self._registry
                if not registry or epoch != self._epoch:
                    return
            scope = registry.scope(folder, marker, mesh)
            try:
                devices = set(registry.read(scope))
            except UserSyncError:
                # A damaged trust file must never disable a normal cloud login.
                devices, check = set(), None
            with self._lock:
                if self._epoch != epoch:
                    return
                if self._trusted - devices:
                    self._generation = object()
                for key, (_, enrolled) in list(self._active.items()):
                    if enrolled and enrolled not in devices:
                        self._active.pop(key)
                self._scope, self._check, self._trusted = scope, check, devices

    def pause(self, epoch):
        with self._lock:
            if epoch == self._epoch:
                self._check = None
                self._generation = object()

    def list_trusted(self):
        with self._lock:
            registry, scope = self._registry, self._scope
        if not registry:
            return []
        try:
            return list(registry.read(scope).values())
        except UserSyncError:
            return []

    def trusted_count(self):
        with self._lock:
            return len(self._trusted)

    def revoke_trusted(self, key):
        if not key:
            return False
        with self._io:
            with self._lock:
                registry = self._registry
            if registry is None:
                return False
            removed = registry.remove(key)
            with self._lock:
                if self._registry is registry:
                    self._generation = object()
                    self._trusted.discard(key)
                    for public, (_, enrolled) in list(self._active.items()):
                        if enrolled == key:
                            self._active.pop(public)
            return removed

    def clear_trusted(self, service=None):
        """Call on logout and host removal. Pausing a server only resets leases."""
        with self._io:
            registry = self._profile(service) if service is not None else self._registry
            if not registry:
                return
            with self._lock:
                if self._registry and self._registry.owner == registry.owner:
                    self._clear(None)
                    self._registry = None
            registry.remove()

    def issue(self, epoch, public):
        with self._lock:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if v > now}
            if (not epoch or epoch != self._epoch or len(self._pending) >= 12
                    or public in self._trusted or public in self._active):
                raise UserSyncError("本机同账号连接已暂停，请稍后重试。")
            self._pending[public] = now + 90

    def _authority(self, key):
        if key not in self._active:
            if self._pending.get(key, 0) > time.monotonic():
                return self._epoch
            if self._check and key in self._trusted and all(v[1] != key for v in self._active.values()):
                return self._generation
        return None

    def authority(self, key):
        with self._lock:
            return self._authority(key)

    def valid(self, key):
        return self.authority(key) is not None

    def occupies(self, trusted_key, public, session):
        """A first login holds a one-use public key and a distinct enrollment."""
        with self._lock:
            return (trusted_key in self._trusted
                    and self._active.get(public) == (session, trusted_key))

    def unknown(self, key):
        """A client may discard its key only after a definitive registry miss."""
        with self._lock:
            return (self._check is not None and key not in self._trusted
                    and key not in self._pending and key not in self._active)

    def consume(self, key, session=None, authority=None):
        with self._lock:
            current = self._authority(key)
            if current is None or authority is not None and authority is not current:
                return False
            if self._pending.pop(key, None) is not None:
                self._active[key] = (session, "")
            else:
                self._active[key] = (session, key)
            return True

    def resuming(self, key, session):
        with self._lock:
            return self._active.get(key) == (session, key)

    def active(self, key, session=None):
        with self._lock:
            return key in self._active and (session is None or self._active[key][0] == session)

    def release(self, key, session=None):
        with self._lock:
            if session is None or key in self._active and self._active[key][0] == session:
                self._active.pop(key, None)
                self._pending.pop(key, None)

    def confirm(self, did, key, session, msg, name):
        """Confirm a resume or enroll a separate key. Never persist a cloud seed."""
        from host_trust import enrollment_key
        with self._io:
            with self._lock:
                lease = self._active.get(key)
                if not lease or lease[0] != session:
                    return False
                scope, check, registry = self._scope, self._check, self._registry
            resume = bool(lease[1])
            candidate = key if resume else enrollment_key(did, key, msg)
            if not candidate:
                return False
            confirmed = False
            try:
                if not check or not registry or not scope:
                    return False
                check()
                if resume:
                    confirmed = key in registry.read(scope)
                    return confirmed
                with self._lock:
                    if (self._active.get(key) != lease or candidate in self._active
                            or candidate in self._pending or candidate in self._trusted):
                        return False
                if not registry.enroll(scope, candidate, name):
                    return False
                with self._lock:
                    if self._active.get(key) == lease:
                        self._active[key] = (session, candidate)
                        self._trusted.add(candidate)
                        return True
                registry.remove(candidate)
                return False
            except (UserSyncError, OSError):
                return False
            finally:
                if resume and not confirmed:
                    self.release(key, session)


class _Changed(UserSyncError):
    """The local login or its device membership is no longer valid."""


class _AccountPool(requests.Session):
    """Keep TLS connections local to one worker and check cancellation on every hop."""

    def __init__(self, checkpoint):
        super().__init__()
        self.trust_env = False
        self.checkpoint = checkpoint

    def request(self, method, url, **kwargs):
        self.checkpoint(method)
        # Do not carry Graph/CDN cookies between requests or accounts.
        self.cookies.clear()
        return super().request(method, url, **kwargs)


class LiveAccount:
    """Independent MSAL session per worker. A cached address book never grants access."""

    def __init__(self, service, target):
        from cloud_sync import LocalProfile, SyncService

        self.target = target
        self.service = SyncService(service.did, LocalProfile(service.local.path))
        self.service.load()
        if (not self.service.graph_login or self.service.graph_login != service.graph_login
                or target not in self.service.state.items):
            raise _Changed("请先使用同一微软账号登录并刷新设备列表。")
        self.store, self.login = self.service._open(self.service._data)
        source, login = service._store, service._login
        if (login is not None and login.home_id == self.login.home_id
                and self.service.graph_login == service.graph_login):
            # The fresh directory inventory must match every version before
            # bytes from the same account's UI refresh can be used.
            self.store.copy_account_cache(source)
        self.folder = ""

    def current(self):
        from cloud_directory import devices
        local = self.service.local.read()
        if (not local or any(local.get(k) != self.service._data.get(k) for k in (
                "writer", "mode", "identity", "location")) or not local.get("cache")
                or self.target not in devices(local["records"])):
            raise _Changed("微软账号或设备已变化，请刷新设备列表。")
        return local

    def check(self, pool=None):
        from cloud_directory import account_merge, devices
        self.current()
        root = {}
        files = self.store.read_all(pool=pool, on_root=root.update)
        data = self.current()
        if (not set(data["sources"]).issubset(files) or self.login.home_id != data["identity"]
                or self.target not in devices(account_merge(files)) or not self.store._folder
                or self.folder and self.store._folder != self.folder):
            raise _Changed("无法核实本机与目标设备的账号目录，请刷新列表。")
        self.folder = self.store._folder
        return root or None

    def mailbox(self):
        from account_mailbox import Mailbox
        return Mailbox(self.login.token, self.target, self.folder)


def connect(service, did, cancel, progress=None):
    from account_access import request
    if did == service.did:
        raise UserSyncError("不能连接本机。")
    if cancel.is_set():
        raise UserSyncError("已取消同账号连接。")
    if progress is not None:
        progress("directory")
    account = LiveAccount(service, did)

    def checkpoint(method=None):
        if cancel.is_set():
            raise UserSyncError("已取消同账号连接。")
        if service.graph_login != account.service.graph_login or did not in service.state.items:
            raise _Changed("微软账号或设备已变化，请刷新设备列表。")
        if method == "PUT":
            account.current()

    with _AccountPool(checkpoint) as pool:
        checkpoint()
        root = account.check(pool)
        checkpoint()
        box = account.mailbox()
        box.pool = pool
        result = request(box, did, cancel, progress, root=root)
        account.current()
        checkpoint()
        return result


@dataclass(repr=False)
class _Run:
    """Never persist an epoch, file ID, or the association with this server."""
    login: tuple
    server: object
    epoch: str = field(default_factory=lambda: secrets.token_hex(16))
    stop: threading.Event = field(default_factory=threading.Event)
    folder: str = ""
    file_id: str = ""
    tag: str = ""
    ready: bool = False
    warning: str = ""


class Monitor:
    """Check the app folder off Tk while a signed-in host is serving."""

    def __init__(self, app):
        self.app = app
        self.grants = app.config.account_grants = Grants()
        self._run = None

    @property
    def epoch(self):
        return self._run.epoch if self._run else ""

    @property
    def warning(self):
        return self._run.warning if self._run else ""

    @property
    def ready(self):
        return bool(self._run and self._run.ready)

    def update(self, service=None):
        """Called by the UI on sync and host state changes. No disk or network I/O."""
        host = getattr(self.app, "host", None)
        server = host.server if host and host.running else None
        login = (service.graph_login if server and service and service.did == self.app.config.device_id
                 and service.did in service.state.items else None)
        old = self._run
        if old:
            if old.server is server and old.login == login and self.grants.current(old.epoch):
                return
            old.stop.set()
        run = self._run = _Run(login, server) if login else None
        self.grants.reset(self.epoch, service=service)
        if run:
            threading.Thread(target=self._worker, args=(service, run),
                             name="Account-Access", daemon=True).start()

    def _worker(self, service, run):
        with _AccountPool(lambda _: self._ensure_current(service, run)) as pool:
            self._poll(service, run, pool)

    def _ensure_current(self, service, run):
        host = self.app.host
        if (run.stop.is_set() or not self.grants.current(run.epoch)
                or not host.running or host.server is not run.server
                or service.graph_login != run.login or service.did != self.app.config.device_id
                or service.did not in service.state.items):
            raise _Changed("被控服务或微软登录已变化。")

    def _check_host(self, run):
        from mobile_pairing import MobileRecord
        cfg = self.app.config
        if not cfg.easytier.no_tun or cfg.port >= 65535 or not cfg.pin:
            raise UserSyncError("同账号连接需要默认免网卡组网和可用的相邻视频端口。")
        MobileRecord.from_host(cfg, running=run.server.easytier.is_running)

    def _open(self, service, run, pool):
        from account_access import parse

        self._check_host(run)
        session = LiveAccount(service, service.did)
        root = session.check(pool)
        if run.folder and session.folder != run.folder:
            raise _Changed("OneDrive 应用目录已变化，请刷新设备列表。")
        box = session.mailbox()
        box.pool = pool
        if run.file_id:
            box.file_id = run.file_id
        if root is None:
            box.verify_root()
        else:
            box.verify_root(root)
        self._ensure_current(service, run)
        if not run.file_id:
            # Never process a request left by a previous server. A new epoch
            # replaces only a recognized marker in the verified v2 namespace.
            text, tag = box.read()
            if (text, tag) != ("", ""):
                parse(text)
                if not tag:
                    raise UserSyncError("无法核对 OneDrive 连接记录，请刷新后重试。")
            session.current()
            self._ensure_current(service, run)
            saved = box.write("open|" + run.epoch, tag)
            if not saved or saved == tag or not box.file_id:
                raise UserSyncError("无法确认同账号连接服务已就绪，请稍后重试。")
            run.folder, run.file_id, run.tag = session.folder, box.file_id, saved
        return session, box

    def _poll(self, service, run, pool):
        from account_access import respond

        session = None
        delay = 0
        checked = 0
        while not run.stop.wait(delay):
            try:
                self._ensure_current(service, run)
                if session is None:
                    session, box = self._open(service, run, pool)
                    checked = time.monotonic()
                elif self.grants.trusted_count() and time.monotonic() - checked >= 120:
                    # Refresh membership in the background, not on a reconnect.
                    root = session.check(pool)
                    if root is None:
                        box.verify_root()
                    else:
                        box.verify_root(root)
                    checked = time.monotonic()
                session.current()
                item = box.read(run.tag)

                def check(live=session):
                    live.current()
                    self._check_host(run)
                    self._ensure_current(service, run)

                if item:
                    run.tag = respond(box, item, run.epoch, self.app.config, self.grants, check,
                                      directory=lambda: session.check(pool))
                self._ensure_current(service, run)
                self.grants.publish(run.epoch, run.folder, run.file_id,
                                    self.app.config.easytier.network_secret, check)
                run.ready, run.warning = True, ""
                # A sleeping host delays every controller, including phones.
                # One conditional GET at a time, at most 30 idle polls/minute.
                delay = 2
            except _Changed as error:
                self.grants.revoke(run.epoch)
                run.ready, run.warning = False, str(error)
                return
            except Exception as error:
                # Keep the pinned identity and version across transient failures.
                # Reopen the MSAL session from the latest local cache before retry.
                self.grants.pause(run.epoch)
                session = None
                safe = isinstance(error, UserSyncError)
                run.ready = False
                run.warning = str(error) if safe else "无法检查同账号请求，请刷新微软登录。"
                delay = max(10, min(86400, error.retry_after)) if safe else 30
