"""Download a verified Windows release, then hand off to the bundled local updater."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

from paths import is_frozen, RESOURCE_DIR
from version_info import FILE_VERSION, PRODUCT_NAME, VERSION

_UNINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PureViewRemote_is1"
_MAX_EXE = 512 * 1024 * 1024
_STAGE = re.compile(r"\.pv-update-[0-9a-f]{24}")
_HELPER = "pv_apply.exe"
_PACKAGE = "package.bin"
_READY = "PUREVIEW_UPDATE_STAGE"
# Stage paths and trusted hashes are never loaded from a preference or command line.
_pending: dict[Path, str] = {}


def _registered(refresh=False):
    if sys.platform != "win32" or not is_frozen():
        return False
    import winreg
    exe = Path(sys.executable).resolve()
    if exe.name.lower() != "pureviewremote.exe":
        return False
    flags = winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY
    if refresh:
        flags |= winreg.KEY_SET_VALUE
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _UNINSTALL, 0, flags) as key:
            directory, kind = winreg.QueryValueEx(key, "InstallLocation")
            if kind != winreg.REG_SZ or not directory or Path(directory).resolve() != exe.parent:
                return False
            if refresh:
                winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, VERSION)
            return True
    except (OSError, ValueError):
        return False


def edition() -> str:
    if not is_frozen():
        return "源码版"
    return "安装版" if _registered() else "便携版"


def _target() -> Path:
    from mesh_runtime import process_elevated
    if sys.platform != "win32" or not is_frozen():
        raise RuntimeError("请在 Windows 正式版中更新。")
    if process_elevated() is not False:
        raise RuntimeError("请用普通权限打开程序后更新。")
    exe = Path(sys.executable)
    if exe.suffix.lower() != ".exe" or not exe.is_file() or exe != exe.resolve() or str(exe).startswith("\\\\"):
        raise RuntimeError("请将程序放在本机可写目录后更新。")
    return exe


class _AssetsOnly(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlsplit(newurl)
        if url.scheme != "https" or url.netloc not in (
                "release-assets.githubusercontent.com", "objects.githubusercontent.com"):
            raise ValueError("更新下载地址不受信任。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _asset(tag: str):
    from windows_update import _version, _windows_tag, _REPO, _EXE, _NoRedirect, download_url
    if _version(tag) <= FILE_VERSION:
        raise ValueError("没有可安装的更高版本。")
    url = f"https://api.github.com/repos/{_REPO}/releases/tags/{tag}"
    request = urllib.request.Request(url, headers={
        "User-Agent": "PureViewRemote-Windows", "Accept": "application/vnd.github+json",
    })
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=10) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError("无法确认更新来源。")
        data = response.read(512 * 1024 + 1)
    if len(data) > 512 * 1024:
        raise ValueError("无法确认更新版本。")
    release = json.loads(data)
    if _windows_tag(release) != tag:
        raise ValueError("未找到对应的 Windows 正式版。")
    matches = [a for a in release["assets"] if isinstance(a, dict) and a.get("name") == _EXE]
    if len(matches) != 1:
        raise ValueError("更新附件不唯一。")
    asset = matches[0]
    digest = asset.get("digest")
    if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or asset["size"] > _MAX_EXE):
        raise ValueError("缺少有效的安装包校验信息。")
    return download_url(tag), asset["size"], digest[7:]


def _fetch(asset, path, progress, cancel):
    url, size, expected = asset
    if cancel.is_set():
        raise InterruptedError()
    request = urllib.request.Request(url, headers={"User-Agent": "PureViewRemote-Windows"})
    digest = hashlib.sha256()
    count, start = 0, time.monotonic()
    progress(0, size)
    with urllib.request.build_opener(_AssetsOnly()).open(request, timeout=20) as response:
        length = response.headers.get("Content-Length")
        if response.status != 200 or (length is not None and int(length) != size):
            raise ValueError("更新文件大小不符。")
        with path.open("xb") as file:
            while True:
                if cancel.is_set():
                    raise InterruptedError()
                if time.monotonic() - start > 1800:
                    raise TimeoutError("更新下载超时。")
                block = response.read(256 * 1024)
                if not block:
                    break
                count += len(block)
                if count > size:
                    raise ValueError("更新文件过大。")
                digest.update(block)
                file.write(block)
                progress(count, size)
            file.flush()
            os.fsync(file.fileno())
    if count != size or digest.hexdigest() != expected:
        raise ValueError("安装包 SHA-256 校验失败，已保留原版本。")


def _check_product(path, tag):
    # Check PE architecture and the product identity produced by build_exe.py.
    with path.open("rb") as file:
        header = file.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError("安装包不是有效的 Windows 程序。")
        file.seek(struct.unpack_from("<I", header, 60)[0])
        if file.read(6) != b"PE\0\0\x64\x86":
            raise ValueError("安装包不是 Windows x64 版本。")
    api = ctypes.WinDLL("version", winmode=0x800)
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not 0 < size <= 1024 * 1024:
        raise ValueError("安装包缺少版本信息。")
    blob = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(path), 0, size, blob):
        raise ValueError("无法读取安装包版本。")
    for field, expected in (("ProductName", PRODUCT_NAME), ("ProductVersion", tag[1:]),
                            ("OriginalFilename", "PureViewRemote.exe")):
        value, length = ctypes.c_void_p(), wintypes.UINT()
        key = "\\StringFileInfo\\040904B0\\" + field
        if (not api.VerQueryValueW(blob, key, ctypes.byref(value), ctypes.byref(length))
                or not value.value or length.value not in (len(expected), len(expected) + 1)
                or ctypes.wstring_at(value) != expected):
            raise ValueError("安装包名称或版本不匹配。")


def _cleanup(directory):
    # Only delete known staging files. Never traverse subdirectories or delete a backup.
    if not _STAGE.fullmatch(directory.name) or directory.resolve() != directory:
        return
    for name in (_PACKAGE, _HELPER, "started"):
        try:
            (directory / name).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        directory.rmdir()
    except OSError:
        pass


def download_update(tag: str, progress, cancel: threading.Event) -> Path:
    target = _target()
    asset = _asset(tag)
    directory = target.parent / (".pv-update-" + secrets.token_hex(12))
    directory.mkdir(mode=0o700)
    path = directory / _PACKAGE
    try:
        _fetch(asset, path, progress, cancel)
        _check_product(path, tag)
        if cancel.is_set():
            raise InterruptedError()
        _pending[path] = asset[2]
        return path
    except BaseException:
        _cleanup(directory)
        raise


def discard_update(staged: Path):
    if _pending.pop(staged, None):
        _cleanup(staged.parent)


def _handoff(directory, digest):
    # The helper gets a wait/query handle for this very process, never a user-
    # supplied destination. It can outlive the one-file Python bootloader.
    api = ctypes.WinDLL("kernel32", use_last_error=True, winmode=0x800)
    api.OpenProcess.restype = wintypes.HANDLE
    parent = api.OpenProcess(0x100000 | 0x1000, True, os.getpid())
    if not parent:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        start = subprocess.STARTUPINFO()
        start.lpAttributeList = {"handle_list": [parent]}
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
        env.pop(_READY, None)
        return subprocess.Popen([str(directory / _HELPER), str(parent), digest], cwd=directory,
                         startupinfo=start, close_fds=True, env=env,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    finally:
        api.CloseHandle(wintypes.HANDLE(parent))


def apply_update(staged: Path):
    digest = _pending.get(staged)
    if (not digest or staged.parent.parent != _target().parent or not staged.is_file()
            or staged.resolve() != staged or not _STAGE.fullmatch(staged.parent.name)):
        raise ValueError("更新文件已失效，请重新下载。")
    helper = staged.parent / _HELPER
    with (RESOURCE_DIR / "bin" / "update" / _HELPER).open("rb") as src, helper.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    _handoff(staged.parent, digest)
    _pending.pop(staged, None)


def confirm_startup():
    """Called after the replacement GUI has reached its event loop."""
    token = os.environ.pop(_READY, "")
    if not is_frozen() or not _STAGE.fullmatch(token):
        return
    directory = Path(sys.executable).resolve().parent / token
    if not directory.is_dir() or directory.resolve() != directory:
        return
    try:
        (directory / "started").touch(exist_ok=False)
    except OSError:
        return
    _registered(refresh=True)

    def clean():
        # The helper owns previous.exe until it has observed this signal.
        for _ in range(60):
            time.sleep(0.5)
            if not (directory / "previous.exe").exists():
                _cleanup(directory)
                if not directory.exists():
                    break

    threading.Thread(target=clean, name="Update-cleanup", daemon=True).start()
