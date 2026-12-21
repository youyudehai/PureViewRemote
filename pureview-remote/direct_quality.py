"""Short-lived 4K quality changes for one direct Windows viewer.

Runs on the receiver's clock. Only count bytes of complete delta pictures.
No pixel readback, lookahead, timers on the input thread or video buffering.
"""
from __future__ import annotations

from collections import deque


class DirectQuality:
    def __init__(self, base: int, now: float, drops: int, repaired: int, *, office: bool = False):
        self.base = self.target = base
        self.office = office
        self._start = now
        self._bytes = self._frames = 0
        self._drops, self._repaired = drops, repaired
        self._nacks = 0
        self._last_repair = None
        self._rtt: deque[float] = deque(maxlen=100)
        self._floor = 0.
        self._delay_streak = 0
        self._pong_at = self._changed = self._sent = float("-inf")
        self._peak = 50
        self._retry_peak = now
        self._hold_to = self._brake_to = self._quiet_to = self._soft_to = now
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
        if now - self._pong_at > .85:
            self._rtt.clear()
            self._delay_streak = 0
        self._rtt.append(rtt)
        self._floor = min(self._rtt)
        # Count independent replies, never repeated polls of the same RTT.
        elevated = rtt > min(125, self._floor + max(12, self._floor * .35))
        # After revoking a trial, the previous queue may need several
        # pings to drain. A shrinking queue is not another failed trial.
        draining = now < self._soft_to and len(self._rtt) > 1 and rtt < self._rtt[-2]
        self._delay_streak = self._delay_streak + 1 if elevated and not draining else 0
        self._pong_at = now
        self.confirmed = mbps

    def watching(self, now: float, wheel: float) -> bool:
        # Probe only with the existing small ping. Never send a test payload.
        return self.target != self.base or bool(self._delay_streak) or now < self._hold_to or 0 <= now - wheel < .30

    def ping_interval(self, now: float, wheel: float) -> float:
        if not self.watching(now, wheel):
            return .35
        return .075 if self.office else .10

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
        scrolling = 0 <= now - wheel < .30
        # Start the first trial while a short wheel gesture is still in flight.
        early = (self.office and scrolling and self.target == self.base and self._frames >= 3
                 and self._pong_at > self._start)
        # Check rising RTT at the next receiver tick (~40 ms); a rate
        # increase always requires a longer window of actual pictures.
        if elapsed < (.035 if self._delay_streak else .06 if early else .16):
            return None
        traffic = self._bytes * 8 / elapsed / 1e6
        frames, nacks = self._frames, self._nacks
        self._start, self._bytes, self._frames, self._nacks = now, 0, 0, 0
        loss = drops > self._drops
        repairs = nacks >= 2 or repaired - self._repaired >= 3
        minor_loss = nacks or repaired > self._repaired
        self._drops, self._repaired = drops, repaired
        if not self._rtt or now - self._pong_at > .85 or elapsed > .6:
            # Missing feedback must not renew a lease. Don't ramp on stale samples.
            self._rtt.clear()
            self._delay_streak = 0
            self._stable_since = now
            self.target = self.base
            return None

        floor, rtt = self._floor, self._rtt[-1]
        # A single small delay or an already-repaired FEC burst can end a
        # probe. Only cut below the profile on actual loss, a reference gap,
        # a large queue or repeated RTT growth.
        severe = rtt >= min(125, floor + max(35, floor * .7))
        pressure = loss or stalled or severe or self._delay_streak >= 2
        warning = repairs or self._delay_streak > 0
        if (pressure or warning or rtt > min(90, floor + 8)
                or ((minor_loss or not smooth) and self.target >= self.base)):
            self._stable_since = now
        if pressure:
            self._quiet_to = now + 1.6
            self._hold_to = now
            if now >= self._brake_to:
                self._brake_to = now + .72
                # A failed probe cannot immediately repeat on the next scroll.
                current = min(self.target, self.confirmed)
                rate = max(10, int(current * .74))
                self._peak = min(self._peak, max(rate, min(self.base, current - 3)))
                self._retry_peak = now + 4
                if rate != self.target:
                    return self._send(now, rate)
        elif warning and self.target > self.base and now >= self._soft_to:
            # Revoke just the trial. Do not let a soft warning prevent a
            # stronger response when the next ping confirms queue growth.
            # Remove one six-Mbps step and leave a little room to drain.
            rate = max(self.base, min(self.confirmed, self.target - 7))
            self._delay_streak = 0
            self._soft_to = now + .25
            self._quiet_to = now + 4
            self._peak = min(self._peak, rate)
            self._retry_peak = now + 6
            return self._send(now, rate)

        # Ignore periodic IDRs, parity, retransmits and audio. Wheel events
        # can anticipate a burst; a busy desktop without a wheel works too.
        busy = frames >= 3 and traffic >= .55 * self.confirmed
        # Moving text can predict well even when its edges are badly
        # quantized. Require real delta traffic in addition to the wheel.
        text_motion = self.office and scrolling and frames >= 3 and traffic >= .12 * self.confirmed
        if scrolling or busy:
            self._hold_to = now + (1.15 if self.office else .75)
        moving = now < self._hold_to
        healthy = (now >= self._quiet_to and now - self._stable_since >= .45 and now - self._pong_at <= .4
                   and rtt <= floor + 5
                   and len(self._rtt) >= 2 and self.confirmed == self.target)
        interval = .32 if self.office and self.target >= self.base else .65
        if healthy and now - self._changed >= interval:
            if self._peak < 50 and now >= self._retry_peak:
                self._peak = min(50, self._peak + 3)
                self._retry_peak = now + (1.2 if self._peak < self.base else 3)
            if self.target < min(self.base, self._peak) and frames >= 3:
                # Restore the base independently of the requested render FPS.
                # Slow presentation must still prevent a boost above it.
                return self._send(now, min(self.base, self._peak, self.target + 3))
            if smooth and self.target >= self.base and (scrolling or busy):
                # Require fresh sustained demand to go beyond the office
                # baseline. Don't use the post-scroll tail to probe bandwidth.
                cap = min(self._peak, 50 if busy else max(self.base, 42 if text_motion else 30))
                step = min(6, max(2, self.target // 4))
                if self.target < cap:
                    return self._send(now, min(cap, self.target + step))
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
