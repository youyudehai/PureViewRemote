"""Per-window playback measurements shared with the local route selector."""
from __future__ import annotations

from collections import deque
from math import isfinite
from statistics import median
import struct
from threading import Lock


LOCAL, LOSS, STALL, POOR = 1, 2, 4, 8
UNKNOWN_RTT = 65535
# Local pipe only. All times are milliseconds, and no frame contents leave SDL.
REPORT = struct.Struct(">cBHHBB")


class PlaybackHealth:
    """SDL reports only new video presentations. RX samples once per second.

    All timestamps use perf_counter. Keep one preceding frame to measure a
    freeze across sample boundaries. No per-frame statistics or IPC in SDL.
    """

    def __init__(self):
        self._lock = Lock()
        self._frames = deque(maxlen=384)  # At most 2.5 seconds at 144 Hz.
        self._repairs = set()
        self._previous_repairs = set()
        self._start = None
        self._drops = None
        self._had_active_heartbeat = False

    def _clear(self):
        self._frames.clear()
        self._repairs.clear()
        self._previous_repairs.clear()
        self._start = self._drops = None
        self._had_active_heartbeat = False

    def reset(self):
        with self._lock:
            self._clear()

    def presented(self, ts: float):
        with self._lock:
            if isfinite(ts) and (not self._frames or ts > self._frames[-1]):
                self._frames.append(ts)

    def repaired(self, fid: int):
        # Repeated NACKs for one repair can straddle a reporting boundary.
        with self._lock:
            if self._frames and len(self._repairs) < 255 and fid not in self._previous_repairs:
                self._repairs.add(fid)

    def sample(self, now: float, *, fps, server_fps, last_decoded, decode_ms, drops, rtts, visible):
        """Return an eight-byte report or None while hidden, warming up or suspended."""
        with self._lock:
            metrics = now, fps, server_fps, last_decoded, decode_ms, drops
            if (not visible or not all(type(x) in (int, float) and isfinite(x) for x in metrics)
                    or fps <= 0 or server_fps < 0 or decode_ms < 0 or drops < 0):
                self._clear()
                return None
            if not self._frames:
                return None

            start = self._start if self._start is not None else self._frames[0]
            elapsed = now - start
            if elapsed < 0 or elapsed > 2.5:
                # Includes sleep, process suspension and debugger pauses.
                self._clear()
                return None
            if self._drops is None:
                self._drops = drops
            if elapsed < 0.7:
                return None
            # A concurrent SDL present may be slightly newer than RX's 'now'.
            frames = [ts for ts in self._frames if ts <= now]
            if not frames:
                return None
            for _ in range(len(frames) - 1):
                self._frames.popleft()
            repairs = len(self._repairs)
            self._previous_repairs, self._repairs = self._repairs, set()
            lost = repairs > 0 or drops > self._drops
            self._start, self._drops = now, drops
            samples = [ms for ts, ms in rtts if 0 <= now - ts <= 2 and 0 <= ms < UNKNOWN_RTT]
            if samples:
                self._had_active_heartbeat = server_fps >= 5
            outage = self._had_active_heartbeat and not samples and now - frames[-1] >= 2

        rtt = min(UNKNOWN_RTT - 1, round(median(samples))) if samples else UNKNOWN_RTT
        # A slow/idle source cannot supply the requested FPS. With no reliable
        # source rate, report a freeze only when loss corroborates it.
        if server_fps < 5 and not (lost or outage):
            return None
        expected = min(fps, server_fps) if server_fps >= 5 else fps
        period = 1 / expected
        actual = (len(frames) - 1) / elapsed
        smooth = min(100, round(100 * actual / expected))
        # Use the same ms precision in classification and the wire report.
        # A 100 ms gap can subtract to 0.09999999 s in a long-running session.
        overdue = round(max(250, 5000 * period))
        late = round(max(100, 2500 * period))
        gaps = [b - a for a, b in zip(frames, frames[1:])]
        # A recovered long freeze was already counted as ongoing in the last
        # window. Don't turn its final few milliseconds into a second stall.
        if gaps and round(1000 * (start - frames[0])) >= overdue:
            gaps[0] = frames[1] - start
        gaps.append(now - frames[-1])
        longest = round(1000 * max(gaps))
        flags = LOSS if lost else 0
        if longest >= overdue or sum(round(gap * 1000) >= late for gap in gaps) >= 2:
            flags |= STALL
        # A 60 Hz display can present a 120 fps stream at an even 60 fps.
        # Report its true ratio without mistaking this for stuttering.
        even = actual >= 45 and longest < 50 and not lost
        if smooth < 65 and not even:
            flags |= POOR
        if flags & (STALL | POOR):
            # Fresh decoded frames piling up behind the last presentation
            # point to a local renderer stall. Likewise, a median decode cost
            # above a frame period makes the requested rate unattainable.
            if round(1000 * (last_decoded - frames[-1])) >= late or decode_ms > 1000 * period:
                flags |= LOCAL
        return REPORT.pack(b"Q", flags, rtt, min(65535, longest), smooth, repairs)
