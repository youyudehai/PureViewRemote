"""Windows-only smoke test: python -m tests.mesh_loopback from pureview-remote.

Private endpoints connect directly, via one shared node, then via competing relays.
The mobile path forwards a real WSS exchange over TCP using ET_PORT_FORWARD.
No PureView server, user config, desktop, device ID or login is involved.
"""

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import math
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Timer
import time
from uuid import uuid4

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidMessage

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from link_route import UNKNOWN_ROUTE, active_relay_label, inspect_peers
from manual_path import ManualPath
from node_metrics import measurements
from relay_metrics import relay_snapshot
from relay_probe import probe_missing
from session_path import SessionPath, Transfer
from tls_cert import create_ssl_context
from udp_proto import C_HELLO, MAGIC, S_HELLO_OK

BIN = ROOT / "bin" / "easytier"
CORE = BIN / "easytier-core.exe"
CLI = BIN / "easytier-cli.exe"
LOCAL = "127.0.0.1"
HOST_IP = "10.126.126.1"
HELLO = MAGIC + bytes([C_HELLO])
HELLO_OK = MAGIC + bytes([S_HELLO_OK])


def _local_socket(kind=socket.SOCK_DGRAM):
    sock = socket.socket(socket.AF_INET, kind)
    sock.bind((LOCAL, 0))
    sock.settimeout(0.35)
    return sock


def _ports(kind, count):
    # Keep all reservations live until the OS has assigned distinct ports.
    with ExitStack() as sockets:
        return [sockets.enter_context(_local_socket(kind)).getsockname()[1] for _ in range(count)]


def _environment(work):
    # Do not inherit ET_* config, public peers, proxies or runner credentials.
    system = os.environ["SystemRoot"]
    return {
        "SystemRoot": system, "WINDIR": system, "PATH": str(Path(system) / "System32"),
        **{k: str(work) for k in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "TMP", "TEMP")},
    }


@contextmanager
def _node(work, network, secret, address, rpc, args, *, private=True, automatic=False, tcp_forward=None):
    work.mkdir()
    cmd = [
        str(CORE), "--machine-id", str(uuid4()), "--hostname", work.name,
        "--network-name", network, "--ipv4", f"{address}/24",
        "--no-tun", "--use-smoltcp", "--bind-device", "false",
        "--rpc-portal", f"{LOCAL}:{rpc}", "--default-protocol", "udp",
        # v2.6.4: explicitly empty lists disable STUN. Omission uses public defaults.
        "--stun-servers", "--stun-servers-v6", "--disable-ipv6", "--disable-upnp",
        "--disable-udp-hole-punching", "--disable-tcp-hole-punching", "--disable-sym-hole-punching",
        # The automatic test endpoints use --no-listener. Only the two
        # explicit loopback relay processes can accept connections.
        *([] if automatic else ["--disable-p2p"]), "--private-mode", "true" if private else "false", *args,
    ]
    env = {**_environment(work), "ET_NETWORK_SECRET": secret}
    if tcp_forward is not None:
        # Android passes only this loopback TCP forward, without a CLI override.
        local_port, service_port = tcp_forward
        env["ET_PORT_FORWARD"] = f"tcp://{LOCAL}:{local_port}/{HOST_IP}:{service_port}"
    with (work / "errors.txt").open("wb") as errors:
        proc = subprocess.Popen(cmd, cwd=work, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors)
    try:
        yield proc
    except Exception:
        if proc.poll() == 2:
            diagnostic = (work / "errors.txt").read_text("utf-8", errors="replace")
            print(diagnostic.replace(secret, "[redacted]")[:400])
        raise
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=4)


