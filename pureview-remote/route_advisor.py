"""Choose when to try another configured relay and when to undo the trial.

EasyTier reports local-to-relay heartbeats, not video quality. Use those to
shortlist alternate paths; compare the *delivered* video on either side of
each switch. This policy never changes the encoder or runs a network probe.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import IntEnum
from statistics import median

from node_metrics import NodeMetric
from playback_health import LOCAL, LOSS, POOR, REPORT, STALL, UNKNOWN_RTT


class Reason(IntEnum):
    STUTTER = 1
    LOSS = 2
    DELAY = 3
    RESTORE = 4
    DIRECT = 5


@dataclass(frozen=True)
class _Sample:
    flags: int
    rtt: int
    gap: int
    smooth: int
    repairs: int


@dataclass(frozen=True)
class _Playback:
    stalls: int
    poor: int
    losses: int
    rtt: float | None
    penalty: float

    @classmethod
    def measure(cls, samples):
        stalls = sum(bool(s.flags & STALL) for s in samples)
        poor = sum(bool(s.flags & POOR) for s in samples)
        losses = sum(bool(s.flags & LOSS) for s in samples)
        rtts = [s.rtt for s in samples if s.rtt != UNKNOWN_RTT]
        rtt = median(rtts) if len(rtts) >= 3 else None
        # A smooth picture with a few extra ms is preferable to frequent
        # lost references. Clip a multi-second gap so one pause cannot
        # dominate a comparison indefinitely.
        penalty = sum((min(s.gap, 1000) / 5 if s.flags & STALL else 0)
                      + max(0, 85 - s.smooth) + min(4, s.repairs) * 6
                      for s in samples) / len(samples)
        penalty += losses * 2 + max(0, (rtt or 0) - 60) / 4
        return cls(stalls, poor, losses, rtt, penalty)


@dataclass(frozen=True)
class Plan:
    source: int
    target: int  # Logical node number. Zero is a verified direct path.
    reason: Reason
    before: _Playback | None = None


class RouteAdvisor:
    """One per session. All calls come from the launcher's tunnel worker."""

    def __init__(self):
        self.base = None  # Actual next hop on the original automatic mesh.
        self.current = None
        self._direct_count = 0
        self._last_check = None
        self._previous = {}
        self._links = {}
        self._frames = deque(maxlen=6)
        self._last_report = None
        self._trial = None
        self._avoid = {}
        self._cooldown = 0.0

    def _reset_samples(self):
        self._frames.clear()
        self._last_report = None

    def observe(self, now: float, base: int | None, metrics: dict[int, NodeMetric], pinned: int):
        """Require two separate recent CLI snapshots, including on P2P recovery."""
        consecutive = self._last_check is not None and 1 <= now - self._last_check <= 7
        self._last_check = now
        self._links = {}
        if consecutive:
            for index, value in metrics.items():
                old = self._previous.get(index)
                if old is not None:
                    self._links[index] = NodeMetric(max(old.latency_ms, value.latency_ms),
                                                    max(old.loss_pct, value.loss_pct))
        self._previous = metrics
        self._direct_count = (self._direct_count + 1 if consecutive else 1) if base == 0 else 0
        self.base = base
        current = pinned or base
        if current != self.current:
            self.current = current
            self._reset_samples()
            self._trial = None
        elif not consecutive:
            # The original mesh is inspected immediately upon returning to
            # it. A short CLI interval must not waive the quality comparison.
            self._reset_samples()

    def report(self, data: bytes, now: float):
        if not self.current or len(data) != REPORT.size:
            return
        tag, flags, rtt, gap, smooth, repairs = REPORT.unpack(data)
        if tag != b"Q" or flags & ~(LOCAL | LOSS | STALL | POOR) or smooth > 100:
            return
        if flags & LOCAL:
            self._reset_samples()
            return
        if self._last_report is not None:
            interval = now - self._last_report
            if interval < 0.5:
                return  # A delayed pipe drain is not a sequence of new windows.
            if interval > 2.5:
                self._reset_samples()
        self._last_report = now
        self._frames.append(_Sample(flags, rtt, gap, smooth, repairs))

    def failed(self, plan: Plan, now: float):
        self._avoid[plan.target] = now + 60
        self._cooldown = now + 8
        self._reset_samples()
        self._trial = None

    def committed(self, plan: Plan | None, now: float):
        self._reset_samples()
        self._trial = None
        self._cooldown = now + 30
        if plan is None:  # Explicit F8 choice or recovery from a failed tunnel.
            if self.current:
                self._avoid[self.current] = now + 90
            self.current = self.base = None
            self._last_check = None
            return
        self.current = plan.target
        self._avoid[plan.source] = now + 90
        if plan.before is not None:
            self._trial = (plan, now)

    def _assess_trial(self, now, playback):
        plan, started = self._trial
        self._trial = None
        if now - started > 20:
            return None
        # Take the old path back if the new path is still disruptive and
        # offers no meaningful improvement. Never bounce on clean playback.
        still_bad = (playback.stalls >= 2 or playback.poor >= 3 and playback.losses >= 2
                     or (playback.rtt or 0) >= (140 if plan.reason == Reason.DELAY else 180))
        if not still_bad or playback.penalty < plan.before.penalty * 0.80:
            return None
        old = self._links.get(plan.source)
        if old and old.loss_pct <= 5 and old.latency_ms <= 180:
            return Plan(self.current, plan.source, Reason.RESTORE)
        return None

    def decide(self, now: float) -> Plan | None:
        if not self.current or self._last_check is None or now - self._last_check > 4:
            return None
        if self.base == 0:
            if self._direct_count >= 2 and now >= self._avoid.get(0, 0):
                return Plan(self.current, 0, Reason.DIRECT)
            return None
        if (self.base is None or len(self._frames) < 6 or now - self._last_report > 2.5):
            return None
        playback = _Playback.measure(self._frames)
        if self._trial:
            return self._assess_trial(now, playback)
        if now < self._cooldown:
            return None
        link = self._links.get(self.current)
        if link is None:
            return None
        recent = list(self._frames)[-3:]
        # A refresh-rate cap alone can make smooth_pct low. Require actual
        # pauses or independent transport evidence before changing the path.
        if playback.stalls >= 2 and any(s.flags & STALL for s in recent):
            reason = Reason.STUTTER
        elif ((playback.losses >= 2 or link.loss_pct >= 2)
              and (playback.poor >= 3 or (playback.losses >= 3 and link.loss_pct >= 2))
              and any(s.flags & (LOSS | POOR) for s in recent)):
            reason = Reason.LOSS
        elif (playback.rtt or 0) >= 140 and all(120 <= s.rtt < UNKNOWN_RTT for s in recent):
            reason = Reason.DELAY
        else:
            return None

        costs = {}
        for index, other in self._links.items():
            if index == self.current or now < self._avoid.get(index, 0):
                continue
            # Compare like-for-like entry RTTs. Do not trade a low-latency
            # path for a very distant relay, or assume TCP has zero loss.
            if (other.loss_pct > min(2, max(1, link.loss_pct - 0.5))
                    or other.latency_ms > min(180, max(80, link.latency_ms + 45))):
                continue
            cost = other.latency_ms + 35 * other.loss_pct
            if reason == Reason.DELAY and cost + 15 >= link.latency_ms + 35 * link.loss_pct:
                continue
            costs[index] = cost
        if costs:
            return Plan(self.current, min(costs, key=costs.get), reason, playback)
        return None
