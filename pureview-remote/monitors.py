"""Windows DPI-aware monitor enumeration and GPU encoder capability detection."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import subprocess
import threading
from dataclasses import asdict, dataclass
from functools import lru_cache

from paths import get_ffmpeg_exe


def enable_dpi_awareness() -> None:
    """Ensure physical native pixel dimensions & coordinates (e.g. 2560x1440, not scaled)."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


class _DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", wt.WORD),
        ("dmDriverVersion", wt.WORD),
        ("dmSize", wt.WORD),
        ("dmDriverExtra", wt.WORD),
        ("dmFields", wt.DWORD),
        ("dmPositionX", wt.LONG),
        ("dmPositionY", wt.LONG),
        ("dmDisplayOrientation", wt.DWORD),
        ("dmDisplayFixedOutput", wt.DWORD),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", wt.WORD),
        ("dmBitsPerPel", wt.DWORD),
        ("dmPelsWidth", wt.DWORD),
        ("dmPelsHeight", wt.DWORD),
        ("dmDisplayFlags", wt.DWORD),
        ("dmDisplayFrequency", wt.DWORD),
        ("dmICMMethod", wt.DWORD),
        ("dmICMIntent", wt.DWORD),
        ("dmMediaType", wt.DWORD),
        ("dmDitherType", wt.DWORD),
        ("dmReserved1", wt.DWORD),
        ("dmReserved2", wt.DWORD),
        ("dmPanningWidth", wt.DWORD),
        ("dmPanningHeight", wt.DWORD),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


@dataclass
class MonitorInfo:
    index: int
    device: str
    name: str
    x: int
    y: int
    width: int
    height: int
    refresh_hz: int
    primary: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VirtualDesktop:
    x: int
    y: int
    width: int
    height: int


def get_virtual_desktop() -> VirtualDesktop:
    enable_dpi_awareness()
    u = ctypes.windll.user32
    return VirtualDesktop(
        x=int(u.GetSystemMetrics(76)),       # SM_XVIRTUALSCREEN
        y=int(u.GetSystemMetrics(77)),       # SM_YVIRTUALSCREEN
        width=max(1, int(u.GetSystemMetrics(78))),   # SM_CXVIRTUALSCREEN
        height=max(1, int(u.GetSystemMetrics(79))),  # SM_CYVIRTUALSCREEN
    )


def list_monitors() -> list[MonitorInfo]:
    """Return physical monitors ordered with Primary display first (matches DXGI output_idx=0)."""
    enable_dpi_awareness()
    u = ctypes.windll.user32
    raw: list[MonitorInfo] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)
    def _callback(hmon, _hdc, _lprc, _lparam):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            dm = _DEVMODEW()
            dm.dmSize = ctypes.sizeof(dm)
            hz = 60
            w = mi.rcMonitor.right - mi.rcMonitor.left
            h = mi.rcMonitor.bottom - mi.rcMonitor.top
            if u.EnumDisplaySettingsW(mi.szDevice, -1, ctypes.byref(dm)):
                if dm.dmDisplayFrequency > 0:
                    hz = int(dm.dmDisplayFrequency)
                if dm.dmPelsWidth > 0 and dm.dmPelsHeight > 0:
                    w = int(dm.dmPelsWidth)
                    h = int(dm.dmPelsHeight)
            primary = bool(mi.dwFlags & 1)
            raw.append(
                MonitorInfo(
                    index=0,
                    device=mi.szDevice,
                    name="",
                    x=int(mi.rcMonitor.left),
                    y=int(mi.rcMonitor.top),
                    width=w,
                    height=h,
                    refresh_hz=hz,
                    primary=primary,
                )
            )
        return True

    u.EnumDisplayMonitors(None, None, _callback, 0)
    # Sort: primary monitor first, then left-to-right
    raw.sort(key=lambda m: (not m.primary, m.x, m.y))
    for i, m in enumerate(raw):
        m.index = i
        tag = "主屏" if m.primary else f"副屏 {i + 1}"
        m.name = f"显示器 {i + 1} ({tag}) {m.width}×{m.height} @{m.refresh_hz}Hz"

    if not raw:
        w = max(1280, int(u.GetSystemMetrics(0)))
        h = max(720, int(u.GetSystemMetrics(1)))
        raw.append(MonitorInfo(0, "DISPLAY1", f"主显示器 {w}×{h}", 0, 0, w, h, 60, True))
    return raw


# The launcher requests a complete summary in a worker. If a viewer arrives
# before that finishes, share the probe for its codec without waiting on the
# other formats or nvidia-smi. A bare lru_cache can run the same miss twice.
_NVENC_LOCKS = {name: threading.Lock() for name in ("h264", "hevc", "av1")}


@lru_cache(maxsize=3)
def _probe_nvenc(exe: str, codec: str) -> bool:
    try:
        result = subprocess.run(
            [exe, "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=c=black:s=256x256:r=30",
             "-frames:v", "1", "-c:v", codec + "_nvenc", "-f", "null", "-"],
            capture_output=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0
    except Exception:
        return False


@lru_cache(maxsize=4)
def detect_gpu_info(codec: str | None = None) -> dict:
    """Return full launcher info, or just a stream's codec and needed fallback."""
    exe = get_ffmpeg_exe()

    def supported(name: str) -> bool:
        with _NVENC_LOCKS[name]:
            return _probe_nvenc(exe, name)

    if codec is not None:
        nvenc = {codec: supported(codec)} if codec in _NVENC_LOCKS else {}
        if codec != "h264" and not nvenc.get(codec):
            nvenc["h264"] = supported("h264")
        return {"nvenc": nvenc}

    gpu_name = "Generic / CPU"
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode == 0 and r.stdout.strip():
            gpu_name = r.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass

    return {
        "gpu_name": gpu_name,
        "ffmpeg_path": exe,
        "nvenc": {name: supported(name) for name in _NVENC_LOCKS},
    }
