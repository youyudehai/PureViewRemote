"""Encrypted, per-installation change sets for the OneDrive device directory.

Keep one record per edited device in each writer's file, including removals.
Only publish local edits. Re-publishing the entire merged view would give
other writers' edits a new tie-breaker every time a replica synchronized.
"""

from __future__ import annotations

import base64
import json
import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from cloud_errors import UserSyncError
from device_history import device_id


_HEADER = b"PVLT\x01"
_NONCE = 12
_MAX_BYTES = 65536
_MAX_FILES = 64
_MAX_SEQ = (1 << 63) - 1
_NAME = re.compile(r"pv1-[0-9a-f]{32}\.pvault")
_INVALID = "设备列表格式无效，请检查文件和软件版本。"
_BAD_KEY = "请输入完整的 32 位同步密钥。"
Records = dict[str, dict]


def new_key() -> str:
    """A random 160-bit directory key, independent of connection credentials."""
    return clean_key(base64.b32encode(secrets.token_bytes(20)).decode("ascii"))


def clean_key(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > 128:
        raise UserSyncError(_BAD_KEY)
    compact = re.sub(r"[-\s]", "", value).upper()
    if not re.fullmatch(r"[A-Z2-7]{32}", compact):
        raise UserSyncError(_BAD_KEY)
    return "-".join(compact[i:i + 4] for i in range(0, 32, 4))


def _cipher(key: str) -> AESGCM:
    seed = base64.b32decode(clean_key(key).replace("-", ""))
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                       info=b"PureViewRemote/device-directory/v1").derive(seed))


def _validate(did: str, row: dict) -> None:
    if not did or device_id(did) != did:
        raise UserSyncError("设备码无效，请检查设备列表。")
    if not isinstance(row, dict) or row.keys() != {"seq", "label"}:
        raise UserSyncError(_INVALID)
    seq, label = row["seq"], row["label"]
    if type(seq) is not int or not 1 <= seq <= _MAX_SEQ:
        raise UserSyncError(_INVALID)
    if label is not None and (not isinstance(label, str) or not 1 <= len(label) <= 32
                              or not label.isprintable() or label.strip() != label):
        raise UserSyncError("设备名称需为 1 至 32 个可显示的字符。")


def _check(records: Records) -> None:
    if not isinstance(records, dict):
        raise UserSyncError(_INVALID)
    for did, row in records.items():
        _validate(did, row)


def change(records: Records, did: str, label: str | None) -> Records:
    """Apply one explicit edit to the current merged view. None is a deletion."""
    _check(records)
    seq = max((row["seq"] for row in records.values()), default=0) + 1
    row = {"seq": seq, "label": label.strip() if isinstance(label, str) else label}
    _validate(did, row)
    updated = {k: v.copy() for k, v in records.items()}
    updated[did] = row
    return updated


def devices(records: Records) -> dict[str, str]:
    _check(records)
    return {did: row["label"] for did, row in sorted(records.items()) if row["label"] is not None}


def seal(key: str, writer: str, records: Records) -> bytes:
    """Serialize only allowlisted fields and authenticate the original filename."""
    if not isinstance(writer, str) or not re.fullmatch(r"[0-9a-f]{32}", writer):
        raise UserSyncError(_INVALID)
    _check(records)
    plain = json.dumps(records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(_HEADER) + _NONCE + len(plain) + 16 > _MAX_BYTES:
        raise UserSyncError("设备列表文件超过 64 KiB，无法写入。")
    nonce = secrets.token_bytes(_NONCE)
    aad = _HEADER + f"pv1-{writer}.pvault".encode("ascii")
    return _HEADER + nonce + _cipher(key).encrypt(nonce, plain, aad)


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise UserSyncError(_INVALID)
    return result


def _open(cipher: AESGCM, name: str, blob: bytes) -> Records:
    start = len(_HEADER) + _NONCE
    if (not isinstance(blob, bytes) or not start + 16 < len(blob) <= _MAX_BYTES
            or not blob.startswith(_HEADER)):
        raise UserSyncError(_INVALID)
    try:
        plain = cipher.decrypt(blob[len(_HEADER):start], blob[start:], _HEADER + name.encode("ascii"))
        records = json.loads(plain.decode("utf-8"), object_pairs_hook=_unique)
    except InvalidTag:
        raise UserSyncError("无法验证设备列表，请检查同步密钥是否一致，或文件是否损坏。") from None
    except (ValueError, RecursionError):
        raise UserSyncError(_INVALID) from None
    _check(records)
    return records


def merge(key: str, blobs: dict[str, bytes]) -> Records:
    """Newest counter wins. Ties prefer deletion, then the larger writer ID."""
    if not isinstance(blobs, dict) or len(blobs) > _MAX_FILES:
        raise UserSyncError("设备列表文件无效或超过 64 个。")
    if any(not isinstance(name, str) or not _NAME.fullmatch(name) for name in blobs):
        raise UserSyncError(_INVALID)
    cipher = _cipher(key)
    merged = {}
    # Ascending writer ID and >= resolve ties independently of OneDrive order.
    for name in sorted(blobs):
        for did, row in _open(cipher, name, blobs[name]).items():
            prev = merged.get(did)
            if prev is None or (row["seq"], row["label"] is None) >= (prev["seq"], prev["label"] is None):
                merged[did] = row
    return merged
