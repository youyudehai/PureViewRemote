"""Separate account and encrypted device directories in user-selected folders."""
from __future__ import annotations

import os
from pathlib import Path, PurePath, PureWindowsPath
import re
import stat
import tempfile

from cloud_errors import UserSyncError


_RECORD = re.compile(r"pv1-[0-9a-f]{32}\.pvault")
# OneDrive may add a computer name or " (1)" before the extension. Treat case
# variants as conflicts too, since Windows can replace them case-insensitively.
_COPY = re.compile(r"pv1-[0-9a-f]{32}(?:[- _.(].*)?\.pvault", re.IGNORECASE | re.ASCII)
_ACCOUNT_RECORD = re.compile(r"pva1-[0-9a-f]{32}\.pvlist")
_ACCOUNT_COPY = re.compile(r"pva1-[0-9a-f]{32}(?:[- _.(].*)?\.pvlist", re.IGNORECASE | re.ASCII)
_LIMIT = 64
_MAX_BYTES = 65536
_UNLINKED = "未找到已登录的 OneDrive 文件夹。请检查登录状态并重新选择账户。"
_UNSAFE = "同步目录中存在不安全的链接或文件类型。请检查后重试。"
_CONFLICT = "同步目录存在设备列表冲突副本。请先备份并处理冲突，再重新同步。"
_CHANGED = "设备列表文件正在变化，请稍后重新同步。"
_OVERSIZE = "设备列表文件超过 64 KiB，已停止同步。"
_TOO_MANY = "设备列表文件超过 64 个，已停止同步。"


def _redirect(info: os.stat_result) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    if not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    # IO_REPARSE_TAG_CLOUD and CLOUD_1 through CLOUD_F, OneDrive and legacy
    # file placeholders hydrate in place. Never follow junctions or other tags.
    tag = getattr(info, "st_reparse_tag", 0)
    return (tag & 0xFFFF0FFF) != 0x9000001A and tag not in (0x80000021, 0x80000015)


def _directory(path: Path) -> os.stat_result:
    info = path.lstat()
    if _redirect(info) or not stat.S_ISDIR(info.st_mode):
        raise UserSyncError(_UNSAFE)
    return info


def _registry_roots():
    try:
        import winreg
    except ImportError:
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\OneDrive\Accounts") as accounts:
            for i in range(winreg.QueryInfoKey(accounts)[0]):
                try:
                    with winreg.OpenKey(accounts, winreg.EnumKey(accounts, i)) as account:
                        value, kind = winreg.QueryValueEx(account, "UserFolder")
                        if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                            yield os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else value
                except OSError:
                    continue
    except OSError:
        return


def discover_roots() -> list[Path]:
    """Existing login folders only. Do not fall back to a guessed home directory."""
    roots = []
    env = (os.environ.get(k) for k in ("OneDriveConsumer", "OneDriveCommercial", "OneDrive"))
    for value in (*env, *_registry_roots()):
        if not value:
            continue
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts or path in roots:
            continue
        try:
            for part in (*reversed(path.parents), path):
                _directory(part)
        except (OSError, UserSyncError, ValueError):
            continue
        roots.append(path)
    return roots


