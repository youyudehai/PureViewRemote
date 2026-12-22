"""Pace file windows with their own ACKs and the current remote session's feedback."""
from __future__ import annotations

import time

MIB = 1024 * 1024


def health(local, remote):
    if "bad" in (local, remote):
        return "bad"
    return "good" if local == remote == "good" else "busy"


class ViewerHealth:
    """Published by the SDL client. Static desktops alone are not evidence of a stall."""
    def __init__(self):
        self.sample = (0.0, "busy")
        self.last = {}

    def update(self, data):
        rtt, base = data.get("rtt_ms", 0), data.get("base_rtt_ms", 0)
        drops = data.get("drops", 0) - self.last.get("drops", data.get("drops", 0))
        frames = data.get("frames", 0) - self.last.get("frames", data.get("frames", 0))
        # An idle desktop may keep the last reported encoder FPS indefinitely.
        late = (data.get("stall_ms", 0) > 260 and data.get("server_fps", 0) >= 15
                and (frames > 0 or drops > 0 or data.get("video_mbps", 0) > 1 and data["stall_ms"] < 950))
        if data.get("rtt_age_ms", 0) > 1500:
            rtt = 0
        if (drops >= 2 or (drops > 0 and frames < 8) or late or rtt > 180
                or (base and rtt > base * 1.45 + 22)):
            state = "bad"
        elif drops > 0 or not rtt or (base and rtt > base * 1.2 + 9):
            state = "busy"
        else:
            state = "good"
        age = max(0, time.perf_counter() - data.get("sampled_at", time.perf_counter()))
        self.sample, self.last = (time.monotonic() - age, state), data

    def read(self):
        when, state = self.sample
        return state if time.monotonic() - when < 2 else "busy"


class Rate:
    """One sender, at most eight unacknowledged chunks. No active bandwidth probes."""
    def __init__(self, media=True, initial="good"):
        self.media = media
        self.rate = (1.5 if media else 6) * MIB
        if initial != "good":
            self.rate = (.25 if initial == "bad" else .5) * MIB
        self.backoff_until = 0
        self.min_ack = None
        self.deadline = 0
        self.start = 0
        self.previous = 0
        self.since = 0

    def wait(self, now, size):
        if not self.since:
            self.start = now
        self.since += size
        # Accumulate sub-timer waits rather than sleeping a full Windows
        # scheduler tick on every small write. Don't bank credit across stalls.
        delay = max(0.0, self.deadline - now)
        self.deadline = max(now, self.deadline) + size / self.rate
        return delay if delay >= 0.002 else 0.0

    def ack(self, now, latency, quality):
        elapsed = max(0.001, now - self.start)
        actual = self.since / elapsed
        self.min_ack = min(latency, self.min_ack if self.min_ack is not None else latency)
        queue = latency - self.min_ack
        # Do not multiply the same media warning by the number of ACKs on a fast LAN.
        if quality != "good" and now < self.backoff_until and queue <= .018:
            self.since, self.previous = 0, actual
            return
        if quality != "good":
            self.backoff_until = now + .2
        if quality == "bad" or queue > (0.05 if self.media else 0.12):
            self.rate = min(self.rate * .54, actual * .9)
        elif quality != "good" or queue > (0.018 if self.media else 0.05):
            self.rate = min(self.rate * .86, actual * 1.12)
        elif self.previous and actual < .72 * self.previous:
            self.rate = min(self.rate, actual * 1.2)
        else:
            # Estimate available delivery speed from the paced window,
            # excluding baseline round-trip time. Probe upward when stable.
            delivered = self.since / max(.001, elapsed - self.min_ack)
            self.rate = min(self.rate * (1.28 if self.media else 1.6), delivered * 1.5)
        self.rate = max(.125 * MIB, min(256 * MIB, self.rate))
        self.since, self.previous = 0, actual
