"""Interpret a single verbose EasyTier snapshot for automatic route selection."""
from __future__ import annotations

from link_route import _ipv4, _route_ip, active_relay_label
from node_metrics import NodeMetric, connector, measurements


def group_metric(metrics: dict[str, NodeMetric], group: dict[str, str]) -> NodeMetric | None:
    """Use a complete measured pair from one connector, never two independent minima.

    A pinned path's diagnostics may lack the default socket ID. Be conservative
    when several transports are live. Missing loss is not evidence of zero loss.
    """
    samples = []
    for url in group:
        sample = metrics.get(url)
        if (isinstance(sample, NodeMetric)
                and type(sample.latency_ms) in (int, float) and 0 < sample.latency_ms < 15_000
                and type(sample.loss_pct) in (int, float) and 0 <= sample.loss_pct <= 100):
            samples.append(sample)
    return max(samples, key=lambda m: (m.loss_pct, m.latency_ms), default=None)


def _default_id(peer: dict) -> str:
    # EasyTier serializes default_conn_id as four uint32s and conn_id as a UUID.
    default = peer.get("default_conn_id")
    if isinstance(default, dict):
        parts = [default.get(f"part{i}") for i in range(1, 5)]
        if all(type(n) is int and 0 <= n < 2**32 for n in parts) and any(parts):
            return "".join(f"{n:08x}" for n in parts)
    return ""


def _verified_direct(rows: list, remote_ip: str) -> bool:
    target = _ipv4(remote_ip)
    if target is None:
        return False
    matches = [row for row in rows if _route_ip(row["route"]) == target]
    if len(matches) != 1:
        return False
    peer = matches[0].get("peer")
    return isinstance(peer, dict) and bool(peer.get("conns"))


def relay_snapshot(rows: object, remote_ip: str, groups: tuple[dict[str, str], ...]
                   ) -> tuple[int | None, dict[int, NodeMetric]]:
    """Return the original mesh's actual next hop and local heartbeat observations.

    Index zero means verified P2P, None means unknown. Empty groups deliberately
    reserve their F8 index without granting automatic access to that relay.
    """
    if isinstance(rows, dict):
        rows = rows.get("peer_routes")
    if not isinstance(rows, list):
        return None, {}

    endpoints = {}
    approved = {}
    by_endpoint = {}
    for index, group in enumerate(groups, 1):
        for raw, rewritten in group.items():
            url = connector(rewritten)
            if not connector(raw) or not url.startswith(("udp://", "tcp://")):
                continue
            endpoint = url.partition("://")[2]
            if endpoints.setdefault(endpoint, index) != index:
                endpoints[endpoint] = None  # Different groups must not claim the same endpoint.
            approved[url] = url
            by_endpoint.setdefault(endpoint, {})[url] = url

    pairs = []
    preferred = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("route"), dict):
            continue
        route, peer = row["route"], row.get("peer")
        # EasyTier queries peers and routes separately. A contradictory pair
        # cannot establish either a direct path or a live candidate relay.
        if (not isinstance(peer, dict) or not isinstance(peer.get("conns"), list)
                or type(route.get("cost")) is not int or route["cost"] != 1
                or type(route.get("peer_id")) is not int or type(peer.get("peer_id")) is not int
                or peer["peer_id"] != route["peer_id"]
                or route.get("next_hop_peer_id", route["peer_id"]) != route["peer_id"]):
            pairs.append({"route": route, "peer": None if peer is None else {}})
            continue
        default = _default_id(peer)
        conns = []
        for conn in peer["conns"]:
            if not isinstance(conn, dict) or not conn or conn.get("is_closed"):
                continue
            tunnel = conn.get("tunnel")
            url = ""
            if isinstance(tunnel, dict) and conn.get("is_client") is True:
                for key in ("remote_addr", "resolved_remote_addr"):
                    actual = connector(tunnel.get(key))
                    if actual in approved:
                        url = actual
                        break
            # Keep unknown live connections for ambiguity checks, but never
            # let an unapproved transport match just by host and port.
            normalized = dict(conn, tunnel={"remote_addr": url})
            conns.append(normalized)
            if url and default and str(conn.get("conn_id")).replace("-", "").lower() == default:
                preferred[url.partition("://")[2]] = normalized
        pairs.append({"route": route, "peer": dict(peer, conns=conns)})

    samples = measurements(pairs, approved)
    metrics = {}
    for endpoint, index in endpoints.items():
        if index is None:
            continue
        urls = by_endpoint[endpoint]
        if endpoint in preferred:
            # An unmeasured default must not borrow a standby socket's values.
            primary = preferred[endpoint]
            selected = measurements([{"peer": {"conns": [primary]}}], urls)
        else:
            selected = samples
        metric = group_metric(selected, urls)
        if metric is not None:
            metrics[index] = metric

    if _verified_direct(pairs, remote_ip):
        return 0, metrics
    label = active_relay_label(pairs, remote_ip, list(approved))
    return endpoints.get(label), metrics
