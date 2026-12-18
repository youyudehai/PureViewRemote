"""Read the active Windows HDR mode and SDR reference white for one GDI display."""

from __future__ import annotations

import ctypes as ct
import os
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class HdrInfo:
    enabled: bool = False
    sdr_white_nits: float = 203.0


_QDC_ONLY_ACTIVE_PATHS = 2
_ERROR_INSUFFICIENT_BUFFER = 122
_GET_SOURCE_NAME = 1
_GET_ADVANCED_COLOR_INFO = 9
_GET_SDR_WHITE_LEVEL = 11
_GET_ADVANCED_COLOR_INFO_2 = 15
_MODE_HDR = 2

# Fixed-width wingdi.h layouts also allow offline tests on non-Windows hosts.
_U32 = ct.c_uint32


class _Luid(ct.Structure):
    _fields_ = [("low", _U32), ("high", ct.c_int32)]


class _Source(ct.Structure):
    _fields_ = [
        ("adapter", _Luid), ("id", _U32), ("mode_index", _U32), ("status", _U32),
    ]


class _Target(ct.Structure):
    _fields_ = [
        ("adapter", _Luid), ("id", _U32), ("mode_index", _U32),
        ("technology", _U32), ("rotation", _U32), ("scaling", _U32),
        ("refresh_rate", _U32 * 2), ("scanline", _U32),
        ("available", ct.c_int32), ("status", _U32),
    ]


class _Path(ct.Structure):
    _fields_ = [("source", _Source), ("target", _Target), ("flags", _U32)]


# QueryDisplayConfig requires a DISPLAYCONFIG_MODE_INFO array. Its 16-byte
# header and 48-byte union are unused here, but require 8-byte alignment.
_Mode = ct.c_uint64 * 8


class _Header(ct.Structure):
    _fields_ = [("type", _U32), ("size", _U32), ("adapter", _Luid), ("id", _U32)]


class _SourceName(ct.Structure):
    _fields_ = [("header", _Header), ("name", ct.c_uint16 * 32)]


class _Color(ct.Structure):
    _fields_ = [("header", _Header), ("flags", _U32), ("encoding", _U32), ("bits", _U32)]


class _Color2(_Color):
    _fields_ = [("active_mode", _U32)]


class _WhiteLevel(ct.Structure):
    _fields_ = [("header", _Header), ("level", _U32)]


@lru_cache(maxsize=1)
def _user32():
    if os.name != "nt":
        return None
    api = ct.WinDLL("user32")
    count_ptr = ct.POINTER(_U32)
    api.GetDisplayConfigBufferSizes.argtypes = [_U32, count_ptr, count_ptr]
    api.QueryDisplayConfig.argtypes = [
        _U32, count_ptr, ct.POINTER(_Path), count_ptr, ct.POINTER(_Mode), ct.c_void_p,
    ]
    api.DisplayConfigGetDeviceInfo.argtypes = [ct.POINTER(_Header)]
    for func in (api.GetDisplayConfigBufferSizes, api.QueryDisplayConfig, api.DisplayConfigGetDeviceInfo):
        func.restype = ct.c_int32
    return api


def _active_paths(api) -> list[_Path]:
    # Displays can be plugged in between the size and data queries.
    for _ in range(3):
        n, m = _U32(), _U32()
        flags = _QDC_ONLY_ACTIVE_PATHS
        if api.GetDisplayConfigBufferSizes(flags, ct.byref(n), ct.byref(m)) or not n.value:
            return []
        paths = (_Path * n.value)()
        modes = (_Mode * m.value)()
        result = api.QueryDisplayConfig(flags, ct.byref(n), paths, ct.byref(m), modes, None)
        if result != _ERROR_INSUFFICIENT_BUFFER:
            return paths[:n.value] if result == 0 else []
    return []


def _read(api, endpoint, kind, packet) -> bool:
    packet.header = _Header(kind, ct.sizeof(packet), endpoint.adapter, endpoint.id)
    return api.DisplayConfigGetDeviceInfo(ct.byref(packet.header)) == 0


def _hdr_enabled(api, target: _Target) -> bool:
    color = _Color2()
    if _read(api, target, _GET_ADVANCED_COLOR_INFO_2, color):
        # HDR can be supported or selected by the user yet inactive.
        return color.active_mode == _MODE_HDR

    # Older Windows reports only advancedColorEnabled, wideColorEnforced
    # and advancedColorForceDisabled. Exclude enforced wide gamut (SDR).
    legacy = _Color()
    if not _read(api, target, _GET_ADVANCED_COLOR_INFO, legacy):
        return False
    return bool(legacy.flags & 0x02) and not (legacy.flags & 0x0C)


def get_hdr_info(device: str) -> HdrInfo:
    """Match MonitorInfo.device to its active path. Unavailable displays default to SDR."""
    if not device:
        return HdrInfo()
    try:
        api = _user32()
        if api is None:
            return HdrInfo()
        wanted = device.removeprefix("\\\\.\\").casefold()
        for path in _active_paths(api):
            source = _SourceName()
            if not path.target.available or not _read(api, path.source, _GET_SOURCE_NAME, source):
                continue
            name = bytes(source.name).decode("utf-16-le", errors="replace").split("\0", 1)[0]
            if name.removeprefix("\\\\.\\").casefold() != wanted:
                continue
            if not _hdr_enabled(api, path.target):
                return HdrInfo()
            white = _WhiteLevel()
            if _read(api, path.target, _GET_SDR_WHITE_LEVEL, white):
                # DISPLAYCONFIG_SDR_WHITE_LEVEL uses 1000 units per 80 nits.
                nits = white.level * 80.0 / 1000.0
                if 0 < nits <= 10000:
                    return HdrInfo(True, nits)
            return HdrInfo(enabled=True)
    except (AttributeError, OSError):
        # The display APIs may be unavailable in a noninteractive session.
        pass
    return HdrInfo()