def _snapshot(work, rpc, command, *, verbose=False):
    options = ["-v"] if verbose else []
    try:
        result = subprocess.run(
            [str(CLI), "-p", f"{LOCAL}:{rpc}", *options, "-o", "json", command],
            cwd=work, env=_environment(work), capture_output=True, timeout=2,
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
    except (ValueError, subprocess.TimeoutExpired):
        pass  # The RPC listener can take a moment to start.
    return None


def _route_ready(peers, relayed):
    public, found, direct, label = inspect_peers(peers, HOST_IP)
    if not relayed:
        if public:
            raise RuntimeError("Unexpected shared node in direct mesh")
        return found and direct

    if direct:
        raise RuntimeError("Private endpoints bypassed the shared node")
    if not (public and found and label and label != UNKNOWN_ROUTE):
        return False
    # v2.6.4 adds PublicServer_ to the shared node's hostname in foreign
    # networks. Only that local process should be present as a public peer.
    servers = {p["hostname"] for p in peers if str(p.get("hostname", "")).startswith("PublicServer_")}
    if servers != {"PublicServer_pv-relay"}:
        raise RuntimeError("Unexpected shared node in loopback mesh")
    return any(p.get("ipv4") == HOST_IP and p.get("cost") == "relay(2)" for p in peers)


def _mesh_ready(nodes, work, rpc):
    for role, proc in nodes.items():
        if proc.poll() is not None:
            raise RuntimeError(f"EasyTier {role} exited with code {proc.returncode}")
    return _route_ready(_snapshot(work, rpc, "peer"), "relay" in nodes)


def _verify(nodes, work, rpc, service, probe, forward):
    probe.connect((LOCAL, forward))
    deadline = time.monotonic() + 25
    relayed = "relay" in nodes
    ready = received = False
    while time.monotonic() < deadline:
        ready = _mesh_ready(nodes, work, rpc)
        if not ready:
            time.sleep(0.35)
            continue

        # The probe talks only to the client forwarder. The service replies
        # only to the host's local smoltcp socket, never directly to the probe.
        try:
            probe.send(HELLO)
            request, sender = service.recvfrom(64)
            if request != HELLO or sender[0] != LOCAL or sender == probe.getsockname():
                raise RuntimeError("Unexpected datagram at local HELLO service")
            received = True
            service.sendto(HELLO_OK, sender)
            reply, source = probe.recvfrom(64)
            if source != (LOCAL, forward) or reply != HELLO_OK:
                raise RuntimeError("Unexpected forwarded HELLO response")
            return
        except (TimeoutError, ConnectionResetError):
            continue  # A first datagram may race smoltcp socket setup.
    raise RuntimeError(f"Loopback mesh timed out (relay={relayed}, route={ready}, hello={received})")


async def _verify_wss(work, service, forward):
    """Exercise the Android /ws address, TLS name and a multi-segment exchange."""
    certs = work / "test-certs"
    server_tls = create_ssl_context(ips=[HOST_IP], certs_dir=certs)
    client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_tls.load_verify_locations(cafile=str(certs / "server.crt"))
    authority = f"{HOST_IP}:{service.getsockname()[1]}"
    request, response = secrets.token_bytes(4096), secrets.token_bytes(8192)

    async def handler(ws):
        if (ws.remote_address[0] != LOCAL or ws.request.path != "/ws"
                or ws.request.headers.get("Host") != authority):
            raise RuntimeError("Unexpected forwarded WebSocket connection")
        if await asyncio.wait_for(ws.recv(), 3) != request:
            raise RuntimeError("Unexpected forwarded WebSocket request")
        await ws.send(response)

    # No proxy lookup or physical connection to HOST_IP. The URI and TLS name
    # use the mesh IP, while the only TCP destination is the local forwarder.
    async with serve(handler, sock=service, ssl=server_tls, compression=None,
                     open_timeout=3, close_timeout=1):
        deadline = time.monotonic() + 12
        while True:
            try:
                async with connect(f"wss://{authority}/ws", host=LOCAL, port=forward, proxy=None,
                                   ssl=client_tls, server_hostname=HOST_IP, compression=None,
                                   open_timeout=3, close_timeout=1) as ws:
                    await ws.send(request)
                    if await asyncio.wait_for(ws.recv(), 3) != response:
                        raise RuntimeError("Unexpected forwarded WebSocket response")
                    return
            except ssl.SSLCertVerificationError:
                raise
            except (OSError, InvalidMessage, ConnectionClosed):
                # The route can be visible before the local forwarder is usable.
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.25)


