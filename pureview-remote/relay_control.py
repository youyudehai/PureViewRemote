"""Launcher-side manual and automatic relay selection on the tunnel worker."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network
from pathlib import Path
import secrets
import struct
import subprocess

from config import SHANGHAI_RELAY
from manual_path import ManualPath
from node_metrics import NodeMetric, connector, relay_caption
from relay_metrics import relay_snapshot
from route_advisor import Plan, RouteAdvisor

_Send = Callable[[bytes], None]
_PATH_ERRORS = (OSError, subprocess.SubprocessError, ValueError, RuntimeError)


@dataclass
class _Switch:
    index: int
    deadline: float
    path: ManualPath | None = None
    ip: str = ""
    next_check: float = 0.0
    offered: bool = False
    plan: Plan | None = None

    def alive(self) -> bool:
        try:
            return self.path is not None and self.path.alive()
        except _PATH_ERRORS:
            return False

    def confirmed(self) -> bool:
        try:
            return self.path is not None and self.path.confirmed()
        except _PATH_ERRORS:
            return False

    def close(self) -> None:
        if self.path is not None:
            try:
                self.path.close()
            except _PATH_ERRORS:
                pass  # Cleanup of another owned process must still run.


def _options(peers: list[str], aliases: dict[str, str]) -> dict[str, dict[str, str]]:
    # Group the two transports by the endpoint the launcher actually resolved.
    # The extra choice is a label only. No DNS lookup or process starts here.
    groups = {}
    seen = set()
    approved = {raw: aliases.get(raw, raw) for raw in peers if isinstance(raw, str)}
    approved.setdefault(SHANGHAI_RELAY, SHANGHAI_RELAY)
    for raw, mapped in approved.items():
        url = connector(raw)
        if not url.startswith(("udp://", "tcp://")) or url in seen or not isinstance(mapped, str):
            continue
        seen.add(url)
        actual = connector(mapped)
        if (not actual or actual.partition(":")[0] != url.partition(":")[0]
                or actual.rpartition(":")[2] != url.rpartition(":")[2]):
            continue
        endpoint = actual.partition("://")[2]
        if endpoint in groups or len(groups) < 32:
            groups.setdefault(endpoint, {})[raw] = actual
    return groups


class RelayControl:
    """Keep the current route alive until the viewer confirms authenticated handoff."""

    def __init__(self, core: Path, name: str, secret: str, local_ip: str, remote_ip: str,
                 remote_udp_port: int, auto_port: int, peers: list[str], aliases: dict[str, str]):
        groups = _options(peers, aliases)
        self.captions = tuple(relay_caption(address, urls) for address, urls in groups.items())
        self._urls = tuple(groups.values())
        # The F8 list also contains an optional, manual-only Shanghai entry.
        # Automatic selection must never opt the user into a public connector.
        self._configured = tuple({k: v for k, v in group.items() if k in peers} for group in self._urls)
        # Manual handoff may also list a disabled public node. Never reconnect
        # to it automatically, including a mixed group sharing its endpoint.
        self.enabled_mask = sum(1 << i for i, group in enumerate(self._configured)
                                if group and group == self._urls[i])
        self.adaptive = sum(bool(group) for group in self._configured) >= 2
        self._advisor = RouteAdvisor()
        self._new_snapshot = False
        self._core, self._name, self._secret = core, name, secret
        self._local, self._remote = local_ip, remote_ip
        self._remote_port, self._auto_port = remote_udp_port, auto_port
        self._active: _Switch | None = None
        self._attempt: _Switch | None = None
        self._last_ip = ""
        self._losses = 0
        self._retry_after = 0.0
        self._closed = False

    @property
    def selected(self) -> int:
        return self._active.index if self._active else 0

    @property
    def automatic(self) -> bool:
        return self._active is None or self._active.plan is not None

    def observe(self, rows, now: float) -> None:
        """Feed heartbeat statistics without running CLI or DNS on the viewer."""
        if not self.adaptive or not self.automatic or self._closed:
            return
        base, links = relay_snapshot(rows, self._remote, self._configured)
        if self._active:
            # The original EasyTier instance is on standby. It may use a
            # different transport to the same endpoint as the video tunnel.
            links.pop(self.selected, None)
            metric = self._active.path.metric
            if isinstance(metric, NodeMetric):
                links[self.selected] = metric
        self._advisor.observe(now, base, links, self.selected)
        self._new_snapshot = True

    @property
    def pending(self) -> int | None:
        return self._attempt.index if self._attempt else None

    def _new_ip(self) -> str:
        remote = IPv4Interface(self._remote).ip
        hosts = IPv4Network(f"{remote}/24", strict=False).hosts()
        used = {str(remote), str(IPv4Interface(self._local).ip), self._last_ip}
        if self._active:
            used.add(self._active.ip)
        return secrets.choice([str(ip) for ip in hosts if str(ip) not in used])

    def _abort(self, now: float, notify: _Send | None = None) -> None:
        attempt, self._attempt = self._attempt, None
        if attempt is None:
            return
        if attempt.index == 0:
            self._retry_after = now + 8.0
        attempt.close()
        if attempt.plan:
            self._advisor.failed(attempt.plan, now)
            if notify and attempt.offered:
                notify(b"V" + bytes([attempt.index]))
            return
        if notify is not None:
            notify(b"E" + bytes([attempt.index]))

    def _offer(self, attempt: _Switch, send: _Send, now: float) -> None:
        port = attempt.path.port if attempt.path else self._auto_port
        if type(port) is not int or not 1 <= port <= 65535:
            self._abort(now, send)
            return
        attempt.offered = True
        attempt.deadline = now + 8.0
        try:
            payload = struct.pack(">BH", attempt.index, port)
            if attempt.plan:
                send(b"B" + payload + bytes([attempt.plan.reason]))
            else:
                send(b"M" + payload)
        except BaseException:
            self._abort(now)
            raise

    def _start(self, index: int, send: _Send, now: float, plan: Plan | None = None) -> None:
        attempt = self._attempt = _Switch(index, now + (7.0 if plan else 12.0), plan=plan)
        if index == 0:
            self._offer(attempt, send, now)
            return
        try:
            attempt.ip = self._last_ip = self._new_ip()
            group = self._configured[index - 1] if plan else self._urls[index - 1]
            urls = list(dict.fromkeys(group.values()))
            if not urls:
                self._abort(now, send)
                return
            attempt.path = ManualPath(self._core, self._name, self._secret, attempt.ip,
                                      self._remote, self._remote_port, urls)
            attempt.path.start()
            attempt.next_check = now + 0.5
        except _PATH_ERRORS:
            self._abort(now, send)

    def message(self, data: bytes, send: _Send, now: float) -> None:
        if self._closed or not isinstance(data, bytes):
            return
        if data[:1] == b"Q":
            if self.adaptive and self.automatic and not self._attempt:
                self._advisor.report(data, now)
            return
        if len(data) != 2:
            return
        command, index = data[:1], data[1]
        if command == b"R":
            # A user choice takes priority over a background trial that has
            # not yet been offered to the viewer.
            if self._attempt and self._attempt.plan and not self._attempt.offered:
                self._abort(now)
            if index == self.pending and not self._attempt.plan:
                return
            if self._attempt or index > len(self.captions):
                send(b"E" + bytes([index]))
                return
            self._start(index, send, now)
        elif self._attempt and index == self.pending:
            failure, done = (b"f", b"d") if self._attempt.plan else (b"F", b"D")
            if command == failure:
                self._abort(now)
            elif command == done and self._attempt.offered:
                # A queued ACK always wins over the next timeout check.
                previous = self._active
                self._advisor.committed(self._attempt.plan, now)
                self._new_snapshot = False
                self._active = self._attempt if index else None
                self._attempt = None
                self._losses = 0
                self._retry_after = 0.0
                if self._active:
                    self._active.next_check = now + 2.0
                if previous:
                    previous.close()

    def tick(self, send: _Send, now: float) -> None:
        if self._closed:
            return
        attempt = self._attempt
        if attempt:
            if now >= attempt.deadline:
                self._abort(now, send)
            elif (attempt.plan and not attempt.offered
                  and (self._advisor.current != attempt.plan.source
                       or self._advisor.base in (None, 0))):
                # EasyTier has already moved or the snapshot is ambiguous.
                self._abort(now)
            elif not attempt.offered and not attempt.alive():
                self._abort(now, send)
            elif not attempt.offered and now >= attempt.next_check:
                attempt.next_check = now + 0.5
                if attempt.confirmed():
                    if attempt.plan:
                        # Initial zero/zero heartbeats are not valid samples.
                        metric = attempt.path.metric
                        if metric is None:
                            return
                        if metric.loss_pct > 5 or metric.latency_ms > 180:
                            self._abort(now)
                            return
                    self._offer(attempt, send, now)
            return

        active = self._active
        if now < self._retry_after:
            return
        if active:
            if not active.alive():
                self._start(0, send, now)
                return
            if now >= active.next_check:
                active.next_check = now + 2.0
                self._losses = 0 if active.confirmed() else self._losses + 1
                if self._losses >= 2:
                    self._start(0, send, now)
                    return
        if self._new_snapshot and self.automatic:
            self._new_snapshot = False
            plan = self._advisor.decide(now)
            if plan:
                # Reuse the original mesh when it is already on that path.
                index = 0 if plan.target == self._advisor.base else plan.target
                self._start(index, send, now, plan)

    def node_metrics(self) -> dict[str, NodeMetric]:
        # May run on the diagnostics worker. Do not publish results from an
        # old process if a handoff completed during the local CLI query.
        active = self._active
        if not active or not active.path:
            return {}
        samples = active.path.node_metrics()
        if active is not self._active:
            return {}
        return {url: samples[actual] for url, actual in self._urls[active.index - 1].items()
                if actual in samples}

    def close(self) -> None:
        self._closed = True
        self._secret = ""
        self._abort(0.0)
        active, self._active = self._active, None
        if active:
            active.close()
