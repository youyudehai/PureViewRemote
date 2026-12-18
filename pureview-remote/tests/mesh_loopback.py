"""Windows-only smoke test: python -m tests.mesh_loopback from pureview-remote.

Two bundled EasyTier processes, one explicit loopback peer and two UDP sockets.
No PureView server, user config, desktop, device ID or login is involved.
"""

from contextlib import contextmanager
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

from link_route import inspect_peers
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


def _port_pair(kind):
    # Keep both reservations live until the OS has assigned distinct ports.
    with _local_socket(kind) as first, _local_socket(kind) as second:
        return first.getsockname()[1], second.getsockname()[1]


def _environment(work):
    # Do not inherit ET_* config, public peers, proxies or runner credentials.
    system = os.environ["SystemRoot"]
    return {
        "SystemRoot": system, "WINDIR": system, "PATH": str(Path(system) / "System32"),
        **{k: str(work) for k in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "TMP", "TEMP")},
    }


@contextmanager
def _node(work, network, secret, address, rpc, args):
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
        "--disable-p2p", "--private-mode", "true", *args,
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


def _verify(host, client, work, rpc, service, probe, forward):
    probe.connect((LOCAL, forward))
    deadline = time.monotonic() + 25
    found = direct = received = False
    while time.monotonic() < deadline:
        for role, proc in (("host", host), ("client", client)):
            if proc.poll() is not None:
                raise RuntimeError(f"EasyTier {role} exited with code {proc.returncode}")
        public, found, direct, _ = inspect_peers(_peers(work, rpc), HOST_IP)
        if public:
            raise RuntimeError("Unexpected public peer in isolated mesh")
        if not (found and direct):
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
    raise RuntimeError(f"Loopback mesh timed out (target={found}, direct={direct}, hello={received})")


def main():
    if sys.platform != "win32":
        raise SystemExit("This integration test requires the bundled Windows binaries")
    if (BIN / "version.txt").read_text().strip() != "v2.6.4":
        raise RuntimeError("Review EasyTier isolation flags before testing another version")
    with TemporaryDirectory(prefix="pureview-loopback-") as tmp, _local_socket() as service, _local_socket() as probe:
        work = Path(tmp)
        for binary in (CORE, CLI):
            result = subprocess.run([str(binary), "--version"], cwd=work, env=_environment(work),
                                    timeout=5, capture_output=True, check=True)
            if b"2.6.4" not in result.stdout:
                raise RuntimeError(f"Unexpected embedded version of {binary.name}")
        host_rpc, client_rpc = _port_pair(socket.SOCK_STREAM)
        listener, forward = _port_pair(socket.SOCK_DGRAM)
        network = "pv-test-" + secrets.token_hex(8)
        secret = secrets.token_hex(32)
        client_ip = f"10.126.126.{2 + secrets.randbelow(253)}"
        host_args = ["-l", f"udp://{LOCAL}:{listener}"]
        client_args = [
            "--no-listener", "--peers", f"udp://{LOCAL}:{listener}",
            "--port-forward", f"udp://{LOCAL}:{forward}/{HOST_IP}:{service.getsockname()[1]}",
        ]
        with (
            _node(work / "pv-host", network, secret, HOST_IP, host_rpc, host_args) as host,
            _node(work / "pv-client", network, secret, client_ip, client_rpc, client_args) as client,
        ):
            _verify(host, client, work, client_rpc, service, probe, forward)
    print("EasyTier v2.6.4 loopback: direct peer and forwarded UDP HELLO verified")


if __name__ == "__main__":
    main()
