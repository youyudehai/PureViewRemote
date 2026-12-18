"""Controller-side recent devices. Only the current Windows user can recall a secret."""

from __future__ import annotations

import base64
import os

from access_keys import _dpapi, _valid_id
from pairing import normalize_device_id, parse_connect_token

MAX_DEVICES = 8
_WINDOWS = os.name == "nt"
_NAMESPACE = b"PureViewRemote/controller-history/v1\0"
_FORMAT = b"PV-DPAPI\x01"


def device_id(value: object) -> str:
    # Normalizing a pasted pairing token would append the code to the public ID.
    if not isinstance(value, str) or len(value) > 64 or parse_connect_token(value):
        return ""
    did = normalize_device_id(value)
    return did if _valid_id(did) else ""


def _binding(did: str, method: str) -> bytes:
    # Authenticated inside DPAPI, so a blob copied to another device, method
    # or purpose cannot be replayed as that entry's login credential.
    return _NAMESPACE + did.encode("ascii") + b"\0" + method.encode("ascii") + b"\0"


def _protect(did: str, method: str, credential: str) -> str:
    if not _WINDOWS or not credential or len(credential) > 128:
        return ""
    try:
        payload = _binding(did, method) + credential.encode("utf-8")
        wrapped = _dpapi(payload, protect=True)
        if not wrapped or len(wrapped) > 16384:
            return ""
        return base64.b64encode(_FORMAT + wrapped).decode("ascii")
    except (AttributeError, OSError, ValueError):
        return ""


def _blob(value: object) -> bytes:
    if not isinstance(value, str) or not 0 < len(value) <= 22000:
        return b""
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        return b""
    return decoded[len(_FORMAT):] if decoded.startswith(_FORMAT) else b""


def recall(entries: list[dict[str, str]], target: str, method: str) -> str:
    """Decrypt on explicit selection only. No plaintext or alternate-method fallback."""
    did = device_id(target)
    if not _WINDOWS or not did or method not in ("code", "password"):
        return ""
    for row in entries:
        if row.get("device_id") != did or row.get("method") != method:
            continue
        wrapped = _blob(row.get("protected_credential"))
        if not wrapped:
            return ""
        try:
            payload = _dpapi(wrapped, protect=False)
            prefix = _binding(did, method)
            if payload.startswith(prefix):
                credential = payload[len(prefix):].decode("utf-8")
                return credential if len(credential) <= 128 else ""
        except (AttributeError, OSError, ValueError):
            pass
        return ""
    return ""


def entry(did: str, method: str, label: str = "", credential: str = "") -> dict[str, str]:
    label = "".join(c for c in label[:48] if c.isprintable()).strip() if isinstance(label, str) else ""
    row = {"device_id": did, "method": method, "label": label or f"设备 {did[:4]}"}
    if isinstance(credential, str) and credential:
        # An authorization code tolerates surrounding whitespace. Passwords
        # must round-trip byte for byte, including whitespace and Unicode.
        secret = credential.strip() if method == "code" else credential
        if protected := _protect(did, method, secret):
            row["protected_credential"] = protected
    return row


def sanitize(raw: object, *, migrate: bool = False) -> list[dict[str, str]]:
    """Allowlist stored fields and migrate previously opted-in codes once."""
    if not isinstance(raw, list):
        return []
    rows = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        did = device_id(item.get("device_id"))
        method = item.get("method", "code")
        if not did or did in seen or method not in ("code", "password"):
            continue
        seen.add(did)
        # Old builds only supported permission to store a code. Never import
        # an unprotected password or fall back to plaintext after corruption.
        legacy = migrate and method == "code" and "protected_credential" not in item
        row = entry(did, method, item.get("label", ""), item.get("auth_code", "") if legacy else "")
        if _blob(item.get("protected_credential")):
            row["protected_credential"] = item["protected_credential"]
        rows.append(row)
        if len(rows) == MAX_DEVICES:
            break
    return rows