def _round_trip(work, *, relayed, mobile=False):
    work.mkdir()
    with ExitStack() as stack:
        service = stack.enter_context(_local_socket(socket.SOCK_STREAM if mobile else socket.SOCK_DGRAM))
        if not mobile:
            # Reserve the UDP source before choosing the listener and forward ports.
            probe = stack.enter_context(_local_socket())
        host_rpc, client_rpc, relay_rpc, tcp_port = _ports(socket.SOCK_STREAM, 4)
        listener, udp_port = _ports(socket.SOCK_DGRAM, 2)
        network = "pv-test-" + secrets.token_hex(8)
        secret = secrets.token_hex(32)
        client_ip = f"10.126.126.{2 + secrets.randbelow(253)}"
        endpoint = f"udp://{LOCAL}:{listener}"
        outbound = ["--no-listener", "--peers", endpoint]
        nodes = {}
        if relayed:
            # Both private nodes dial the same loopback listener. Neither has
            # an inbound listener, so only the shared process can forward.
            nodes["relay"] = stack.enter_context(_node(
                work / "pv-relay", "pv-shared-" + secrets.token_hex(8), secrets.token_hex(32),
                "10.127.127.1", relay_rpc, ["-l", endpoint, "--relay-network-whitelist", network],
                private=False,
            ))
        nodes["host"] = stack.enter_context(_node(
            work / "pv-host", network, secret, HOST_IP, host_rpc, outbound if relayed else ["-l", endpoint],
        ))
        port = service.getsockname()[1]
        if mobile:
            nodes["client"] = stack.enter_context(_node(
                work / "pv-client", network, secret, client_ip, client_rpc, outbound,
                tcp_forward=(tcp_port, port),
            ))
            deadline = time.monotonic() + 25
            while not _mesh_ready(nodes, work, client_rpc):
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Mobile loopback route timed out (relay={relayed})")
                time.sleep(0.35)
            asyncio.run(_verify_wss(work, service, tcp_port))
            return
        nodes["client"] = stack.enter_context(_node(
            work / "pv-client", network, secret, client_ip, client_rpc,
            [*outbound, "--port-forward", f"udp://{LOCAL}:{udp_port}/{HOST_IP}:{port}"],
        ))
        _verify(nodes, work, client_rpc, service, probe, udp_port)
        if not relayed:
            _check_live_snapshot(work, client_rpc, (), 0, ())


def _bridge(sock, relay_port, delay, counts, stopped):
    """A client-to-relay loopback link with independent, fixed one-way delay."""
    relay = (LOCAL, relay_port)
    client = None
    pending = deque()
    while not stopped.is_set():
        try:
            # A queue avoids serializing bursts or blocking the reverse direction.
            while pending and pending[0][0] <= time.monotonic():
                _, payload, destination = pending.popleft()
                sock.sendto(payload, destination)
            wait = pending[0][0] - time.monotonic() if pending else 0.05
            sock.settimeout(max(0.001, wait))
            payload, sender = sock.recvfrom(65535)
        except (TimeoutError, ConnectionResetError, ConnectionRefusedError):
            continue  # A stopped relay can trigger local UDP connection resets.
        if sender[0] != LOCAL:
            raise RuntimeError("Non-loopback datagram at relay bridge")
        if sender != relay:
            client = sender
        if client is None:
            continue
        if len(payload) >= 900:
            counts[int(sender == relay)] += 1
        pending.append((time.monotonic() + delay, payload, client if sender == relay else relay))


def _route_to(routes, target_ip):
    return next((row for row in routes if row["ipv4"].split("/")[0] == target_ip), {})


def _check_payloads(service, probe, counts):
    """Verify the selected bridge actually carried data in both directions."""
    sent, returned = counts
    complete = 0
    for _ in range(8):
        # Random bytes make each request unique and larger than a normal keepalive.
        request = HELLO + secrets.token_bytes(900)
        try:
            probe.send(request)
            packet, sender = service.recvfrom(2048)
            if packet != request or sender[0] != LOCAL or sender == probe.getsockname():
                raise RuntimeError("Invalid UDP payload at private host")
            service.sendto(HELLO_OK + packet[len(HELLO):], sender)
            if probe.recv(2048) != HELLO_OK + request[len(HELLO):]:
                raise RuntimeError("Invalid UDP response through selected relay")
        except (TimeoutError, ConnectionResetError):
            continue  # Allow first-packet loss while smoltcp sets up its socket.
        complete += 1
        if complete == 4:
            break
    if complete != 4 or counts[0] - sent < 4 or counts[1] - returned < 4:
        raise RuntimeError("The selected relay did not carry both directions of the UDP burst")


