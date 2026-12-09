"""A test-owned network world for the agent internet tests (#1130 slice 2). Not product code.

``tests/test_agent_network_egress.py`` runs it as::

    unshare --user --map-root-user --net --mount python -m tests.support.agent_egress_world SPEC

Inside, this process's network namespace stands in for the host ("H"). One
thread enters a second namespace ("R", the stand-in internet) with
``unshare(CLONE_NEWNET)``, links it to H with a veth pair and serves TCP on
the TEST-NET-3 address 203.0.113.1. H's resolver is a fake DNS server on
127.0.0.53 (like systemd-resolved), named by a resolv.conf bound over H's own.
H's address 198.51.100.1 plays the host's own public address. Seraph's real
launcher (``process_runtime_manager``, real bwrap and real pasta) then runs
agent commands here and the observations are printed as one JSON line. No
packet leaves the test's namespaces, and nothing waits on a clock: every
expected outcome is immediate (a reply, EACCES from a prohibit route, or
ECONNREFUSED on a loopback without a listener).
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading

PUBLIC_ADDRESS = "203.0.113.1"
HOST_ADDRESS = "198.51.100.1"
ADDED_HOST_ADDRESS = "198.51.100.77"
HOST_RESOLVER = "127.0.0.53"
PUBLIC_NAME = "public.seraph.test"
GATEWAY_ADDRESS = "192.0.2.1"
ANYIP_PREFIX = "203.0.112.0/24"


def _ip(*args: str) -> None:
    subprocess.run(["ip", *args], check=True, capture_output=True)


def _serve_tcp(server: socket.socket, greeting: bytes) -> None:
    def loop() -> None:
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with connection:
                connection.sendall(greeting)

    threading.Thread(target=loop, daemon=True).start()


def _dns_answer(query: bytes) -> bytes:
    """An A answer (203.0.113.1) for names under seraph.test; NXDOMAIN otherwise."""
    header, rest = query[:12], query[12:]
    end = rest.index(b"\0") + 5  # the name, then QTYPE and QCLASS
    question = rest[:end]
    labels, offset = [], 0
    while rest[offset]:
        length = rest[offset]
        labels.append(rest[offset + 1:offset + 1 + length].decode())
        offset += 1 + length
    name = ".".join(labels)
    known = name.endswith("seraph.test")
    flags = 0x8180 if known else 0x8183
    reply = header[:2] + struct.pack(">HHHHH", flags, 1, 1 if known else 0, 0, 0) + question
    if known:
        reply += struct.pack(">HHHIH", 0xC00C, 1, 1, 60, 4) + socket.inet_aton(PUBLIC_ADDRESS)
    return reply


def _serve_dns(server: socket.socket, seen: list[str]) -> None:
    def loop() -> None:
        while True:
            try:
                query, peer = server.recvfrom(512)
            except OSError:
                return
            seen.append(peer[0])
            server.sendto(_dns_answer(query), peer)

    threading.Thread(target=loop, daemon=True).start()


def _stand_in_internet() -> tuple[int, int]:
    """Build R from a thread of its own; returns the ports of its servers on 203.0.113.1 and 192.0.2.1.

    192.0.2.1 is also pasta's gateway address inside the agent network: with
    ``--no-map-gw`` a connect there leaves through pasta like any other
    address and reaches R's server, never host loopback.
    """
    result: dict = {}

    def build() -> None:
        try:
            os.unshare(os.CLONE_NEWNET)  # only this thread (and what it forks) is in R
            _ip("link", "set", "lo", "up")
            # The peer end is created straight in H (this process's leader namespace).
            _ip("link", "add", "vr", "type", "veth", "peer", "name", "vh", "netns", str(os.getpid()))
            _ip("addr", "add", "198.51.100.2/24", "dev", "vr")
            _ip("link", "set", "vr", "up")
            _ip("addr", "add", f"{PUBLIC_ADDRESS}/32", "dev", "lo")
            _ip("addr", "add", f"{GATEWAY_ADDRESS}/32", "dev", "lo")
            _ip("route", "add", "default", "via", HOST_ADDRESS)
            server = socket.create_server((PUBLIC_ADDRESS, 0))  # created in R, served from any thread
            _serve_tcp(server, b"public-hello")
            result["port"] = server.getsockname()[1]
            gateway = socket.create_server((GATEWAY_ADDRESS, 0))
            _serve_tcp(gateway, b"gateway-remote")
            result["gateway_port"] = gateway.getsockname()[1]
        except BaseException as exc:  # reported by the caller
            result["error"] = repr(exc)

    thread = threading.Thread(target=build)
    thread.start()
    thread.join()
    if "error" in result:
        raise RuntimeError(result["error"])
    return result["port"], result["gateway_port"]


AGENT_SCRIPT = r"""
import errno, json, socket, struct, sys
def name(exc):
    return errno.errorcode.get(exc.errno, str(exc.errno))
