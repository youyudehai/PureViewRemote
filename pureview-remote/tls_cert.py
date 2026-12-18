"""Zero-dependency pure-Python P-256 ECDSA X.509 v3 TLS certificate generator & SPKI pin extractor."""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import secrets
import ssl
from pathlib import Path
from typing import Iterable

from config import CERTS_DIR

# ---------------------------------------------------------------------------
# Minimal NIST P-256 (secp256r1) Elliptic Curve & ECDSA-SHA256 implementation
# ---------------------------------------------------------------------------
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5


def _ec_add(p1: tuple[int, int] | None, p2: tuple[int, int] | None) -> tuple[int, int] | None:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return x3, y3


def _ec_mul(k: int, point: tuple[int, int]) -> tuple[int, int]:
    res: tuple[int, int] | None = None
    addend: tuple[int, int] | None = point
    while k > 0:
        if k & 1:
            res = _ec_add(res, addend)
        addend = _ec_add(addend, addend)
        k >>= 1
    assert res is not None
    return res


def _ecdsa_sign_sha256(priv_d: int, data: bytes) -> tuple[int, int]:
    z = int.from_bytes(hashlib.sha256(data).digest(), "big")
    while True:
        k = secrets.randbelow(_N - 1) + 1
        rx, _ry = _ec_mul(k, (_GX, _GY))
        r = rx % _N
        if r == 0:
            continue
        s = (pow(k, -1, _N) * (z + r * priv_d)) % _N
        if s == 0:
            continue
        # Low-S canonical form
        if s > _N // 2:
            s = _N - s
        return r, s


# ---------------------------------------------------------------------------
# Minimal ASN.1 DER encoder & TLV reader
# ---------------------------------------------------------------------------
def _der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _der_tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(value)) + value


def _der_seq(*items: bytes) -> bytes:
    return _der_tlv(0x30, b"".join(items))


def _der_set(*items: bytes) -> bytes:
    return _der_tlv(0x31, b"".join(items))