def _wait_for_choice(work, nodes, jobs, client_rpc, host_rpc, client_ip, expected):
    # EasyTier v2.6.4 peer_center/server.rs hashes edge IDs, not costs.
    # A 60s re-report may not replace startup costs (1 or unknown=500)
    # until instance.rs expires the map digest after >120s and polls again
    # every 15s. Cover a complete refresh without delaying successful runs.
    deadline = time.monotonic() + (190 if expected == "fast" else 50)
    stable = 0
    edges = []
    while time.monotonic() < deadline:
        for job in jobs:
            if job.done():
                job.result()
                raise RuntimeError("Relay bridge stopped unexpectedly")
        for name, proc in nodes.items():
            if proc.poll() is not None:
                raise RuntimeError(f"EasyTier {name} exited with code {proc.returncode}")
        client = _snapshot(work, client_rpc, "route") or []
        host = _snapshot(work, host_rpc, "route") or []
        paths = (_route_to(client, HOST_IP), _route_to(host, client_ip))
        # Default LeastHop uses edge costs to break equal-hop ties. The CLI's
        # *_lat_first fields describe a different policy and must not be used.
        chosen = all(row.get("path_len") == 2 and row.get("next_hop_hostname") == f"PublicServer_pv-{expected}"
                     for row in paths)
        if expected == "fast":
            # Confirm both relays have direct links to BOTH private endpoints.
            edges = [{row["hostname"]: row["path_latency"] for row in rows if row["path_len"] == 1}
                     for rows in (client, host)]
            names = {"PublicServer_pv-fast", "PublicServer_pv-slow"}
            slow = edges[0].get("PublicServer_pv-slow", 0)
            chosen = (chosen and all(names <= edge.keys() for edge in edges) and 60 <= slow < 500
                      and all(0 < row["path_latency"] < slow for row in paths))
        stable = stable + 1 if chosen else 0
        if stable >= 3:
            return
        time.sleep(0.75)
    last = [(row.get("next_hop_hostname"), row.get("path_latency")) for row in paths]
    raise RuntimeError(f"Expected two-hop routes via {expected}, last next hops and costs: {last}, edges: {edges}")


def _metric_schema(pairs, urls):
    """Report field names and our test URLs only. Verbose CLI data includes keys."""
    if not isinstance(pairs, list):
        return type(pairs).__name__
    details = []
    for pair in pairs:
        peer = pair.get("peer") if isinstance(pair, dict) else None
        if not isinstance(peer, dict) or not isinstance(peer.get("conns"), list):
            continue
        for conn in peer["conns"]:
            if not isinstance(conn, dict):
                continue
            endpoints = []
            tunnel = conn.get("tunnel")
            for field in ("remote_addr", "resolved_remote_addr"):
                value = tunnel.get(field) if isinstance(tunnel, dict) else None
                url = value.get("url") if isinstance(value, dict) else value
                if isinstance(url, str) and url.rstrip("/") in urls:
                    endpoints.append(url)
            stats = conn.get("stats")
            keys = sorted(stats) if isinstance(stats, dict) else type(stats).__name__
            details.append((endpoints, keys, "loss_rate" in conn))
    return f"(matched URLs, stats keys, has loss_rate)={details}"


def _check_metrics(samples, urls, pairs=None):
    for url in urls:
        metric = samples.get(url)
        latency = getattr(metric, "latency_ms", None)
        loss = getattr(metric, "loss_pct", None)
        if not (type(latency) in (int, float) and math.isfinite(latency) and latency > 0
                and type(loss) in (int, float) and 0 <= loss <= 100):
            detail = f", CLI schema: {_metric_schema(pairs, urls)}" if pairs is not None else ""
            raise RuntimeError(f"Expected positive RTT and 0–100% loss at {url}, "
                               f"got {latency} ms, {loss}%{detail}")


