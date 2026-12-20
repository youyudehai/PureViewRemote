"""Bounded, single-consumer handoff of compressed video to the PyAV thread."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from udp_proto import REPAIR_WINDOW, AssembledFrame

# A repaired reference can release its entire chain in one receive iteration.
# Keep that burst intact, but never spend seconds decoding a backlog.
MAX_PENDING = REPAIR_WINDOW + 1
MAX_AGE = 0.075


@dataclass(frozen=True)
class DecodeJob:
    frame: AssembledFrame
    received_at: float
    epoch: int


class DecodeQueue:
    """One producer (UDP) and one decoder. Never waits for codec work in put()."""

    def __init__(self, frame_lock: threading.Lock) -> None:
        self._ready = threading.Condition(frame_lock)
        self._pending: deque[DecodeJob] = deque()
        self._epoch = 0
        self.generation: int | None = None
        self.closed = False
        self.dropped = 0
        self.needs_keyframe = False
        self._waiting = True

    def advance_locked(self, generation: int) -> None:
        """RX holds frame_lock and has validated the new generation in the reassembler."""
        self.generation = generation
        self._epoch += 1  # still unique after the wire's 8-bit generation wraps
        self._pending.clear()
        self._waiting = True
        self.needs_keyframe = False

    def current_locked(self, job: DecodeJob) -> bool:
        """Check under frame_lock together with publication of the decoded frame."""
        return self._epoch == job.epoch

    def _lose_chain(self) -> None:
        # P-frames may reference any earlier frame in this GOP. Skipping just
        # one and continuing to decode the rest causes visible corruption.
        self.dropped += len(self._pending)
        self._pending.clear()
        self._waiting = self.needs_keyframe = True

    def put(self, frame: AssembledFrame, received_at: float) -> None:
        with self._ready:
            if self.closed or frame.stream_gen != self.generation:
                return
            if frame.is_keyframe:
                # This key is independently decodable. An in-flight frame can
                # still be displayed until then, even on an all-intra stream.
                self.dropped += len(self._pending)
                self._pending.clear()
                self._waiting = self.needs_keyframe = False
            elif (self._waiting or len(self._pending) >= MAX_PENDING
                  or (self._pending and received_at - self._pending[0].received_at > MAX_AGE)):
                self.dropped += 1
                self._lose_chain()
                return
            self._pending.append(DecodeJob(frame, received_at, self._epoch))
            self._ready.notify()

    def take(self, clock: Callable[[], float]) -> DecodeJob | None:
        with self._ready:
            while True:
                if self._pending:
                    if clock() - self._pending[0].received_at <= MAX_AGE:
                        return self._pending.popleft()
                    self._lose_chain()
                if self.closed:
                    return None
                self._ready.wait()

    def failed(self, job: DecodeJob) -> None:
        with self._ready:
            if not self.current_locked(job):
                return
            self.dropped += 1
            # A new IDR may have arrived while the decoder was busy.
            if not self._pending or not self._pending[0].frame.is_keyframe:
                self._lose_chain()

    def close(self, *, drain: bool = False) -> None:
        with self._ready:
            self.closed = True
            if not drain:
                self._epoch += 1
                self._pending.clear()
            self._ready.notify_all()
