"""Short-lived 4K quality changes for one direct Windows viewer.

Runs on the receiver's clock. Only count bytes of complete delta pictures.
No pixel readback, lookahead, timers on the input thread or video buffering.
"""
from __future__ import annotations

from collections import deque


class DirectQuality:
    def __init__(self, base: int, now: float, drops: int, repaired: int):
        self.base = self.target = base
        self._start = now
        self._bytes = self._frames = 0
        self._drops, self._repaired = drops, repaired
        self._nacks = 0
        self._last_repair = None
        self._rtt: deque[float] = deque(maxlen=100)
        self._floor = 0.
        self._pong_at = self._changed = self._sent = float("-inf")
        self._peak = 50
        self._retry_peak = now
        self._hold_to = self._brake_to = self._quiet_to = now
        self._stable_since = now
        self.confirmed = base

    def picture(self, size: int):
        self._bytes += size
        self._frames += 1

    def repair(self, fid: int):
        if self._last_repair != fid:
            self._nacks += 1
            self._last_repair = fid

    def pong(self, now: float, rtt: float, mbps: int):
        self._rtt.append(rtt)
        self._floor = min(self._rtt)
        self._pong_at = now
        self.confirmed = mbps

    def watching(self, now: float, wheel: float) -> bool:
        # Probe only with the existing small ping. Never send a test payload.
        return self.target > self.base or now < self._hold_to or 0 <= now - wheel < .30

    def _send(self, now: float, rate: int) -> int:
        if rate != self.target:
            self._changed = now
        self._sent = now
        self.target = rate
        return rate

    def sample(self, now: float, *, wheel: float, smooth: bool, stalled: bool,
               drops: int, repaired: int) -> int | None:
        """Return a target to lease or None. Never rely on a previous path's RTT."""
        elapsed = now - self._start
        # Keep the load estimate over a useful frame window. During a
        # bitrate trial act on queue growth without waiting for that window.
        rising = self.target > self.base and self._rtt and self._rtt[-1] > self._floor + 12
        if elapsed < (.06 if rising else .16):
            return None
        traffic = self._bytes * 8 / elapsed / 1e6
        frames, nacks = self._frames, self._nacks
        self._start, self._bytes, self._frames, self._nacks = now, 0, 0, 0
        loss = drops > self._drops or nacks >= 2 or repaired - self._repaired >= 3
        minor_loss = nacks or repaired > self._repaired
        self._drops, self._repaired = drops, repaired
        if not self._rtt or now - self._pong_at > .85 or elapsed > .6:
            # Missing feedback must not renew a lease. Don't ramp on stale samples.
            self._rtt.clear()
            self._stable_since = now
            self.target = self.base
            return None

        floor, rtt = self._floor, self._rtt[-1]
        margin = 12 if self.target > self.base else 16
        pressure = loss or stalled or rtt > min(125, floor + max(margin, floor * .35))
        if pressure or minor_loss or not smooth or rtt > min(90, floor + 8):
            self._stable_since = now
        if pressure:
            self._quiet_to = now + 5
            self._hold_to = now
            if now >= self._brake_to:
                self._brake_to = now + .72
                # A failed probe cannot immediately repeat on the next scroll.
                current = min(self.target, self.confirmed)
                self._peak = min(self._peak, max(10, current - 3))
                self._retry_peak = now + 11
                rate = max(10, int(current * .74))
                if rate != self.target:
                    return self._send(now, rate)

        # Ignore periodic IDRs, parity, retransmits and audio. Wheel events
        # can anticipate a burst; a busy desktop without a wheel works too.
        scrolling = 0 <= now - wheel < .30
        busy = frames >= 3 and traffic >= .55 * self.confirmed
        if scrolling or busy:
            self._hold_to = now + .75
        moving = now < self._hold_to
        healthy = (now >= self._quiet_to and now - self._stable_since >= .45 and now - self._pong_at <= .4
                   and len(self._rtt) >= 2 and self.confirmed == self.target)
        if healthy and now - self._changed >= .65:
            if self._peak < 50 and now >= self._retry_peak:
                self._peak = min(50, self._peak + 3)
                self._retry_peak = now + 3
            if scrolling or busy:
                # Require fresh sustained demand to go beyond the office
                # baseline. Don't use the post-scroll tail to probe bandwidth.
                cap = min(self._peak, 50 if busy else max(self.base, 30))
                step = min(6, max(2, self.target // 4))
                if self.target < cap:
                    return self._send(now, min(cap, self.target + step))
            elif not moving and self.target < min(self.base, self._peak):
                return self._send(now, min(self.base, self._peak, self.target + 3))
        if not moving and self.target > self.base:
            return self._send(now, self.base)
        if self.target != self.base and now - self._sent >= .64:
            if self.confirmed != self.target and now - self._changed >= 1.5:
                # Unsupported driver, additional viewer or another config.
                self._quiet_to = now + 8
                self.target = self.base
                return None
            return self._send(now, self.target)
        return None
