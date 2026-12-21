"""Runtime-only grants for explicitly enabled Microsoft account connections."""
import threading
import time

from cloud_errors import UserSyncError


class Grants:
    """Server checks only public keys, held until use, expiry or local revocation."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = {}
        self._active = set()
        self._epoch = None

    def __deepcopy__(self, memo):
        # AppConfig is copied for editing. Runtime fields are never serialized.
        return self

    def reset(self, epoch=None):
        with self._lock:
            self._epoch = epoch
            self._pending.clear()
            self._active.clear()

    def issue(self, epoch, public):
        with self._lock:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if v > now}
            if not epoch or epoch != self._epoch or len(self._pending) >= 12:
                raise UserSyncError("本机同账号连接已暂停，请稍后重试。")
            self._pending[public] = now + 90

    def valid(self, key):
        with self._lock:
            return self._pending.get(key, 0) > time.monotonic()

    def consume(self, key):
        with self._lock:
            if self._pending.pop(key, 0) <= time.monotonic():
                return False
            self._active.add(key)
            return True

    def active(self, key):
        with self._lock:
            return key in self._active

    def release(self, key):
        with self._lock:
            self._active.discard(key)
            self._pending.pop(key, None)


class LiveAccount:
    """Independent MSAL session per worker. A cached address book never grants access."""

    def __init__(self, service, target, epoch=""):
        from cloud_sync import LocalProfile, SyncService

        self.target = target
        self.service = SyncService(service.did, LocalProfile(service.local.path))
        self.service.load()
        data = self.service._data
        if (not data or data["mode"] != "account_graph" or not data.get("identity")
                or (self.service.state.access_epoch != epoch and target == service.did)
                or target not in self.service.state.items or not service._data
                or data["writer"] != service._data["writer"]):
            raise UserSyncError("请先使用同一微软账号登录并刷新设备列表。")
        self.store, self.login = self.service._open(data)

    def current(self):
        local = self.service.local.read()
        if not local or any(local.get(k) != self.service._data.get(k) for k in (
                "writer", "mode", "identity", "location", "access_host", "access_epoch", "access_folder", "access_file")):
            raise UserSyncError("微软账号或同账号授权已变化，请刷新设备列表。")

    def check(self):
        from cloud_directory import account_merge, devices
        self.current()
        data = self.service._data
        files = self.store.read_all()
        if (not set(data["sources"]).issubset(files) or self.login.home_id != data["identity"]
                or self.target not in devices(account_merge(files))
                or self.target == self.service.did and self.store._folder != data["access_folder"]):
            raise UserSyncError("无法核实本机与目标设备的账号目录，请刷新列表。")
        self.current()

    def mailbox(self, folder):
        from account_mailbox import Mailbox
        box = Mailbox(self.login.token, self.target, folder)
        box.app_id = self.service._data["location"]
        return box


def connect(service, did, cancel):
    from account_access import request
    if did == service.did:
        raise UserSyncError("不能连接本机。")
    account = LiveAccount(service, did)
    account.check()
    result = request(account.mailbox(account.store._folder), did, cancel)
    account.current()
    return result


class Monitor:
    """One conditional metadata poll per interval, only while opted in and serving."""

    def __init__(self, app):
        self.app = app
        self.grants = app.config.account_grants = Grants()
        self.epoch = ""
        self.warning = ""
        self.stop = threading.Event()

    def update(self, service=None):
        epoch = service.state.access_epoch if service else ""
        if epoch == self.epoch:
            return
        self.stop.set()
        self.epoch, self.warning = epoch, ""
        self.grants.reset(epoch)
        if epoch:
            self.stop = threading.Event()
            threading.Thread(target=self._run, args=(service, epoch, self.stop),
                             name="Account-Access", daemon=True).start()

    def _run(self, service, epoch, stop):
        import requests
        with requests.Session() as pool:
            pool.trust_env = False
            self._poll(service, epoch, stop, pool)

    def _poll(self, service, epoch, stop, pool):
        from account_access import respond

        session = None
        tag = ""
        delay = 0
        while not stop.wait(delay):
            delay = 8
            host = getattr(self.app, "host", None)
            if not host or not host.running:
                continue
            try:
                if session is None:
                    session = LiveAccount(service, service.did, epoch)
                    box = session.mailbox(session.service._data["access_folder"])
                    box.file_id = session.service._data["access_file"]
                    box.pool = pool
                session.current()
                item = box.read(tag)
                if item and not stop.is_set():
                    def check():
                        session.check()
                        if stop.is_set() or not host.running or not host.server:
                            raise UserSyncError("被控服务未运行。")
                    tag = respond(box, item, epoch, self.app.config, self.grants, check)
                if not stop.is_set():
                    self.warning = ""
            except Exception as error:
                if stop.is_set():
                    return
                session = None
                safe = isinstance(error, UserSyncError)
                self.warning = str(error) if safe else "无法检查同账号请求，请刷新微软登录。"
                delay = max(15, min(86400, error.retry_after)) if safe else 30