def tcp(address, port):
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect((address, port))
        return "connected:" + client.recv(64).decode()
    except OSError as exc:
        return name(exc)
    finally:
        client.close()
def dns(server):
    query = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + b"\x06public\x06seraph\x04test\x00" + struct.pack(">HH", 1, 1)
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        client.connect((server, 53))
        client.send(query)
        reply = client.recv(512)
        return "answered:" + socket.inet_ntoa(reply[-4:])
    except OSError as exc:
        return name(exc)
    finally:
        client.close()
def lookup():
    try:
        return socket.gethostbyname("public.seraph.test")
    except OSError as exc:
        return "failed:" + type(exc).__name__
targets = json.loads(sys.argv[1])
out = {"lookup": lookup(), "dns_forward": dns("192.0.2.53"), "dns_host_resolver": dns(targets["resolver"]),
       "dns_host_address": dns(targets["host"])}
for label, (address, port) in targets["tcp"].items():
    out[label] = tcp(address, port)
def tcp6(address, port, interface):
    client = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        scope = socket.if_nametoindex(interface) if interface else 0
    except OSError:
        client.close()
        return "no_interface"
    try:
        client.connect((address, port, 0, scope))
        return "connected:" + client.recv(64).decode()
    except OSError as exc:
        return name(exc)
    finally:
        client.close()
for label, (address, port, interface) in targets["tcp6"].items():
    out[label] = tcp6(address, port, interface)
