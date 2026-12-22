"""One idle EasyTier route for a foreground Windows launcher.

Only a local, already enrolled device is eligible. Nothing from presence
markers is used for addressing or authorization. A click still runs the normal
vault lookup and the host must verify a new signed challenge.
"""
import logging
from queue import Empty, SimpleQueue
import threading
import time

import account_quick
from client_tunnel import EasyTierClientTunnel, _probe_udp_hello
from network_info import get_physical_lan_ip


_IDLE_SECONDS = 120
_CHECK_INTERVAL = 15
log = logging.getLogger("pureview.preconnect")


class PreparedTunnel(EasyTierClientTunnel):
    """Reuse the normal tunnel worker and cleanup, park it at the UDP HELLO."""

    def __init__(self, attempt, peers, dual_stack):
        conn = attempt.connection
        if not attempt.resume or not attempt.login:
            raise ValueError("需要本机已信任的设备")
        super().__init__(conn.did, "", peers=peers, dual_stack=dual_stack,
                         remote_port=conn.port, account_mesh=conn.mesh,
                         account_seed=conn.seed, account_resume=True)
        # Never retain the signing key during idle time.
        self._account_seed = None
        self.login = attempt.login
        self.ready = False
        self.expired = False
        self.changed_network = False
        self._handoff = threading.Lock()
        self._wake = threading.Event()
        self._claimed = False
        self._closed = False

    def claim(self, client, login, status):
        """Tk hands the worker a freshly validated click. Never wait on I/O."""
        with self._handoff:
            if (self._closed or self._claimed or self._stop_evt.is_set()
                    or login != self.login or not client._account_resume or not client._account_seed
                    or self._account_mesh != client._account_mesh
                    or self.device_id != client.device_id or self.remote_port != client.remote_port
                    or self.remote_ip != client.remote_ip or self.dual_stack != client.dual_stack
                    or self.peers != client.peers):
                return False
            self._account_seed, self._account_started = client._account_seed, client._account_started
            self._clicked = time.monotonic()
            self.resolution_mode = client.resolution_mode
            self.resolution_override = client.resolution_override
            self.use_tls = client.use_tls
            self._callback = status
            self._claimed = True
            self._wake.set()
            return True

    def cancel(self):
        super().cancel()
        self._wake.set()

    def _mesh_ready(self, auto_open, deadline):
        if auto_open:
            return super()._mesh_ready(True, deadline)
        # No viewer, route CLI polling, active session or authentication.
        self.ready = True

    def _live(self, phys_ip):
        try:
            self.changed_network = get_physical_lan_ip() != phys_ip
            return (not self.changed_network and self._proc.poll() is None
                    and _probe_udp_hello(self.connect_host, self.local_udp_port, 0.4))
        except OSError:
            return False

    def _run(self, auto_open_window):
        try:
            phys_ip = get_physical_lan_ip()
            self._join_mesh(False)
            end = time.monotonic() + _IDLE_SECONDS
            while self.ready and not self._stop_evt.is_set():
                remaining = end - time.monotonic()
                if remaining <= 0:
                    self.expired = True
                    self.ready = False
                    break
                if self._wake.wait(min(remaining, _CHECK_INTERVAL)):
                    break
                self.ready = self._live(phys_ip)
        except Exception as exc:
            log.debug("Idle route could not be prepared (%s)", type(exc).__name__)
            self.ready = False

        # Atomic with claim even when the click arrives during a failed probe.
        with self._handoff:
            self._closed = True
            if not self._claimed or self._stop_evt.is_set():
                return
            self.on_status = self._callback

        if self.ready:
            self._prepare_resume()
            if self._live(phys_ip):
                super()._mesh_ready(True, time.monotonic() + 2.0)
                return
        elif time.monotonic() - self._clicked >= 5:
            # A click during a long failed join must not wait for two budgets.
            self._emit("account_unreachable", "快连未能找到被控电脑，请检查网络或通过 OneDrive 重新验证。")
            return
        # A stale route is not an authentication failure. Retry once with a
        # fresh normal mesh; never repeat after a viewer has received keys.
        if self._relays is not None:
            self._relays.close()
            self._relays = None
        self._terminate(self._proc)
        self._proc = None
        if not self._stop_evt.is_set():
            super()._run(True)


def _lookup(queue, service, login, peers, dual_stack):
    try:
        attempt = account_quick.recent(service, login)
        queue.put(PreparedTunnel(attempt, peers, dual_stack) if attempt else None)
    except Exception as exc:
        log.debug("Preconnect unavailable (%s)", type(exc).__name__)
        queue.put(None)


class Preconnect:
    """Tk-owned, using the existing presence timer. No permanent extra timer."""

    def __init__(self, app):
        self.app = app
        self.tunnel = None
        self._pending = self._key = None
        self._next = 0
        self._failures = 0
        self._closing = set()

    def closing(self):
        if self._closing:
            self._closing = {t for t in self._closing if t.is_alive()}
        return bool(self._closing)

    def status(self, did):
        link = self.tunnel
        if link and link.device_id == did and not link._stop_evt.is_set():
            return "ready" if link.ready else "warming"

    def clear(self):
        self._pending = self._key = None
        self._next = self._failures = 0
        link, self.tunnel = self.tunnel, None
        if link:
            link.cancel()
            self.app._refresh_device_status()
            if link._thread:
                self._closing.add(link._thread)

    def take(self, client, attempt):
        link = self.tunnel

        def status(state, msg):
            self.app._client_status_from_thread(state, msg, link)

        if link and attempt and attempt.resume and link.claim(client, attempt.login, status):
            self.tunnel = None
            self.app._refresh_device_status()
            return link
        self.clear()
        return None

    def update(self):
        app = self.app
        center = app._device_center
        login = center.service.graph_login
        if (not app.config.preconnect or app._exiting or center.stopped or not login
                or app.client_tunnel is not None or app.root.state() not in ("normal", "zoomed")):
            self.clear()
            return
        if center.connecting or (center.busy and not center._refreshing):
            return
        et = app.config.easytier
        key = login, tuple(et.active_peers), et.dual_stack, frozenset(center.state.items)
        if key != self._key:
            self.clear()
            self._key = key
        link = self.tunnel
        if link:
            if not link._stop_evt.is_set():
                app._refresh_device_status()
                return
            self.tunnel = None
            app._refresh_device_status()
            if link._thread:
                self._closing.add(link._thread)
            if not link.changed_network:
                self._failures += 1
                self._next = time.monotonic() + (float("inf") if link.expired or self._failures > 2
                                                 else 30 * self._failures)
        if self._pending or time.monotonic() < self._next or self.closing():
            return
        result = self._pending = SimpleQueue()
        threading.Thread(target=_lookup, args=(result, center.service, *key[:3]),
                         name="Preconnect-Lookup", daemon=True).start()

        def finish():
            if result is not self._pending or app._exiting:
                return
            try:
                prepared = result.get_nowait()
            except Empty:
                app.root.after(50, finish)
                return
            self._pending = None
            if not prepared:
                self._next = float("inf")
                return
            if (not app.config.preconnect or center.stopped or center.connecting
                    or app.client_tunnel or app.root.state() not in ("normal", "zoomed")
                    or center.service.graph_login != login or prepared.device_id not in center.state.items):
                return
            self.tunnel = prepared
            prepared.start(auto_open_window=False)
            app._refresh_device_status()

        app.root.after(35, finish)