def _record_info(path: Path) -> os.stat_result:
    info = path.lstat()
    if _redirect(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise UserSyncError(_UNSAFE)
    if info.st_size > _MAX_BYTES:
        raise UserSyncError(_OVERSIZE)
    return info


def _inventory(folder: Path, record: re.Pattern, copy: re.Pattern) -> dict[str, os.stat_result]:
    files = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            name = entry.name
            if record.fullmatch(name):
                if len(files) >= _LIMIT:
                    raise UserSyncError(_TOO_MANY)
                files[name] = _record_info(folder / name)
            elif copy.fullmatch(name):
                raise UserSyncError(_CONFLICT)
    return files


def _check_stable(before: os.stat_result | None, after: os.stat_result | None) -> None:
    if before is None and after is None:
        return
    if (before is None or after is None or not os.path.samestat(before, after)
            or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns):
        raise UserSyncError(_CHANGED, retryable=True)


class _RecordFolder:
    def __init__(self, root: str | Path, *, account: bool):
        self._record, self._copy = (_ACCOUNT_RECORD, _ACCOUNT_COPY) if account else (_RECORD, _COPY)
        self.root = Path(root)
        # A user may have shared their existing encrypted subfolder. Never put
        # the account-only directory inside that legacy sharing boundary.
        self._folder = self.root / ("PureView Remote - Account" if account else "PureView Remote")
        self._seen: dict[str, os.stat_result] | None = None
        self._check_root()

    def _check_root(self) -> None:
        raise NotImplementedError

    def _inventory(self):
        return _inventory(self._folder, self._record, self._copy)

    def _verify_folder(self, original: os.stat_result) -> None:
        if not os.path.samestat(original, _directory(self._folder)):
            raise UserSyncError(_CHANGED, retryable=True)

    def read_all(self) -> dict[str, bytes]:
        self._check_root()
        try:
            try:
                original = _directory(self._folder)
            except FileNotFoundError:
                self._seen = {}
                return {}
            files = self._inventory()
            self._verify_folder(original)
            records = {}
            for name, info in files.items():
                path = self._folder / name
                with path.open("rb") as handle:
                    if not os.path.samestat(info, os.fstat(handle.fileno())):
                        raise UserSyncError(_CHANGED, retryable=True)
                    data = handle.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise UserSyncError(_OVERSIZE)
                if len(data) != info.st_size:
                    raise UserSyncError(_CHANGED, retryable=True)
                _check_stable(info, _record_info(path))
                records[name] = data
            self._verify_folder(original)
            self._seen = files
            return records
        except OSError:
            raise UserSyncError("无法读取设备目录，请检查网络、权限和文件下载状态。", retryable=True) from None

    def put(self, name: str, data: bytes) -> None:
        if not isinstance(name, str) or not self._record.fullmatch(name) or not isinstance(data, bytes) or not data:
            raise UserSyncError("设备目录文件名或内容格式无效。")
        if len(data) > _MAX_BYTES:
            raise UserSyncError(_OVERSIZE)
        self._check_root()
        try:
            # Never create a missing login root or restore an unlinked account.
            try:
                original = _directory(self._folder)
            except FileNotFoundError:
                self._folder.mkdir()
                original = _directory(self._folder)
            files = self._inventory()
            # Different writers own different files. Only this writer must
            # still match what was read before the user edited the directory.
            if self._seen is not None:
                _check_stable(self._seen.get(name), files.get(name))
            if name not in files and len(files) >= _LIMIT:
                raise UserSyncError(_TOO_MANY)
            self._verify_folder(original)
            temp = tempfile.NamedTemporaryFile(dir=self._folder, prefix=".pv-", suffix=".tmp", delete=False)
            try:
                with temp:
                    self._verify_folder(original)
                    temp.write(data)
                    temp.flush()
                    os.fsync(temp.fileno())
                    written = os.fstat(temp.fileno())
                self._check_root()
                self._verify_folder(original)
                current = self._inventory()
                if name not in current and len(current) >= _LIMIT:
                    raise UserSyncError(_TOO_MANY)
                _check_stable(files.get(name), current.get(name))
                if not os.path.samestat(written, _record_info(Path(temp.name))):
                    raise UserSyncError(_CHANGED, retryable=True)
                os.replace(temp.name, self._folder / name)
                if self._seen is not None:
                    self._seen[name] = _record_info(self._folder / name)
            except BaseException:
                try:
                    self._verify_folder(original)
                    Path(temp.name).unlink(missing_ok=True)
                except (OSError, UserSyncError):
                    pass
                raise
        except OSError:
            raise UserSyncError("无法写入设备目录，请检查权限、空间和同步状态。", retryable=True) from None


class FolderStore(_RecordFolder):
    """Registered Windows OneDrive roots. Preserve the v1.6 namespace by default."""
    def __init__(self, root: str | Path, *, account: bool = False):
        super().__init__(root, account=account)

    def put_mobile(self, record):
        from mobile_pairing import MobileRecord

        if self._record is not _ACCOUNT_RECORD or not isinstance(record, MobileRecord):
            raise UserSyncError("手机配对文件只能写入账号目录。")
        # Keep the account inventory, comparison state and 64-file limit
        # isolated. Only read the exact device's file, never another link.
        mobile = FolderStore(self.root, account=True)
        mobile._record = re.compile(re.escape(record.name))
        mobile._copy = record.copy_pattern
        if record.needs_update(mobile.read_all().get(record.name)):
            mobile.put(record.name, record.payload)

    def _check_root(self) -> None:
        if not self.root.is_absolute() or ".." in self.root.parts or self.root not in discover_roots():
            raise UserSyncError(_UNLINKED)
        try:
            _directory(self.root)
        except (OSError, ValueError):
            raise UserSyncError(_UNLINKED) from None


def _valid_key_root(root: PurePath) -> bool:
    if not root.is_absolute() or ".." in root.parts:
        return False
    if isinstance(root, PureWindowsPath):
        if root.drive.startswith(("\\\\?\\", "\\\\.\\")):
            return False
        if any(":" in part or part.endswith((" ", ".")) for part in root.parts[1:]):
            return False
    return True


class KeyFolderStore(_RecordFolder):
    """An explicitly selected existing local or SMB folder, without OneDrive discovery."""
    def __init__(self, root: str | Path):
        super().__init__(root, account=False)

    def _check_root(self) -> None:
        # User selection is local configuration. Never resolve a path from a synced record.
        if not _valid_key_root(self.root):
            raise UserSyncError("请选择有效的本机或共享文件夹。")
        try:
            for part in (*reversed(self.root.parents), self.root):
                _directory(part)
        except (OSError, ValueError):
            raise UserSyncError("无法访问所选文件夹，请检查网络、路径和权限。", retryable=True) from None

    def _verify_folder(self, original: os.stat_result) -> None:
        self._check_root()
        super()._verify_folder(original)