def _check_live_snapshot(work, rpc, urls, expected, required):
    """Check actual next hop and candidate readings against the same CLI sample."""
    groups = tuple({url: url} for url in urls)
    aliases = {url: url for url in urls}
    expected_label = urls[expected - 1].removeprefix("udp://") if expected else ""
    deadline = time.monotonic() + 6
    while True:
        pairs = _snapshot(work, rpc, "peer", verbose=True)
        index, links = relay_snapshot(pairs, HOST_IP, groups)
        label = active_relay_label(pairs, HOST_IP, list(urls))
        if index == expected and label == expected_label and all(i in links for i in required):
            samples = measurements(pairs, aliases)
            _check_metrics(samples, [urls[i - 1] for i in required], pairs)
            for i in required:
                if links[i] != samples[urls[i - 1]]:
                    raise RuntimeError(f"Automatic relay metric does not match live socket for fixture {i}")
            return links
        # Route discovery can precede the first heartbeat. A zero/zero
        # initialization pair must never count as a successful measurement.
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Expected path {expected} and measured relays {required}, "
                               f"got path {index}, measured {sorted(links)}. "
                               f"CLI schema: {_metric_schema(pairs, urls)}")
        time.sleep(0.35)


def _standalone_probe(work):
    """Test the production probe against two temporary loopback-only shared nodes."""
    work.mkdir()
    with ExitStack() as stack:
        *ports, tcp = _ports(socket.SOCK_STREAM, 3)
        udp = next(port for port in _ports(socket.SOCK_DGRAM, 2) if port != tcp)
        urls = [f"tcp://{LOCAL}:{tcp}", f"udp://{LOCAL}:{udp}"]
        for index, (rpc, url) in enumerate(zip(ports, urls)):
            # The probe creates its own random network. Leave the relay whitelist unset.
            stack.enter_context(_node(
                work / f"probe-{index}", "pv-shared-" + secrets.token_hex(8), secrets.token_hex(32),
                f"10.127.{index}.1", rpc, ["-l", url], private=False,
            ))
        deadline = time.monotonic() + 8
        for rpc in ports:
            while _snapshot(work, rpc, "peer") is None:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Probe fixture RPC did not start on {LOCAL}:{rpc}")
                time.sleep(0.2)
        stop = Event()
        watchdog = Timer(15, stop.set)
        watchdog.start()
        try:
            samples = probe_missing(urls, stop)
        finally:
            watchdog.cancel()
        if stop.is_set():
            raise RuntimeError("Standalone relay probe exceeded 15 seconds")
        _check_metrics(samples, urls)
        print("EasyTier loopback: standalone probe returned RTT and loss for both relays")


