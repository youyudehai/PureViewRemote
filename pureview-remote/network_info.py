"""Network discovery (LAN + Tailscale) and zero-dependency pure-Python QR code generator."""

from __future__ import annotations

import socket
from dataclasses import dataclass, field


@dataclass
class NetworkInfo:
    hostname: str = ""
    lan_ips: list[str] = field(default_factory=list)
    easytier_ip: str = ""
    easytier_running: bool = False

    def all_ips(self) -> list[str]:
        seen: list[str] = []
        candidates = ([self.easytier_ip] if self.easytier_ip else []) + self.lan_ips
        for ip in candidates:
            if ip and ip not in seen:
                seen.append(ip)
        return seen

    def all_dns_names(self) -> list[str]:
        return [self.hostname] if self.hostname else []

    def build_urls(self, port: int, use_tls: bool, pair_token: str = "") -> dict[str, list[dict[str, str]]]:
        scheme = "https" if use_tls else "http"
        suffix = f"/?pair={pair_token}" if pair_token else "/"
        local_list = [{"label": "本机测试", "url": f"{scheme}://127.0.0.1:{port}/", "pair_url": f"{scheme}://127.0.0.1:{port}{suffix}"}]
        lan_list = [
            {"label": f"局域网 ({ip})", "url": f"{scheme}://{ip}:{port}/", "pair_url": f"{scheme}://{ip}:{port}{suffix}"}
            for ip in self.lan_ips
        ]
        remote_list: list[dict[str, str]] = []
        if self.easytier_ip:
            tag = "EasyTier 外网直连 (推荐)" if self.easytier_running else "EasyTier 固定地址 (启动后可用)"
            remote_list.append({
                "label": tag,
                "url": f"{scheme}://{self.easytier_ip}:{port}/",
                "pair_url": f"{scheme}://{self.easytier_ip}:{port}{suffix}",
            })
        return {"local": local_list, "lan": lan_list, "remote": remote_list}


def is_virtual_or_proxy_ip(ip: str) -> bool:
    """Return True if IPv4 belongs to loopback, link-local, Tailscale/CGNAT, or Clash/Mihomo FakeIP (198.18.0.0/15)."""
    if not ip:
        return True
    if ip.startswith(("127.", "169.254.", "198.18.", "198.19.", "10.126.")):
        return True
    parts = ip.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        a, b = int(parts[0]), int(parts[1])
        if a == 100 and 64 <= b <= 127:  # CGNAT / Tailscale
            return True
    return False


