"""Unified resource (read-only) and persistent data (writable) paths for source & frozen single-EXE."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def get_resource_dir() -> Path:
    """Directory containing bundled read-only assets (web/, bin/easytier/, bin/ffmpeg/)."""
    if is_frozen():
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent


def get_data_dir() -> Path:
    """Writable directory for persistent config.json, certs/, history, and logs."""
    if is_frozen():
        candidates = []
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "PureViewRemote")
        candidates.append(Path(sys.executable).resolve().parent / "PureViewRemote_Data")
        candidates.append(Path.home() / "PureViewRemote")
        for d in candidates:
            try:
                d.mkdir(parents=True, exist_ok=True)
                probe = d / ".write_test"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink(missing_ok=True)
                return d
            except Exception:
                continue
    return Path(__file__).resolve().parent


RESOURCE_DIR = get_resource_dir()
DATA_DIR = get_data_dir()


def get_ffmpeg_exe() -> str:
    """Locate bundled ffmpeg.exe in frozen EXE or fall back to imageio-ffmpeg."""
    bundled = RESOURCE_DIR / "bin" / "ffmpeg" / "ffmpeg.exe"
    if bundled.is_file():
        return str(bundled)
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def get_hdr_helper() -> Path:
    """The source build is optional. The Windows single-file release always includes it."""
    if is_frozen():
        return RESOURCE_DIR / "bin" / "hdr" / "hdr_capture.exe"
    return RESOURCE_DIR / "build" / "hdr_capture.exe"


def get_nvenc_helper() -> Path:
    """Only execute our adjacent, packaged helper; never search PATH."""
    if is_frozen():
        return RESOURCE_DIR / "bin" / "nvenc" / "nv_encode.exe"
    return RESOURCE_DIR / "build" / "nv_encode.exe"