def _competing_relays(work):
    work.mkdir()
    with ExitStack() as stack:
        service, probe = (stack.enter_context(_local_socket()) for _ in range(2))
        bridges = {name: stack.enter_context(_local_socket()) for name in ("slow", "fast")}
        host_rpc, client_rpc, *relay_rpcs = _ports(socket.SOCK_STREAM, 4)
        forward, *listeners = _ports(socket.SOCK_DGRAM, 3)
        network, secret = "pv-test-" + secrets.token_hex(8), secrets.token_hex(32)
        client_ip = f"10.126.126.{2 + secrets.randbelow(253)}"
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        stopped = Event()
        stack.callback(stopped.set)
        nodes, counts, jobs = {}, {}, []
        for index, (name, sock) in enumerate(bridges.items()):
            port = listeners[index]
            nodes[name] = stack.enter_context(_node(
                work / f"pv-{name}", "pv-shared-" + secrets.token_hex(8), secrets.token_hex(32),
                f"10.127.{index}.1", relay_rpcs[index],
                ["-l", f"udp://{LOCAL}:{port}", "--relay-network-whitelist", network], private=False,
            ))
            counts[name] = [0, 0]
            jobs.append(pool.submit(_bridge, sock, port, 0.045 if name == "slow" else 0, counts[name], stopped))

        # List the slower peer first. Both end-to-end paths are two hops.
        # Only one client link needs extra delay to distinguish them.
        connectors = {name: f"udp://{LOCAL}:{sock.getsockname()[1]}" for name, sock in bridges.items()}
        nodes["host"] = stack.enter_context(_node(
            work / "pv-host", network, secret, HOST_IP, host_rpc,
            ["--no-listener", "--peers", *(f"udp://{LOCAL}:{p}" for p in listeners)],
        ))
        nodes["client"] = stack.enter_context(_node(
            work / "pv-client", network, secret, client_ip, client_rpc,
            ["--no-listener", "--peers", *connectors.values(),
             "--port-forward", f"udp://{LOCAL}:{forward}/{HOST_IP}:{service.getsockname()[1]}"],
        ))
        probe.connect((LOCAL, forward))
        urls = tuple(connectors.values())  # 1 = slow, 2 = fast
        for expected in ("fast", "slow"):
            if expected == "slow":
                fast = nodes.pop("fast")
                fast.terminate()
                fast.wait(timeout=4)
            _wait_for_choice(work, nodes, jobs, client_rpc, host_rpc, client_ip, expected)
            if expected == "fast":
                links = _check_live_snapshot(work, client_rpc, urls, 2, (1, 2))
                fast_ms, slow_ms = links[2].latency_ms, links[1].latency_ms
                if not (fast_ms < slow_ms and 60 <= slow_ms < 2000):
                    raise RuntimeError(f"Expected added delay on slow link, got fast={fast_ms} ms, slow={slow_ms} ms")
                print(f"EasyTier loopback: measured fast={fast_ms:.2f} ms, slow={slow_ms:.2f} ms")
            else:
                _check_live_snapshot(work, client_rpc, urls, 1, (1,))
            _check_payloads(service, probe, counts[expected])
            print(f"EasyTier loopback: two-hop route and bidirectional UDP verified via {expected} relay")