def get_physical_lan_ip() -> str:
    """Return the primary physical Ethernet/Wi-Fi IPv4, bypassing Clash/Mihomo TUN (198.18.x.x) & WSL/Tailscale."""
    # 1. Probe China DNS (223.5.5.5) first — usually bypasses Clash GeoIP-CN rules even when 8.8.8.8 goes to Meta TUN!
    for probe in ("223.5.5.5", "119.29.29.29"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 53))
                ip = s.getsockname()[0]
                if not is_virtual_or_proxy_ip(ip):
                    return ip
        except OSError:
            pass

    # 2. Scan all local host IPv4 addresses, preferring 192.168.x.x and non-EasyTier 10.x.x.x over 172.16-31 (WSL/Docker)
    try:
        all_local = [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        for prefix in ("192.168.", "10.", ""):
            for ip in all_local:
                if ip.startswith(prefix) and not is_virtual_or_proxy_ip(ip):
                    return ip
    except OSError:
        pass

    return ""


def has_proxy_tun_adapter() -> bool:
    """Detect active Clash / Mihomo / VPN FakeIP TUN adapter (198.18.x.x / 198.19.x.x)."""
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if info[4][0].startswith(("198.18.", "198.19.")):
                return True
    except OSError:
        pass
    return False


def resolve_ipv4_direct_alidns(domain: str, bind_ip: str = "", timeout: float = 1.8,
                               *, system_checked: bool = False) -> str:
    """Resolve A record directly via China public DNS (223.5.5.5 / 119.29.29.29) to bypass Clash FakeIP (198.18.x.x)."""
    import struct as _struct

    domain = (domain or "").strip().rstrip(".")
    if not domain:
        return ""
    # Already a literal IPv4?
    try:
        socket.inet_aton(domain)
        return domain
    except OSError:
        pass

    # Fast path: system DNS if it does NOT return a Clash FakeIP (198.18.0.0/15)
    if not system_checked:
        try:
            sys_ip = socket.gethostbyname(domain)
            if sys_ip and not sys_ip.startswith(("198.18.", "198.19.")):
                return sys_ip
        except OSError:
            pass

    # Bypass Clash FakeIP via direct UDP query to AliDNS / DNSPod bound to physical NIC
    q = bytearray(b"\x2a\x4f\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00")
    for part in domain.split("."):
        b = part.encode("ascii", errors="ignore")
        q.append(len(b))
        q.extend(b)
    q.extend(b"\x00\x00\x01\x00\x01")
    query_bytes = bytes(q)

    for dns_ip in ("223.5.5.5", "119.29.29.29"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if bind_ip:
                s.bind((bind_ip, 0))
            s.settimeout(timeout)
            s.sendto(query_bytes, (dns_ip, 53))
            data, _ = s.recvfrom(1024)
            if len(data) < len(query_bytes):
                continue
            ancount = _struct.unpack_from(">H", data, 6)[0]
            pos = len(query_bytes)
            for _ in range(ancount):
                if pos >= len(data):
                    break
                if (data[pos] & 0xC0) == 0xC0:
                    pos += 2
                else:
                    while pos < len(data) and data[pos] != 0:
                        pos += 1 + data[pos]
                    pos += 1
                if pos + 10 > len(data):
                    break
                rtype, _rclass, _ttl, rdlen = _struct.unpack_from(">HHIH", data, pos)
                pos += 10
                if rtype == 1 and rdlen == 4 and pos + 4 <= len(data):
                    resolved = socket.inet_ntoa(data[pos : pos + 4])
                    if not resolved.startswith(("198.18.", "198.19.")):
                        return resolved
                pos += rdlen
        except OSError:
            continue
        finally:
            s.close()
    return ""


def rewrite_peer_urls_bypass_fakeip(peers: list[str], phys_ip: str = "") -> list[str]:
    """Replace any Clash FakeIP-hijacked EasyTier peer domain with its real China IPv4 so GeoIP-CN goes DIRECT."""
    out: list[str] = []
    # UDP and TCP often use the same host. Never reuse a DNS decision
    # across connection attempts, adapter changes or proxy configurations.
    replacements: dict[str, str] = {}
    for raw in peers:
        u = (raw or "").strip()
        if "://" not in u:
            if u:
                out.append(u)
            continue
        scheme, rest = u.split("://", 1)
        if ":" not in rest or rest.startswith("["):
            out.append(u)
            continue
        host, port_s = rest.rsplit(":", 1)
        # Only rewrite tcp/udp peers whose system DNS gets hijacked to Clash FakeIP 198.18.x.x
        if scheme.lower() in ("tcp", "udp") and not host.replace(".", "").isdigit():
            if host not in replacements:
                try:
                    sys_ip = socket.gethostbyname(host)
                except OSError:
                    sys_ip = ""
                replacements[host] = ""
                if not sys_ip or sys_ip.startswith(("198.18.", "198.19.")):
                    replacements[host] = resolve_ipv4_direct_alidns(host, bind_ip=phys_ip, system_checked=True)
            if replacements[host]:
                out.append(f"{scheme}://{replacements[host]}:{port_s}")
                continue
        out.append(u)
    return out


def _discover_lan_ips(exclude_ips: set[str] | None = None) -> list[str]:
    ips: list[str] = []
    exclude = exclude_ips or set()

    # Primary physical outbound interface IP (bypassing Clash Meta 198.18.x.x)
    primary = get_physical_lan_ip()
    if primary and primary not in exclude:
        ips.append(primary)

    # All resolved local IPv4 interfaces
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and ip not in ips and ip not in exclude and not is_virtual_or_proxy_ip(ip):
                ips.append(ip)
    except OSError:
        pass

    return ips


def get_network_info(easytier_ip: str = "", easytier_running: bool = False) -> NetworkInfo:
    hostname = socket.gethostname()
    et_ip = (easytier_ip or "").strip().split("/")[0]
    lan_ips = _discover_lan_ips(exclude_ips={et_ip} if et_ip else None)

    return NetworkInfo(
        hostname=hostname,
        lan_ips=lan_ips,
        easytier_ip=et_ip,
        easytier_running=bool(easytier_running and et_ip),
    )


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code Generator (Byte Mode, ECC Level L, v1-v10)
# Zero external dependencies — renders crisp SVG & terminal ASCII QR codes.
# ---------------------------------------------------------------------------

_QR_VERSION_PARAMS = {
    # version: (total_codewords, ecc_per_block, num_blocks_g1, data_per_g1, num_blocks_g2, data_per_g2, align_centers)
    1:  (26,   7, 1, 19, 0,  0, []),
    2:  (44,  10, 1, 34, 0,  0, [6, 18]),
    3:  (70,  15, 1, 55, 0,  0, [6, 22]),
    4:  (100, 20, 1, 80, 0,  0, [6, 26]),
    5:  (134, 26, 1, 108, 0, 0, [6, 30]),
    6:  (172, 18, 2, 68, 0,  0, [6, 34]),
    7:  (196, 20, 2, 78, 0,  0, [6, 22, 38]),
    8:  (242, 24, 2, 97, 0,  0, [6, 24, 42]),
    9:  (292, 30, 2, 116, 0, 0, [6, 26, 46]),
    10: (346, 18, 2, 68, 2, 69, [6, 28, 50]),
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ecc_len: int) -> list[int]:
    gen = _rs_generator_poly(ecc_len)
    rem = data + [0] * ecc_len
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


def _bch_format_bits(ecc_indicator: int, mask: int) -> int:
    data = (ecc_indicator << 3) | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ (0x537 if (rem & 0x200) else 0)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ (0x1F25 if (rem & 0x800) else 0)
    return (version << 12) | rem


def generate_qr_matrix(text: str) -> list[list[bool]]:
    """Generate QR code boolean matrix (True = dark module) for UTF-8 text (up to 271 bytes)."""
    payload = text.encode("utf-8")
    n = len(payload)

    version = None
    for v, params in _QR_VERSION_PARAMS.items():
        data_cap = params[2] * params[3] + params[4] * params[5]
        # 4 bits mode + (8 or 16) bits length + 8*n data bits
        hdr_bits = 4 + (8 if v <= 9 else 16)
        if hdr_bits + n * 8 <= data_cap * 8:
            version = v
            break
    if version is None:
        raise ValueError("QR text too long for v1-v10")

    _, ecc_len, b1, d1, b2, d2, align = _QR_VERSION_PARAMS[version]
    data_cap = b1 * d1 + b2 * d2

    # Build bit stream (Byte mode = 0100)
    bits: list[int] = [0, 1, 0, 0]
    len_bits = 8 if version <= 9 else 16
    for i in range(len_bits - 1, -1, -1):
        bits.append((n >> i) & 1)
    for byte in payload:
        for i in range(7, -1, -1):
            bits.append((byte >> i) & 1)

    # Terminator & byte alignment
    bits.extend([0] * min(4, data_cap * 8 - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = [0xEC, 0x11]
    idx = 0
    while len(codewords) < data_cap:
        codewords.append(pad_bytes[idx % 2])
        idx += 1

    # Split into blocks and compute Reed-Solomon ECC
    data_blocks: list[list[int]] = []
    ecc_blocks: list[list[int]] = []
    pos = 0
    for count, size in ((b1, d1), (b2, d2)):
        for _ in range(count):
            blk = codewords[pos : pos + size]
            pos += size
            data_blocks.append(blk)
            ecc_blocks.append(_rs_encode(blk, ecc_len))

    # Interleave data & ECC codewords
    interleaved: list[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ecc_len):
        for blk in ecc_blocks:
            interleaved.append(blk[i])

    all_bits: list[int] = []
    for cw in interleaved:
        for k in range(7, -1, -1):
            all_bits.append((cw >> k) & 1)

    size = 17 + 4 * version
    mat = [[False] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_fn(r, c, in_outer and (on_border or in_center))

    # Timing patterns
    for i in range(8, size - 8):
        set_fn(6, i, i % 2 == 0)
        set_fn(i, 6, i % 2 == 0)

    # From version 7 onward, some alignment patterns straddle timing lines.
    # Only the three finder corners are excluded.
    for ar in align:
        for ac in align:
            if (ar, ac) in ((6, 6), (6, size - 7), (size - 7, 6)):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = max(abs(dr), abs(dc)) != 1
                    set_fn(ar + dr, ac + dc, val)

    # Dark module & reserve format info
    set_fn(size - 8, 8, True)
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(8):
        func[8][size - 1 - i] = True
        func[size - 1 - i][8] = True

    # Version info (v >= 7)
    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            r, c = i // 3, size - 11 + (i % 3)
            set_fn(r, c, bit)
            set_fn(c, r, bit)

    # Place data bits in upward/downward zigzag
    bit_idx = 0
    upward = True
    c = size - 1
    while c > 0:
        if c == 6:
            c -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                col = c + dc
                if not func[r][col]:
                    val = bool(all_bits[bit_idx]) if bit_idx < len(all_bits) else False
                    bit_idx += 1
                    # Apply Mask 0: (r + col) % 2 == 0
                    if (r + col) % 2 == 0:
                        val = not val
                    mat[r][col] = val
        upward = not upward
        c -= 2

    # Write format bits (ECC L = 01, mask = 0)
    fbits = _bch_format_bits(0b01, 0)
    # Around top-left
    coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
               (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    coords2 = [(size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
               (size - 5, 8), (size - 6, 8), (size - 7, 8),
               (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
               (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1)]
    for i in range(15):
        bit = bool((fbits >> (14 - i)) & 1)
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        mat[r1][c1] = bit
        mat[r2][c2] = bit

    return mat


def qr_to_svg(text: str, scale: int = 6, border: int = 3) -> str:
    mat = generate_qr_matrix(text)
    n = len(mat)
    dim = (n + border * 2) * scale
    rects: list[str] = []
    for r, row in enumerate(mat):
        for c, dark in enumerate(row):
            if dark:
                x = (c + border) * scale
                y = (r + border) * scale
                rects.append(f'<rect x="{x}" y="{y}" width="{scale}" height="{scale}"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#0b0f19">{"".join(rects)}</g></svg>'
    )


def qr_to_ascii(text: str) -> str:
    """Compact half-block Unicode QR code for terminal display."""
    mat = generate_qr_matrix(text)
    n = len(mat)
    pad = 2
    grid = [[False] * (n + pad * 2) for _ in range(n + pad * 2)]
    for r in range(n):
        for c in range(n):
            grid[r + pad][c + pad] = mat[r][c]
    lines: list[str] = []
    h = len(grid)
    for r in range(0, h, 2):
        row_chars: list[str] = []
        for c in range(h):
            top = grid[r][c]
            bot = grid[r + 1][c] if r + 1 < h else False
            # Inverted for dark terminals (bright modules = white background)
            if not top and not bot:
                row_chars.append("█")
            elif not top and bot:
                row_chars.append("▀")
            elif top and not bot:
                row_chars.append("▄")
            else:
                row_chars.append(" ")
        lines.append("".join(row_chars))
    return "\n".join(lines)
