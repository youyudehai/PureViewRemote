"""The only two directories exposed by PureView file exchange."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import unicodedata

CHUNK = 65536
WINDOW = 8
MAX_BYTES = 8 * 1024**3
LIMIT = 200
INBOX = "接收"
OUTBOX = "发送"
_ROOT = Path.home() / "PureView Remote"


class FileIssue(Exception):
    """A message safe to show to either peer, never contains local paths."""


def checked_name(name):
    if (not isinstance(name, str) or not name or name[0] in ". " or name[-1] in ". "
            or any(c in '<>:"/\\|?*' or unicodedata.category(c).startswith("C") for c in name)
            or len(name.encode()) > 220
            or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:LPT|COM)[0-9¹²³]", name.partition(".")[0].rstrip(), re.I)
            or name.lower().endswith((".part", ".lnk", ".url", ".scf", ".library-ms", ".search-ms"))):
        raise FileIssue("文件名不适用于 Windows，或属于不支持的快捷方式")
    return name


def checked_size(size):
    if type(size) is not int or not 0 <= size <= MAX_BYTES:
        raise FileIssue("文件大小无效或超过 8 GB")
    return size


def _redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def folder(which):
    if which not in (INBOX, OUTBOX):
        raise FileIssue("请使用专用收发文件夹")
    for path in (_ROOT, _ROOT / which):
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if _redirected(info) or not stat.S_ISDIR(info.st_mode):
            raise FileIssue("收发目录必须是本机普通文件夹")
    return path


def _outgoing(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _redirected(info)
            and not getattr(info, "st_file_attributes", 0) & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM))


def available():
    files = []
    with os.scandir(folder(OUTBOX)) as entries:
        for entry in entries:
            try:
                name = checked_name(entry.name)
                # On Windows DirEntry.stat can report st_nlink as 0.
                # Query the path itself before admitting a single-link file.
                info = Path(entry.path).lstat()
                if not _outgoing(info):
                    continue
                size = checked_size(info.st_size)
            except (FileIssue, OSError):
                continue
            files.append(dict(name=name, size=size))
            if len(files) > LIMIT:
                break
    return dict(type="list", files=sorted(files[:LIMIT], key=lambda item: item["name"].casefold()),
                more=len(files) > LIMIT)


def open_outgoing(name, size):
    # Match the exact directory entry to exclude Windows short-name aliases.
    name, size = checked_name(name), checked_size(size)
    path = folder(OUTBOX) / name
    with os.scandir(path.parent) as entries:
        if not any(item.name == name for item in entries):
            raise FileIssue("文件已移走，请刷新列表")
    before = path.lstat()
    if not _outgoing(before) or before.st_size != size:
        raise FileIssue("文件已更改或无法发送，请刷新列表")
    stream = path.open("rb")
    try:
        current = os.fstat(stream.fileno())
        if not _outgoing(current) or not os.path.samestat(current, before):
            raise FileIssue("文件已更改，请重新选择")
        return stream
    except BaseException:
        stream.close()
        raise


def _publish(temp, dest):
    if os.name == "nt":
        # Windows rename refuses to overwrite.
        os.rename(temp, dest)
    else:
        os.link(temp, dest)


class Incoming:
    """Stage in the destination directory, then atomically publish a verified file."""

    def __init__(self, name, size):
        self.name, self.size = checked_name(name), checked_size(size)
        self.directory = folder(INBOX)
        if shutil.disk_usage(self.directory).free < size + 16 * 1024**2:
            raise FileIssue("接收文件夹所在磁盘空间不足")
        self.stream = tempfile.NamedTemporaryFile(dir=self.directory, prefix=".pv-", suffix=".part", delete=False)
        self.temp = Path(self.stream.name)
        self.digest = hashlib.sha256()
        self.count = 0

    def write(self, data):
        if (not isinstance(data, bytes) or not data
                or len(data) != min(self.size - self.count, CHUNK)):
            raise FileIssue("文件分块或大小不匹配，已取消传输")
        self.stream.write(data)
        self.digest.update(data)
        self.count += len(data)

    def commit(self, digest):
        if (self.count != self.size or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or not hmac.compare_digest(digest, self.digest.hexdigest())):
            raise FileIssue("文件校验失败，已取消保存")
        self.stream.close()
        folder(INBOX)
        info = self.temp.lstat()
        if not _outgoing(info) or info.st_size != self.size:
            raise FileIssue("临时文件已变化，已取消保存")
        if os.name == "nt":
            # Preserve Windows origin warnings, including for executables.
            with open(str(self.temp) + ":Zone.Identifier", "wb") as mark:
                mark.write(b"[ZoneTransfer]\r\nZoneId=3\r\n")
        candidate = self.directory / self.name
        for number in range(1000):
            dest = (candidate if not number else
                    candidate.with_name(f"{candidate.stem} ({number}){candidate.suffix}"))
            try:
                _publish(self.temp, dest)
                return dest.name
            except FileExistsError:
                continue
        raise FileIssue("同名文件过多，请先整理接收文件夹")

    def close(self):
        try:
            self.stream.close()
        finally:
            self.temp.unlink(missing_ok=True)


@contextmanager
def receive(name, size):
    target = Incoming(name, size)
    try:
        yield target
    finally:
        target.close()
