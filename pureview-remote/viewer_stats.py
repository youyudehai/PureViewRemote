"""Local video presentation statistics, all timestamps in perf_counter seconds."""
from collections import deque
from dataclasses import dataclass


def _p95(values: list[float]) -> float | None:
    """Nearest rank, so the result is an observed value even for a short stream."""
    if not values:
        return None
    values.sort()
    return values[-1 - len(values) // 20]


def _ms(value: float | None) -> str:
    return f"{value:.1f} ms" if value is not None else "—"


@dataclass(frozen=True, slots=True)
class PresentationSummary:
    fps: int = 0
    interval_p95: float | None = None
    longest_interval: float | None = None
    ready_p95: float | None = None
    submit_p95: float | None = None
    local_p95: float | None = None

    def title_suffix(self) -> str:
        return f" · 本机处理 P95 {self.local_p95:.1f}ms" if self.local_p95 is not None else ""

    def button_text(self, expanded: bool) -> str:
        action = "收起详情  ▴" if expanded else "展开详情  ▾"
        return f"画面 {self.fps} FPS   ·   帧间隔 P95 {_ms(self.interval_p95)}     {action}"

    def details(self, hot_bitrate: bool) -> str:
        mode = "支持" if hot_bitrate else "暂不可用"
        return (
            f"近 10 秒 · 最长帧间隔 {_ms(self.longest_interval)}\n"
            f"本机处理 P95 {_ms(self.local_p95)}（收齐帧至提交显示）\n"
            f"排队、解码与转色 P95 {_ms(self.ready_p95)}\n"
            f"等待与提交显示 P95 {_ms(self.submit_p95)}\n"
            "P95 表示 95% 的样本耗时不超过该值。\n"
            "本机处理不含远端采集、编码、网络和屏幕刷新。\n"
            f"动态调码率（无需重启编码器）· {mode}"
        )


class ViewerStats:
    """One SDL writer, Tk only reads the immutable summary published at title refresh."""

    def __init__(self):
        # Keep only timings. The cap accommodates ten seconds at 144 Hz.
        self._frames: deque[tuple[float, float, float, float | None]] = deque(maxlen=1600)
        self._last = None
        self._count = 0
        self.summary = PresentationSummary()

    def reset(self) -> None:
        self._frames.clear()
        self._last = None
        self._count = 0
        self.summary = PresentationSummary()

    def presented(self, now: float, received: float, decoded: float) -> None:
        # Only called for a newly uploaded video frame after SDL_RenderPresent.
        # Attribute a completed gap to the recovery frame, even after a long stall.
        gap = (now - self._last) * 1000 if self._last is not None else None
        self._last = now
        self._frames.append((now, received, decoded, gap))
        self._count += 1

    def sample(self, now: float, elapsed: float) -> PresentationSummary:
        while self._frames and self._frames[0][0] < now - 10.0:
            self._frames.popleft()
        intervals, ready, submit, local = [], [], [], []
        for presented, received, decoded, gap in self._frames:
            if gap is not None:
                intervals.append(gap)
            if 0 < received <= decoded <= presented:
                ready.append((decoded - received) * 1000)
                submit.append((presented - decoded) * 1000)
                local.append((presented - received) * 1000)
        # Calculate each percentile from its own samples. Percentiles don't add.
        self.summary = PresentationSummary(
            fps=round(self._count / elapsed) if elapsed > 0 else 0,
            interval_p95=_p95(intervals), longest_interval=max(intervals, default=None),
            ready_p95=_p95(ready), submit_p95=_p95(submit), local_p95=_p95(local),
        )
        self._count = 0
        return self.summary
