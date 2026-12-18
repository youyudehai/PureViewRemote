"""Windows-only smoke test: python -m tests.mesh_loopback from pureview-remote.

Private endpoints connect directly, then via a separate loopback-only shared node.
No PureView server, user config, desktop, device ID or login is involved.
"""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from link_route import UNKNOWN_ROUTE, inspect_peers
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
def _node(work, network, secret, address, rpc, args, *, private=True):
    work.mkdir()
    cmd = [
        str(CORE), "--machine-id", str(uuid4()), "--hostname", work.name,
        "--network-name", network, "--ipv4", f"{address}/24",
        "--no-tun", "--use-smoltcp", "--bind-device", "false",
        "--rpc-portal", f"{LOCAL}:{rpc}", "--default-protocol", "udp",
        # v2.6.4: explicitly empty lists disable STUN. Omission uses public defaults.
        "--stun-servers", "--stun-servers-v6", "--disable-ipv6", "--disable-upnp",
        "--disable-udp-hole-punching", "--disable-tcp-hole-punching", "--disable-sym-hole-punching",
        # Only the manually specified UDP peer is allowed. --need-p2p requests extra probes.
        "--disable-p2p", "--private-mode", "true" if private else "false", *args,
    ]
    with (work / "errors.txt").open("wb") as errors:
        proc = subprocess.Popen(cmd, cwd=work, env={**_environment(work), "ET_NETWORK_SECRET": secret},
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


def _peers(work, rpc):
    try:
        result = subprocess.run(
            [str(CLI), "-p", f"{LOCAL}:{rpc}", "-o", "json", "peer"],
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


def _verify(nodes, work, rpc, service, probe, forward):
    probe.connect((LOCAL, forward))
    deadline = time.monotonic() + 25
    relayed = "relay" in nodes
    ready = received = False
    while time.monotonic() < deadline:
        for role, proc in nodes.items():
            if proc.poll() is not None:
                raise RuntimeError(f"EasyTier {role} exited with code {proc.returncode}")
        ready = _route_ready(_peers(work, rpc), relayed)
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


def _round_trip(work, *, relayed):
    work.mkdir()
    with _local_socket() as service, _local_socket() as probe, ExitStack() as stack:
        host_rpc, client_rpc, relay_rpc = _ports(socket.SOCK_STREAM, 3)
        listener, forward = _ports(socket.SOCK_DGRAM, 2)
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
        nodes["client"] = stack.enter_context(_node(
            work / "pv-client", network, secret, client_ip, client_rpc,
            [*outbound, "--port-forward", f"udp://{LOCAL}:{forward}/{HOST_IP}:{service.getsockname()[1]}"],
        ))
        _verify(nodes, work, client_rpc, service, probe, forward)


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


if __name__ == "__main__":
    main()