def _parallel_manual_path(work):
    """Switch one probe socket between two live instances, then retire only the manual one."""
    work.mkdir()
    with _local_socket() as service, _local_socket() as probe, ExitStack() as stack:
        host_rpc, auto_rpc, relay_rpc, manual_rpc, tcp = _ports(socket.SOCK_STREAM, 5)
        udp, original = _ports(socket.SOCK_DGRAM, 2)
        auto_url, manual_url = f"udp://{LOCAL}:{udp}", f"tcp://{LOCAL}:{tcp}"
        network, secret = "pv-test-" + secrets.token_hex(8), secrets.token_hex(32)
        host_port = service.getsockname()[1]
        for index, (name, rpc, url) in enumerate((("pv-auto", relay_rpc, auto_url),
                                                ("pv-selected", manual_rpc, manual_url))):
            stack.enter_context(_node(
                work / name, "pv-shared-" + secrets.token_hex(8), secrets.token_hex(32),
                f"10.127.{index}.1", rpc, ["-l", url, "--relay-network-whitelist", network], private=False,
            ))
        auto_ip, manual_ip = "10.126.126.2", "10.126.126.3"
        stack.enter_context(_node(
            work / "pv-host", network, secret, HOST_IP, host_rpc,
            ["--no-listener", "--peers", auto_url, manual_url], automatic=True,
        ))
        stack.enter_context(_node(
            work / "pv-client", network, secret, auto_ip, auto_rpc,
            ["--no-listener", "--peers", auto_url, "--port-forward",
             f"udp://{LOCAL}:{original}/{HOST_IP}:{host_port}"], automatic=True,
        ))

        def two_hops(rpc, target, relay):
            route = _route_to(_snapshot(work, rpc, "route") or [], target)
            return route.get("path_len") == 2 and route.get("next_hop_hostname") == f"PublicServer_{relay}"

        deadline = time.monotonic() + 40
        sources = {}
        # Use a synthetic authorized session. No user credentials or remote desktop.
        session = SessionPath(secrets.token_bytes(32))

        def hello(port, target, relay, ready):
            while time.monotonic() < deadline:
                if not ready() or not two_hops(host_rpc, target, relay):
                    time.sleep(0.25)
                    continue
                try:
                    probe.sendto(HELLO, (LOCAL, port))
                    request, sender = service.recvfrom(64)
                    if request != HELLO or sender[0] != LOCAL or sender == probe.getsockname():
                        raise RuntimeError(f"Unexpected packet or non-loopback source from {relay}: {sender}")
                    if sources.setdefault(target, sender) != sender:
                        raise RuntimeError(f"UDP source changed mid-test for {target}")
                    if len(set(sources.values())) != len(sources):
                        raise RuntimeError("Manual and automatic paths shared a host UDP source port")
                    service.sendto(HELLO_OK, sender)
                    if probe.recvfrom(64) == (HELLO_OK, (LOCAL, port)):
                        return
                except (TimeoutError, ConnectionResetError):
                    continue
            raise RuntimeError(f"Missing two-way route or UDP response via {relay} for {target}")

        def original_ready():
            return two_hops(auto_rpc, HOST_IP, "pv-auto")

        def migrate(port, target, serial):
            transfer = Transfer(session.key, serial)
            commits = 0
            end = min(deadline, time.monotonic() + 3)
            while time.monotonic() < end:
                try:
                    probe.sendto(transfer.packet(), (LOCAL, port))
                    data, sender = service.recvfrom(128)
                    if sender != sources[target]:
                        raise RuntimeError("Migration did not use the verified loopback address")
                    reply = session.handle(data, sender, time.monotonic())
                    if reply is None:
                        raise RuntimeError("Session rejected the migration proof")
                    response, changed = reply
                    commits += int(changed)
                    service.sendto(response, sender)
                    ack, source = probe.recvfrom(128)
                    if source == (LOCAL, port) and transfer.receive(ack):
                        if commits != 1 or session.address != sender:
                            raise RuntimeError("Session was not migrated exactly once")
                        return
                except (TimeoutError, ConnectionResetError):
                    continue
            raise RuntimeError("Session path transfer timed out")

        hello(original, auto_ip, "pv-auto", original_ready)
        selected = ManualPath(CORE, network, secret, manual_ip, HOST_IP, host_port, [manual_url])
        stack.callback(selected.close)
        selected.start()
        if selected.port == original:
            raise RuntimeError("Manual path reused the automatic UDP forwarder")
        hello(selected.port, manual_ip, "pv-selected", selected.confirmed)
        sample_deadline = min(deadline, time.monotonic() + 6)
        while selected.metric is None and time.monotonic() < sample_deadline:
            time.sleep(0.35)
            selected.confirmed()
        _check_metrics({manual_url: selected.metric}, [manual_url])
        print("EasyTier loopback: verified selected TCP relay RTT and loss from the confirmed path")
        migrate(selected.port, manual_ip, 1)
        hello(original, auto_ip, "pv-auto", original_ready)
        migrate(original, auto_ip, 2)
        hello(selected.port, manual_ip, "pv-selected", selected.confirmed)
        selected.close()
        hello(original, auto_ip, "pv-auto", original_ready)
    print("EasyTier loopback: authenticated path transfer and return used distinct stable 127.0.0.1 ports")


def main():
    if sys.platform != "win32":
        raise SystemExit("This integration test requires the bundled Windows binaries")
    if (BIN / "version.txt").read_text().strip() != "v2.6.4":
        raise RuntimeError("Review EasyTier isolation flags before testing another version")
    with TemporaryDirectory(prefix="pureview-loopback-") as tmp:
        work = Path(tmp)
        for binary in (CORE, CLI):
            result = subprocess.run([str(binary), "--version"], cwd=work, env=_environment(work),
                                    timeout=5, capture_output=True, check=True)
            if b"2.6.4" not in result.stdout:
                raise RuntimeError(f"Unexpected embedded version of {binary.name}")
        _round_trip(work / "direct", relayed=False)
        print("EasyTier v2.6.4 loopback: private direct peer and forwarded UDP HELLO verified")
        _round_trip(work / "relay", relayed=True)
        print("EasyTier v2.6.4 loopback: private endpoints, shared relay(2) and forwarded UDP HELLO verified")
        for path in ("direct", "relay"):
            _round_trip(work / f"mobile-{path}", relayed=path == "relay", mobile=True)
            print(f"EasyTier v2.6.4 loopback: {path} ET_PORT_FORWARD TCP and WSS /ws verified")
        _competing_relays(work / "competing")
        _standalone_probe(work / "probe")
        _parallel_manual_path(work / "manual")


if __name__ == "__main__":
    main()
