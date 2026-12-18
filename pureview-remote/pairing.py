"""Decentralized Device ID + Authorization Code / Token pairing & EasyTier credential derivation."""

from __future__ import annotations

import hashlib
import re
import secrets


def generate_device_id() -> str:
    """Generate an 8-digit numeric Device ID (e.g. '84923107')."""
    return f"{secrets.randbelow(90000000) + 10000000}"


def generate_auth_code() -> str:
    """Generate a 6-digit numeric Authorization Code (e.g. '639284')."""
    return f"{secrets.randbelow(900000) + 100000}"


def normalize_device_id(raw: str) -> str:
    """Strip spaces/dashes/prefix and return clean uppercase/digits device ID."""
    s = re.sub(r"[\s\-_]+", "", str(raw or "").strip()).upper()
    if s.startswith("PV") and len(s) > 2:
        s = s[2:]
    return s


def format_device_id(device_id: str) -> str:
    """Format '84923107' -> '8492 3107' for clean GUI display."""
    clean = normalize_device_id(device_id)
    if len(clean) == 8:
        return f"{clean[:4]} {clean[4:]}"
    if len(clean) == 9:
        return f"{clean[:3]} {clean[3:6]} {clean[6:]}"
    return clean


def make_connect_token(device_id: str, auth_code: str) -> str:
    """Build shareable compact token: 'PV-84923107-639284'."""
    did = normalize_device_id(device_id)
    code = str(auth_code or "").strip()
    return f"PV-{did}-{code}"


def parse_connect_token(text: str) -> tuple[str, str] | None:
    """Parse pasted token 'PV-84923107-639284' (or '8492 3107-639284' / '84923107:639284') -> (device_id, auth_code)."""
    s = str(text or "").strip()
    if not s:
        return None
    # Match PV-<id>-<code> or PV1-<id>-<code> (allow optional space inside ID)
    m = re.search(r"(?:PV1?|PUREVIEW)[\s\-_:]+([0-9A-Za-z][0-9A-Za-z\s]{4,16}?)\s*[\-:_]\s*([^\s]{4,32})", s, re.IGNORECASE)
    if m:
        return normalize_device_id(m.group(1)), m.group(2).strip()
    # Match plain <id>-<code> or <id>:<code> (allow space inside ID e.g. '8492 3107-639284')
    m2 = re.match(r"^([0-9][0-9\s]{5,14}?)\s*[\-:/]\s*([^\s]{4,32})$", s)
    if m2:
        return normalize_device_id(m2.group(1)), m2.group(2).strip()
    return None


def derive_easytier_credentials(device_id: str, auth_code: str) -> tuple[str, str]:
    """Deterministically derive private EasyTier (network_name, network_secret) from Device ID + Auth Code.

    Both sides running the same single EXE derive identical encrypted mesh credentials with zero central server.
    """
    did = normalize_device_id(device_id)
    code = str(auth_code or "").strip()
    net_hash = hashlib.sha256(f"pureview-et-net-v2:{did}".encode("utf-8")).hexdigest()[:14]
    sec_hash = hashlib.sha256(f"pureview-et-sec-v2:{did}:{code}".encode("utf-8")).hexdigest()[:24]
    return f"pv2-{net_hash}", sec_hash
