"""Per-connector diagnostics from the local EasyTier 2.6.4 verbose peer table."""
from __future__ import annotations

from dataclasses import dataclass
import math

from config import DEFAULT_EASYTIER_PEERS, SHANGHAI_RELAY
from link_route import _endpoint


@dataclass(frozen=True)
class NodeMetric:
    latency_ms: float | None
    loss_pct: float | None


def connector(url: object) -> str:
    """Canonical transport and endpoint, excluding credentials and URL options."""
    if isinstance(url, dict):
        url = url.get("url")
    if not isinstance(url, str):
        return ""
    address = _endpoint(url)
    return f"{url.partition(':')[0].lower()}://{address}" if address else ""


def relay_name(address: str) -> str:
    if address == _endpoint(SHANGHAI_RELAY):
        return "上海电信"
    if address == _endpoint(DEFAULT_EASYTIER_PEERS[0]):
        return "默认"
    return ""


def relay_caption(address: str, aliases: dict[str, str]) -> str:
    """Only reverse the exact URL substitution made when starting this mesh."""
    if not address or _endpoint("udp://" + address) != address:
        return ""
    candidates = {_endpoint(original) for original, actual in aliases.items()
                  if _endpoint(actual) == address and _endpoint(original)}
    if len(candidates) == 1:
        address = candidates.pop()
    return f"{relay_name(address)} {address}".strip()


def _metric(conn: dict) -> NodeMetric | None:
    stats = conn.get("stats")
    latency = stats.get("latency_us") if isinstance(stats, dict) else None
    loss = conn.get("loss_rate")
    # The zero pair is also the initialization value before the first ping.
    ms = latency / 1000 if type(latency) is int and 0 < latency < 2**64 else None
    pct = None
    if type(loss) in (float, int) and 0 <= loss <= 1 and math.isfinite(loss):
        if ms is not None or loss > 0:
            pct = round(loss * 100, 2)
    return NodeMetric(ms, pct) if ms is not None or pct is not None else None


def measurements(snapshot: object, aliases: dict[str, str]) -> dict[str, NodeMetric]:
    """Match each live outgoing socket to a requested URL, keeping UDP and TCP separate.

    Non-verbose peer rows can combine the RTT of one socket with the loss
    rate of another. Only take a pair of values from the same connection.
    """
    if isinstance(snapshot, dict):
        snapshot = snapshot.get("peer_routes")
    if not isinstance(snapshot, list):
        return {}
    requested = {}
    for original, actual in aliases.items():
        key = connector(actual)
        if key and connector(original):
            requested.setdefault(key, set()).add(original)
    result = {}
    for pair in snapshot:
        peer = pair.get("peer") if isinstance(pair, dict) else None
        connections = peer.get("conns") if isinstance(peer, dict) else None
        if not isinstance(connections, list):
            continue
        for conn in connections:
            if not isinstance(conn, dict) or conn.get("is_client") is not True or conn.get("is_closed"):
                continue
            tunnel = conn.get("tunnel")
            if not isinstance(tunnel, dict) or not (metric := _metric(conn)):
                continue
            for field in ("remote_addr", "resolved_remote_addr"):
                matches = requested.get(connector(tunnel.get(field)))
                if matches:
                    if len(matches) == 1:
                        url = next(iter(matches))
                        if url not in result or result[url].latency_ms is None:
                            result[url] = metric
                    break
    return result