def _der_int(val: int) -> bytes:
    if val == 0:
        return _der_tlv(0x02, b"\x00")
    b = val.to_bytes((val.bit_length() + 7) // 8, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return _der_tlv(0x02, b)


def _der_bitstr(data: bytes) -> bytes:
    return _der_tlv(0x03, b"\x00" + data)


def _der_octstr(data: bytes) -> bytes:
    return _der_tlv(0x04, data)


def _der_oid(oid_str: str) -> bytes:
    parts = [int(x) for x in oid_str.split(".")]
    out = bytearray([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        if p == 0:
            out.append(0)
            continue
        chunks = []
        while p > 0:
            chunks.append(p & 0x7F)
            p >>= 7
        chunks.reverse()
        for i, c in enumerate(chunks):
            out.append(c | (0x80 if i < len(chunks) - 1 else 0))
    return _der_tlv(0x06, bytes(out))


def _der_utf8(s: str) -> bytes:
    return _der_tlv(0x0C, s.encode("utf-8"))


def _der_utctime(dt: datetime.datetime) -> bytes:
    return _der_tlv(0x17, dt.strftime("%y%m%d%H%M%SZ").encode("ascii"))


def _der_explicit(tag_num: int, inner: bytes) -> bytes:
    return _der_tlv(0xA0 | tag_num, inner)


def _pem_wrap(label: str, der: bytes) -> bytes:
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    body = "\n".join(lines)
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n".encode("ascii")


def _pem_to_der(pem_bytes: bytes) -> bytes:
    lines = [
        l.strip()
        for l in pem_bytes.decode("ascii", errors="ignore").splitlines()
        if l.strip() and not l.startswith("-----")
    ]
    return base64.b64decode("".join(lines))


def _read_tlv(buf: bytes, offset: int) -> tuple[int, int, int, int]:
    """Read one ASN.1 TLV at offset. Returns (tag, val_start, val_end, next_offset)."""
    tag = buf[offset]
    b = buf[offset + 1]
    if b < 0x80:
        length = b
        val_start = offset + 2
    else:
        nbytes = b & 0x7F
        length = int.from_bytes(buf[offset + 2 : offset + 2 + nbytes], "big")
        val_start = offset + 2 + nbytes
    val_end = val_start + length
    return tag, val_start, val_end, val_end


def get_der_spki_pin(cert_der: bytes) -> str:
    """Compute Base64 SHA-256 SPKI pin directly from X.509 DER certificate bytes."""
    # Certificate ::= SEQUENCE { tbsCertificate, signatureAlgorithm, signatureValue }
    tag, c_start, _c_end, _ = _read_tlv(cert_der, 0)
    if tag != 0x30:
        raise ValueError("Invalid X.509 certificate DER")
    # tbsCertificate ::= SEQUENCE { [0] version?, serial, sig, issuer, validity, subject, subjectPublicKeyInfo, ... }
    tag, pos, tbs_end, _ = _read_tlv(cert_der, c_start)
    if tag != 0x30:
        raise ValueError("Invalid TBSCertificate DER")

    # Skip optional [0] version
    t, _, _, nxt = _read_tlv(cert_der, pos)
    if t == 0xA0:
        pos = nxt
    # Skip serialNumber, signature, issuer, validity, subject (5 elements)
    for _ in range(5):
        _, _, _, pos = _read_tlv(cert_der, pos)
    # Next element IS SubjectPublicKeyInfo!
    spki_start = pos
    _, _, spki_end, _ = _read_tlv(cert_der, spki_start)
    if spki_end > tbs_end:
        raise ValueError("Truncated SPKI in certificate")
    spki_der = cert_der[spki_start:spki_end]
    return base64.b64encode(hashlib.sha256(spki_der).digest()).decode("ascii")


def get_cert_spki_pin(cert_path: Path) -> str:
    """Compute Base64 SHA-256 SPKI pin from a PEM certificate file."""
    return get_der_spki_pin(_pem_to_der(cert_path.read_bytes()))


def _parse_san_entries(ips: Iterable[str], dns_names: Iterable[str]) -> tuple[set[str], set[str]]:
    ip_set: set[str] = {"127.0.0.1", "::1"}
    dns_set: set[str] = {"localhost"}
    for ip in ips:
        if not ip:
            continue
        try:
            ip_set.add(str(ipaddress.ip_address(ip.strip())))
        except ValueError:
            pass
    for name in dns_names:
        cleaned = (name or "").strip().rstrip(".")
        if cleaned:
            dns_set.add(cleaned)
    return ip_set, dns_set


def _san_meta_path(cert_path: Path) -> Path:
    return cert_path.with_suffix(".san")


def _cert_matches(cert_path: Path, key_path: Path, ip_set: set[str], dns_set: set[str]) -> bool:
    if not (cert_path.is_file() and key_path.is_file()):
        return False
    meta = _san_meta_path(cert_path)
    if not meta.is_file():
        return False
    try:
        lines = set(meta.read_text(encoding="utf-8").splitlines())
        expected = {f"IP:{i}" for i in ip_set} | {f"DNS:{d}" for d in dns_set}
        return expected.issubset(lines)
    except Exception:
        return False


def _generate_p256_cert_and_key(ip_set: set[str], dns_set: set[str]) -> tuple[bytes, bytes]:
    """Generate RFC 5280 X.509 v3 self-signed ECDSA P-256 certificate & PKCS#8 private key PEM."""
    priv_d = secrets.randbelow(_N - 1) + 1
    pub_x, pub_y = _ec_mul(priv_d, (_GX, _GY))
    pub_uncompressed = b"\x04" + pub_x.to_bytes(32, "big") + pub_y.to_bytes(32, "big")

    oid_ec_pubkey = _der_oid("1.2.840.10045.2.1")
    oid_secp256r1 = _der_oid("1.2.840.10045.3.1.7")
    oid_ecdsa_sha256 = _der_oid("1.2.840.10045.4.3.2")

    # PKCS#8 PrivateKeyInfo (RFC 5915 ECPrivateKey wrapped inside PKCS#8)
    ec_priv = _der_seq(
        _der_int(1),
        _der_octstr(priv_d.to_bytes(32, "big")),
        _der_explicit(0, oid_secp256r1),
        _der_explicit(1, _der_bitstr(pub_uncompressed)),
    )
    pkcs8_der = _der_seq(
        _der_int(0),
        _der_seq(oid_ec_pubkey, oid_secp256r1),
        _der_octstr(ec_priv),
    )

    # Subject / Issuer Name
    name = _der_seq(
        _der_set(_der_seq(_der_oid("2.5.4.10"), _der_utf8("PureView Remote Local"))),
        _der_set(_der_seq(_der_oid("2.5.4.3"), _der_utf8("PureView Remote"))),
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    validity = _der_seq(
        _der_utctime(now - datetime.timedelta(days=1)),
        _der_utctime(now + datetime.timedelta(days=1095)),
    )

    spki = _der_seq(
        _der_seq(oid_ec_pubkey, oid_secp256r1),
        _der_bitstr(pub_uncompressed),
    )

    # Extensions: BasicConstraints, KeyUsage, ExtendedKeyUsage (serverAuth), SubjectAltName
    ext_bc = _der_seq(_der_oid("2.5.29.19"), b"\x01\x01\xff", _der_octstr(_der_seq()))
    # KeyUsage: digitalSignature (bit 0) -> 0x80 with 7 unused bits
    ext_ku = _der_seq(_der_oid("2.5.29.15"), b"\x01\x01\xff", _der_octstr(_der_tlv(0x03, b"\x07\x80")))
    ext_eku = _der_seq(_der_oid("2.5.29.37"), _der_octstr(_der_seq(_der_oid("1.3.6.1.5.5.7.3.1"))))

    san_entries: list[bytes] = []
    for d in sorted(dns_set):
        san_entries.append(_der_tlv(0x82, d.encode("ascii", errors="ignore")))  # dNSName [2]
    for ip_str in sorted(ip_set):
        san_entries.append(_der_tlv(0x87, ipaddress.ip_address(ip_str).packed))  # iPAddress [7]
    ext_san = _der_seq(_der_oid("2.5.29.17"), _der_octstr(_der_seq(*san_entries)))

    extensions = _der_explicit(3, _der_seq(ext_bc, ext_ku, ext_eku, ext_san))

    serial = secrets.randbits(63) | 1
    sig_alg = _der_seq(oid_ecdsa_sha256)
    tbs = _der_seq(
        _der_explicit(0, _der_int(2)),  # X.509 v3
        _der_int(serial),
        sig_alg,
        name,
        validity,
        name,
        spki,
        extensions,
    )

    r, s = _ecdsa_sign_sha256(priv_d, tbs)
    sig_der = _der_seq(_der_int(r), _der_int(s))
    cert_der = _der_seq(tbs, sig_alg, _der_bitstr(sig_der))

    return _pem_wrap("CERTIFICATE", cert_der), _pem_wrap("PRIVATE KEY", pkcs8_der)


def ensure_tls_cert(
    ips: Iterable[str] = (),
    dns_names: Iterable[str] = (),
    certs_dir: Path = CERTS_DIR,
) -> tuple[Path, Path]:
    """Ensure a valid ECDSA P-256 TLS cert exists (prefers custom cert if placed in certs/)."""
    certs_dir.mkdir(parents=True, exist_ok=True)

    custom_cert = certs_dir / "custom.crt"
    custom_key = certs_dir / "custom.key"
    if custom_cert.is_file() and custom_key.is_file():
        return custom_cert, custom_key

    cert_path = certs_dir / "server.crt"
    key_path = certs_dir / "server.key"

    ip_set, dns_set = _parse_san_entries(ips, dns_names)
    if _cert_matches(cert_path, key_path, ip_set, dns_set):
        return cert_path, key_path

    cert_pem, key_pem = _generate_p256_cert_and_key(ip_set, dns_set)
    key_path.write_bytes(key_pem)
    cert_path.write_bytes(cert_pem)
    _san_meta_path(cert_path).write_text(
        "\n".join(sorted({f"IP:{i}" for i in ip_set} | {f"DNS:{d}" for d in dns_set})) + "\n",
        encoding="utf-8",
    )
    return cert_path, key_path


def create_ssl_context(
    ips: Iterable[str] = (),
    dns_names: Iterable[str] = (),
    certs_dir: Path = CERTS_DIR,
) -> ssl.SSLContext:
    cert_path, key_path = ensure_tls_cert(ips=ips, dns_names=dns_names, certs_dir=certs_dir)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx
