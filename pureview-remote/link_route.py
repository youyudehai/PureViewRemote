"""Classify a local EasyTier CLI peer snapshot without contacting any peer."""

from ipaddress import IPv4Address, IPv4Interface
import math
import re

UNKNOWN_ROUTE = "路径待确认"
_NAT_LABELS = {
    "openinternet": "公网", "nopat": "无端口转换", "fullcone": "全锥型", "restricted": "地址受限",
    "portrestricted": "端口受限", "symmetric": "对称型", "symudpfirewall": "对称防火墙",
    "symmetriceasyinc": "对称型", "symmetriceasydec": "对称型",
}


def _nat_label(peer: dict) -> str:
    return _NAT_LABELS.get(str(peer.get("nat_type", "")).strip().lower().replace("_", ""), "")


def _ipv4(value: object) -> IPv4Address | None:
    if isinstance(value, str):
        try:
            # The CLI may include a CIDR. Compare the host bits, not the subnet.
            return IPv4Interface(value.strip()).ip
        except ValueError:
            pass
    return None


def _summary(label: str, peer: dict, *, relay: bool = False, local_nat: str = "") -> str:
    parts = [label]
    try:
        latency = float(str(peer.get("lat_ms")))
    except ValueError:
        pass
    else:
        if math.isfinite(latency) and latency >= 0:
            # A relay row reports a routing estimate, not a viewer PING.
            parts.append(("预估 " if relay else "") + f"{latency:g} ms")
    # Never let a peer-supplied string insert a route label or control characters.
    proto = str(peer.get("tunnel_proto", "")).strip().lower()
    if proto in {"udp", "tcp", "quic", "wg", "ws", "wss", "kcp"}:
        parts.append(proto.upper())
    if relay:
        remote_nat = _nat_label(peer)
        if local_nat or remote_nat:
            parts.append(f"NAT 本端{local_nat or '未知'} / 对端{remote_nat or '未知'}")
    return " · ".join(parts)


def inspect_peers(peers: object, remote_ip: str) -> tuple[bool, bool, bool, str]:
    """Return public server presence, exact target presence, direct route and display text."""
    if not isinstance(peers, list):
        return False, False, False, ""
    target = _ipv4(remote_ip)
    has_pub = False
    local_nat = ""
    matches: dict[str, dict] = {}
    for peer in peers:
        if not isinstance(peer, dict):
            continue
        host = str(peer.get("hostname", "")).strip().casefold()
        cost = str(peer.get("cost", "")).strip().casefold()
        # EasyTier displays zero-hop entries as Local, one hop as p2p and
        # longer paths as relay(n). Some JSON versions expose the hop count.
        if re.fullmatch(r"[0-9]+(?:\.0+)?", cost):
            cost = cost.partition(".")[0].lstrip("0") or "0"
        if cost in {"0", "local", "self"} or peer.get("is_local") is True or peer.get("is_self") is True:
            local_nat = _nat_label(peer)
            continue
        if host in {"local", "self", "localhost"} or host.startswith("pv-client-"):
            continue
        if host.startswith("publicserver_") or host == "publicserver" or peer.get("is_public_server") is True:
            has_pub = True
            continue
        if target is None or _ipv4(peer.get("ipv4") or peer.get("ipv4_addr")) != target:
            continue
        if cost in {"p2p", "direct", "1"}:
            matches["p2p"] = peer
        elif cost.isdecimal() or re.fullmatch(r"relay(?:\([0-9]+\))?", cost):
            matches["relay"] = peer
        else:
            matches["unknown"] = peer

    if not matches:
        return has_pub, False, False, ""
    # Conflicting rows for one virtual IP cannot establish a direct route.
    if len(matches) > 1 or "unknown" in matches:
        return has_pub, True, False, UNKNOWN_ROUTE
    if "p2p" in matches:
        return has_pub, True, True, _summary("P2P 点对点直连", matches["p2p"])
    return has_pub, True, False, _summary("中继转发", matches["relay"], relay=True, local_nat=local_nat)