out["ipv6_state"] = ipv6_state("seraph0")
print(json.dumps(out))
"""


@contextmanager
def _session(session_id: str):
    from src.approval.runtime import reset_runtime_context, set_runtime_context

    tokens = set_runtime_context(session_id, "high_risk")
    try:
        yield
    finally:
        reset_runtime_context(tokens)


def main() -> None:
    spec = json.loads(sys.argv[1])
    _ip("link", "set", "lo", "up")
    public_port, gateway_port = _stand_in_internet()
    _ip("addr", "add", f"{HOST_ADDRESS}/24", "dev", "vh")
    _ip("link", "set", "vh", "up")
    _ip("route", "add", "default", "via", "198.51.100.2")
    # An AnyIP local route: the host answers for a whole prefix on lo (/24 host LOCAL).
    _ip("route", "add", "local", ANYIP_PREFIX, "dev", "lo")
    resolver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    resolver.bind((HOST_RESOLVER, 53))
    resolver_seen: list[str] = []
    _serve_dns(resolver, resolver_seen)
    resolv = Path(tempfile.mkdtemp(prefix="seraph-world-")) / "resolv.conf"
    resolv.write_text(f"nameserver {HOST_RESOLVER}\n")
    subprocess.run(["mount", "--bind", str(resolv), "/etc/resolv.conf"], check=True, capture_output=True)
    # Host services: one on every host address, one on host loopback only.
    # Dual-stack: the host service also answers on IPv6, which the agent must never reach.
    every_address = socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True)
    _serve_tcp(every_address, b"host-service")
    # Host loopback listens on the gateway server's port too: a gateway mapped to host
    # loopback would answer "host-loopback" instead of R's "gateway-remote".
    loopback = socket.create_server(("127.0.0.1", gateway_port))
    _serve_tcp(loopback, b"host-loopback")
    service_port, loopback_port = every_address.getsockname()[1], loopback.getsockname()[1]

    # The workspace comes in as WORKSPACE_DIR (set by the test for this process only).
    from src.execution.process_isolation import IPV6_STATE_SOURCE
    from src.tools.process_tools import process_runtime_manager, process_sandbox_report

    report = process_sandbox_report()
    script = Path(spec["workspace"]) / "work" / "egress_probe.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(IPV6_STATE_SOURCE + AGENT_SCRIPT)
    targets = {"resolver": HOST_RESOLVER, "host": HOST_ADDRESS, "tcp": {
        "public": [PUBLIC_ADDRESS, public_port],
        "host_address": [HOST_ADDRESS, service_port],
        "host_loopback": ["127.0.0.1", loopback_port],
        "metadata": ["169.254.169.254", 80],
        "private_10": ["10.1.2.3", 80],
        "private_172": ["172.16.5.5", 80],
        "private_192": ["192.168.1.1", 80],
        "cgnat": ["100.64.1.1", 80],
        "gateway_to_host_loopback": [GATEWAY_ADDRESS, loopback_port],
        "anyip_host": ["203.0.112.5", service_port],
    }, "tcp6": {
        "ipv6_link_local": ["fe80::1", service_port, "seraph0"],
        "ipv6_mapped_private": ["::ffff:10.1.2.3", 80, ""],
        "ipv6_mapped_host": [f"::ffff:{HOST_ADDRESS}", service_port, ""],
    }}

    def run(extra: dict | None = None) -> dict:
        wanted = {**targets, "tcp": {**targets["tcp"], **(extra or {})}, "tcp6": targets["tcp6"]}
        result = process_runtime_manager.run_command(command="python3",
                                                     args_json=json.dumps(["work/egress_probe.py", json.dumps(wanted)]),
                                                     timeout_seconds=120)
        if result.get("exit_code") != 0:
            return {"error": result}
        return json.loads(result["stdout"])

    output: dict = {"report": report}
    with _session("world"):
        # A background process keeps the session's network between the two runs.
        (script.parent / "idle.py").write_text("import signal\nsignal.pause()\n")
        process_runtime_manager.start_process(command="python3", args_json=json.dumps(["work/idle.py"]))
        output["first"] = run()
        network = process_runtime_manager._networks["world"]
        output["first_host_blocks"] = list(network.host_blocks)
        # The host gains an address while the session's network lives: the next
        # launch re-reads the host's addresses and blocks it (#1130 Q6).
        _ip("addr", "add", f"{ADDED_HOST_ADDRESS}/32", "dev", "vh")
        # Without the re-read this would reach the host service listening on every address.
        output["second"] = run({"added_host_address": [ADDED_HOST_ADDRESS, service_port]})
        output["second_host_blocks"] = list(network.host_blocks)
        output["same_network"] = process_runtime_manager._networks.get("world") is network
        pasta_pid = network.pasta.pid if network.pasta is not None else None
    output["resolver_queries_from"] = sorted(set(resolver_seen))
    process_runtime_manager.stop_processes_for_session("world")
    receipt = process_runtime_manager.last_session_cleanup_receipt or {}
    output["teardown"] = {key: receipt.get(key) for key in ("agent_network", "stopped", "unknown")}
    try:
        os.kill(pasta_pid, 0) if pasta_pid is not None else None
        output["pasta_after_teardown"] = "running" if pasta_pid is not None else "none"
    except ProcessLookupError:
        output["pasta_after_teardown"] = "gone"
    print(json.dumps(output))


if __name__ == "__main__":
    main()
