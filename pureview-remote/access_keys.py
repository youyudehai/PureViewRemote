"""Challenge signatures for device approval, password and same-account access."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
import re
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from paths import DATA_DIR


def password_key(password: str, device_id: str) -> Ed25519PrivateKey:
    """Only the host setup screen and the signing client ever need the password."""
    if not password or not _valid_id(device_id):
        raise ValueError("无效的连接密码或设备码")
    salt = ("PureViewRemote/password/v1/" + device_id).encode("utf-8")
    seed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000, dklen=32)
    return Ed25519PrivateKey.from_private_bytes(seed)


def password_pin(private_key: Ed25519PrivateKey) -> str:
    # Controllers need the same mesh credentials before an internet connection
    # exists. Knowledge of the mesh pairing code does not grant signing rights.
    return hmac.digest(private_key.private_bytes_raw(), b"PureViewRemote/mesh/v1", "sha256").hex()[:16]


def public_key_hex(private_key: Ed25519PrivateKey) -> str:
    return private_key.public_key().public_bytes_raw().hex()


def valid_public_key(value: object) -> bool:
    return (isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None
            and value not in ("0" * 64, "01" + "00" * 31))


def validate_account_options(account_mode: bool, account_trust: dict[str, str] | None = None,
                             account_resume: bool = False) -> None:
    """Validate the launcher's enrollment or resume request on both ends of the pipe."""
    if type(account_resume) is not bool or ((account_resume or account_trust is not None) and not account_mode):
        raise ValueError("信任设备仅适用于同账号连接。")
    if account_trust is None:
        return
    if (account_resume or not isinstance(account_trust, dict)
            or set(account_trust) != {"trust_key", "trust_sig"}
            or not valid_public_key(account_trust["trust_key"])
            or not isinstance(account_trust["trust_sig"], str)
            or not re.fullmatch("[0-9a-f]{128}", account_trust["trust_sig"])):
        raise ValueError("无效的信任设备凭据。")


def fingerprint(public_key: str) -> str:
    digest = hashlib.sha256(bytes.fromhex(public_key)).hexdigest()[:16].upper()
    return " ".join(digest[i:i+4] for i in range(0, 16, 4))


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch("[A-Z0-9]{4,32}", value) is not None


def _message(mode: str, device_id: str, nonce: str) -> bytes:
    if (mode not in ("device", "password", "account", "files-device", "files-password") or not _valid_id(device_id)
            or not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{64}", nonce)):
        raise ValueError("Invalid authentication challenge")
    return f"PureViewRemote/v1|{mode}|{device_id}|{nonce}".encode("utf-8")


def sign_challenge(private_key: Ed25519PrivateKey, mode: str, device_id: str, nonce: str) -> str:
    return private_key.sign(_message(mode, device_id, nonce)).hex()


def verify_signature(public_key: str, mode: str, device_id: str, nonce: str, signature: str) -> bool:
    if (not valid_public_key(public_key) or not isinstance(signature, str)
            or not re.fullmatch("[0-9a-f]{128}", signature)):
        return False
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        key.verify(bytes.fromhex(signature), _message(mode, device_id, nonce))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    """Use the current Windows user's DPAPI vault, without machine-wide access."""
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    local_free = ctypes.WinDLL("kernel32").LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(Blob)]
    fn.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.addressof(buf))
    dest = Blob()
    try:
        if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(dest)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ctypes.string_at(dest.data, dest.size)
    finally:
        if dest.data:
            ctypes.memset(dest.data, 0, dest.size)
            local_free(dest.data)
        ctypes.memset(buf, 0, len(data))


def load_controller_key(path: Path | None = None) -> Ed25519PrivateKey | None:
    """No persistent identity if DPAPI or storage fails. Never save a plaintext key."""
    if os.name != "nt":
        return None
    if path is None:
        path = DATA_DIR / "controller.key"
    try:
        if not path.exists():
            wrapped = _dpapi(Ed25519PrivateKey.generate().private_bytes_raw(), protect=True)
            try:
                with path.open("xb") as f:
                    f.write(wrapped)
            except FileExistsError:
                pass
        wrapped = path.read_bytes()
        if not 0 < len(wrapped) < 16384:
            return None
        return Ed25519PrivateKey.from_private_bytes(_dpapi(wrapped, protect=False))
    except (AttributeError, ValueError, OSError):
        return None
