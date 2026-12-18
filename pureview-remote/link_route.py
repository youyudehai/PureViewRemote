"""Classify a local EasyTier CLI peer snapshot without contacting any peer."""

from ipaddress import IPv4Address, IPv4Interface, IPv6Address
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


def _endpoint(value: object) -> str:
    """Accept only a transport URL with a plain host and port, never credentials."""
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return ""
    match = re.fullmatch(
        r"(?:tcp|udp|quic|wg|ws|wss|kcp)://(\[[a-f0-9:.]+\]|[a-z0-9.-]{1,254}):([0-9]{1,5})/?",
        value, re.IGNORECASE | re.ASCII,
    )
    if not match or not 1 <= int(match[2]) <= 65535:
        return ""
    host = match[1].lower().removesuffix(".")
    if host.startswith("["):
        try:
            host = f"[{IPv6Address(host[1:-1])}]"
        except ValueError:
            return ""
    elif any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
        return ""
    return f"{host}:{int(match[2])}"


def has_multiple_relays(configured_peers: list[str]) -> bool:
    """A TCP and UDP connector for the same destination count as one relay."""
    return len({addr for url in configured_peers if (addr := _endpoint(url))}) > 1


def _route_ip(route: dict) -> IPv4Address | None:
    # Verbose CLI output uses common.Ipv4Inet, with the address in network order.
    value = route.get("ipv4_addr")
    if not isinstance(value, dict):
        return _ipv4(value)
    address = value.get("address")
    number = address.get("addr") if isinstance(address, dict) else None
    if type(number) is int and 0 <= number < 2**32:
        return IPv4Address(number)
    return None


def _relay_connection_label(peer: dict, allowed: set[str]) -> str:
    conns = peer.get("conns")
    if not isinstance(conns, list):
        return ""
    # EasyTier serializes default_conn_id as four uint32s, conn_id as a UUID string.
    default = peer.get("default_conn_id")
    default_id = ""
    if isinstance(default, dict):
        parts = [default.get(f"part{i}") for i in range(1, 5)]
        if all(type(p) is int and 0 <= p < 2**32 for p in parts) and any(parts):
            default_id = "".join(f"{p:08x}" for p in parts)

    labels = set()
    for conn in conns:
        if not isinstance(conn, dict) or conn.get("is_closed"):
            continue
        label = ""
        tunnel = conn.get("tunnel")
        if isinstance(tunnel, dict) and conn.get("is_client") is True:
            for key in ("remote_addr", "resolved_remote_addr"):
                addr = _endpoint(tunnel.get(key))
                if addr in allowed:
                    label = addr
                    break
        if default_id and str(conn.get("conn_id")).replace("-", "").lower() == default_id:
            return label
        labels.add(label)
    # The default may be cleared during reselection. Only use an unambiguous answer.
    return labels.pop() if len(labels) == 1 else ""


def active_relay_label(routes: object, remote_ip: str, configured_peers: list[str]) -> str:
    """Find the configured outgoing next hop from EasyTier 2.6.4's -v -o json peer."""
    if isinstance(routes, dict):
        routes = routes.get("peer_routes")  # -v -o json route
    target = _ipv4(remote_ip)
    if target is None or not isinstance(routes, list):
        return ""
    pairs = [row for row in routes if isinstance(row, dict) and isinstance(row.get("route"), dict)]
    matches = [row for row in pairs if _route_ip(row["route"]) == target]
    # The CLI queries peers and routes separately. A newly connected direct
    # peer already takes precedence even if the older route still says relay.
    if len(matches) != 1 or matches[0].get("peer") is not None:
        return ""
    route = matches[0]["route"]
    # LeastHop uses the default fields, not next_hop_peer_id_latency_first.
    cost, hop = route.get("cost"), route.get("next_hop_peer_id")
    if type(cost) is not int or cost < 2 or type(hop) is not int or hop == route.get("peer_id"):
        return ""
    hops = [row for row in pairs if row["route"].get("peer_id") == hop]
    if len(hops) != 1 or hops[0]["route"].get("cost") != 1:
        return ""
    peer = hops[0].get("peer")
    if not isinstance(peer, dict) or peer.get("peer_id") != hop:
        return ""
    allowed = {addr for url in configured_peers if (addr := _endpoint(url))}
    return _relay_connection_label(peer, allowed)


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
