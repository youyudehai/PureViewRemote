"""A versioned, per-user home for the EasyTier files in a Windows one-file build."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import hashlib
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading


_REQUIRED = {"easytier-core.exe", "easytier-cli.exe", "wintun.dll"}
_ALLOWED = _REQUIRED | {"packet.dll", "version.txt"}
_LOCK = threading.Lock()
_fixed_path: bool | None = None


def using_fixed_path() -> bool | None:
    """Diagnostics must not install or hash files from a GUI callback."""
    return _fixed_path


def process_elevated() -> bool | None:
    """Check the current process token, independently of admin group membership."""
    if sys.platform != "win32":
        return None
    try:
        api = ctypes.WinDLL("advapi32", winmode=0x800)
        elevated, length = ctypes.c_uint32(), ctypes.c_uint32()
        if api.GetTokenInformation(
            ctypes.c_void_p(-4), 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(length)
        ):  # GetCurrentProcessToken(), TokenElevation
            return bool(elevated.value)
    except (OSError, AttributeError):
        pass
    return None


def _local_appdata() -> Path | None:
    # An elevated process must never run executables from a writable user profile.
    if process_elevated() is not False:
        return None

    # Resolve the current user's folders independently of inherited environment
    # variables. Avoid removable, redirected or network locations.
    system32 = 0x800  # LOAD_LIBRARY_SEARCH_SYSTEM32
    shell = ctypes.WinDLL("shell32", winmode=system32)

    def folder(csidl: int) -> Path:
        buf = ctypes.create_unicode_buffer(260)
        if shell.SHGetFolderPathW(None, csidl | 0x4000, None, 0, buf):  # DONT_VERIFY
            raise OSError("Windows user folder unavailable")
        return Path(buf.value)

    local, profile = folder(0x1C), folder(0x28)  # LOCAL_APPDATA, PROFILE
    if (not profile.is_absolute() or not profile.name or profile.anchor.startswith(("\\", "//"))
            or local != profile / "AppData" / "Local"):
        return None
    drive_type = ctypes.WinDLL("kernel32", winmode=system32).GetDriveTypeW
    return local if drive_type(local.anchor) == 3 else None  # DRIVE_FIXED


def _plain(path: Path, *, directory: bool = True) -> None:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (directory and not stat.S_ISDIR(info.st_mode))
            or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size))):
        raise OSError("Unsafe EasyTier component path")


def _check_tree(path: Path) -> None:
    if (not path.is_absolute() or not path.name or path.anchor.startswith(("\\", "//"))
            or any(":" in part or part.rstrip(" .") != part for part in path.parts[1:])):
        raise OSError("Expected an absolute local folder")
    for part in (*reversed(path.parents), path):
        _plain(part)


def _fingerprint(folder: Path, *, source: bool = False) -> tuple[str, list[str]]:
    _plain(folder)
    names = [p.name for p in folder.iterdir()]
    selected = sorted(n for n in names if n.isascii() and n.lower() in _ALLOWED)
    keys = {n.lower() for n in selected}
    if (not _REQUIRED <= keys or len(keys) != len(selected)
            or (not source and len(names) != len(selected))):
        raise OSError("Unexpected EasyTier components")
    digest = hashlib.sha256()
    for name in selected:
        path = folder / name
        _plain(path, directory=False)
        with path.open("rb") as stream:
            digest.update(name.encode("ascii") + b"\0")
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest(), selected


def _publish(source: Path, dest: Path, names: list[str]) -> None:
    # A sibling directory keeps the rename on one volume. Windows rename
    # cannot overwrite another process's winning directory.
    stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=dest.parent))
    published = False
    try:
        for name in names:
            with (source / name).open("rb") as src, (stage / name).open("xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        if _fingerprint(stage)[0] != dest.name:
            raise OSError("EasyTier copy verification failed")
        try:
            stage.rename(dest)
            published = True
        except OSError:
            # A concurrent first start may have published first. Verify that
            # directory exactly as we would an installation on a later launch.
            if _fingerprint(dest)[0] != dest.name:
                raise
    finally:
        if not published:
            shutil.rmtree(stage, ignore_errors=True)


@lru_cache(maxsize=1)
def _select(bundled: Path) -> Path:
    try:
        local = _local_appdata()
        if local is None:
            return bundled
        _check_tree(local)
        _check_tree(bundled)
        digest, names = _fingerprint(bundled, source=True)
        parent = local
        for component in ("PureViewRemote", "runtime", "easytier"):
            parent /= component
            try:
                parent.mkdir()
            except FileExistsError:
                pass
            _plain(parent)
        dest = parent / digest
        try:
            dest.lstat()
        except FileNotFoundError:
            _publish(bundled, dest, names)
        else:
            if _fingerprint(dest)[0] != digest:
                return bundled
        return dest
    except (OSError, ValueError, AttributeError, ctypes.ArgumentError):
        # Never repair, overwrite or remove a suspect version in place.
        return bundled


def stable_mesh_dir(bundled: Path) -> Path:
    """Verify once per process, including on cache hits from an earlier launch."""
    global _fixed_path
    if (sys.platform != "win32" or not getattr(sys, "frozen", False)
            or not getattr(sys, "_MEIPASS", None)
            or bundled != Path(sys._MEIPASS) / "bin" / "easytier"):
        return bundled
    # lru_cache alone can compute the first miss concurrently on two threads.
    with _LOCK:
        folder = _select(bundled)
        _fixed_path = folder != bundled
        return folder
