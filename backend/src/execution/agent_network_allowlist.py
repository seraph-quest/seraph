"""The operator allow-list for agent commands' private network (#1130 slice 3, ADR-039).

Off by default. The operator opens, in Settings only, the smallest pinholes
pasta gives: a port on this computer's loopback (TCP or UDP), or one host on
the local network (all its ports). Agents cannot change it: the file is
read-only to agent tools and the sandbox view (workspace registry), and the
agent network cannot reach Seraph's API.

The entries live in one private workspace JSON file. Each read validates them
again, so a hand-edited or restored file never widens anything: an unreadable
or invalid file means no allow-list (and a visible error), never a guess.
Entries that become unsafe after they were saved (one now names a Seraph
listener port, or a local-network host that is now this computer's own
address) are kept but not in effect, with a reason.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any, Iterable, Mapping

from config.settings import settings
from src.execution.process_isolation import (
    ALLOWLIST_LAN_RANGES,
    ALLOWLIST_MAX_ENTRIES,
    EMPTY_ALLOWLIST,
    PASTA_ADDRESS,
    AgentNetworkAllowList,
    local_networks,
)

SCHEMA_VERSION = "seraph.agent-network-allowlist.v1"
SETTINGS_FILE = "agent-network-settings.json"
SETTINGS_UNREADABLE = "agent_network_allowlist_unreadable"
INVALID = "agent_network_allowlist_invalid"
_MAX_SETTINGS_BYTES = 16_384
# Every port that reaches Seraph is always refused, so a loopback entry can
# never hand an agent the operator authority that local requests get (no-login
# mode), nor let it rewrite this very list through Settings. Besides the ports
# this process listens on right now:
# - the default backend ports: 8003 (native production), 8004 (development);
# - the frontend dev servers, which proxy /api and /ws to the backend with
#   X-Forwarded-For from 127.0.0.1: 3001 (./manage.sh local), 5173 (Vite's
#   default) and 3000 (the dev compose file's published port);
# - the common loopback HTTPS-ingress ports, which forward to Seraph from
#   127.0.0.1 (80, 443; 2019 is Caddy's admin API).
# The configured ports are added from the backend's environment: manage.sh
# passes LOCAL_BACKEND_PORT and LOCAL_FRONTEND_PORT to the local backend and
# PROD_HOST_BACKEND_PORT to the native production backend. A proxy to Seraph
# on any other port is not knowable here: the Settings page says so.
RESERVED_PORTS = frozenset({80, 443, 2019, 3000, 3001, 5173, 8003, 8004})
_PORT_ENVIRONMENT = ("PROD_HOST_BACKEND_PORT", "LOCAL_BACKEND_PORT", "LOCAL_FRONTEND_PORT")
# Tailscale's local service (MagicDNS and its API) inside 100.64/10: never a LAN host.
TAILSCALE_SERVICE = ipaddress.IPv4Address("100.100.100.100")
HOST_ADDRESSES_UNREADABLE = "host_addresses_unreadable"
_LAN_RANGES = tuple(ipaddress.IPv4Network(item) for item in ALLOWLIST_LAN_RANGES)
_PASTA_SUBNET = ipaddress.IPv4Network(f"{PASTA_ADDRESS}/24", strict=False)
_lock = threading.Lock()


class AllowListInvalid(ValueError):
    """An entry the validator refuses; ``index`` is its position, ``reason`` a typed code."""

    def __init__(self, reason: str, message: str, index: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.index = index


@dataclass(frozen=True)
class AllowListState:
    """What Settings shows: the saved entries, the ones in effect, and why any are not."""

    configured: AgentNetworkAllowList
    effective: AgentNetworkAllowList
    inactive: tuple[dict, ...]
    error_code: str | None


def settings_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / SETTINGS_FILE


def seraph_ports() -> frozenset[int]:
    """Ports a loopback entry may never name: Seraph's own listeners and the reserved ports."""
    ports = set(RESERVED_PORTS)
    for name in _PORT_ENVIRONMENT:
        try:
            port = int(os.environ.get(name, ""))
        except ValueError:
            continue
        if 0 < port < 65536:
            ports.add(port)
    ports.update(listening_ports())
    return frozenset(ports)


def listening_ports(proc: Path = Path("/proc/self")) -> frozenset[int]:
    """TCP ports this process listens on (its own sockets only), read from ``/proc``; empty elsewhere."""
    if sys.platform != "linux":
        return frozenset()
    inodes: set[str] = set()
    try:
        for name in os.listdir(proc / "fd"):
            try:
                target = os.readlink(proc / "fd" / name)
            except OSError:
                continue
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
    except OSError:
        return frozenset()
    ports: set[int] = set()
    for table in ("tcp", "tcp6"):
        try:
            lines = (proc / "net" / table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            # local_address rem_address st ... inode (the 10th field); 0A is LISTEN.
            if len(fields) < 10 or fields[3] != "0A" or fields[9] not in inodes:
                continue
            try:
                ports.add(int(fields[1].rsplit(":", 1)[1], 16))
            except (IndexError, ValueError):
                continue
    return frozenset(ports)


def _port(value: Any, index: int) -> int:
    if type(value) is not int or not 0 < value < 65536:
        raise AllowListInvalid("port_invalid", "a port is a whole number from 1 to 65535", index)
    return value


def _lan_host(value: Any, index: int, host_networks: Iterable[str] | None) -> str:
    if not isinstance(value, str):
        raise AllowListInvalid("address_invalid", "a local-network entry is one IPv4 address", index)
    try:
        address = ipaddress.IPv4Address(value.strip())
    except ValueError:
        raise AllowListInvalid("address_invalid", "a local-network entry is one IPv4 address (no names, "
                               "ranges or IPv6)", index) from None
    if address.is_loopback:
        raise AllowListInvalid("address_loopback", "for this computer's own services add a port entry, not "
                               "127.0.0.1", index)
    if address.is_link_local:
        raise AllowListInvalid("address_link_local", "link-local addresses (169.254.0.0/16, including cloud "
                               "metadata) can never be allowed", index)
    if address in _PASTA_SUBNET:
        raise AllowListInvalid("address_reserved", "192.0.2.0/24 is the agent network's own subnet", index)
    if address == TAILSCALE_SERVICE:
        raise AllowListInvalid("address_reserved", "100.100.100.100 is Tailscale's local service on this "
                               "computer and can never be allowed", index)
    if not any(address in network for network in _LAN_RANGES):
        raise AllowListInvalid("address_not_local", "only private (10/8, 172.16/12, 192.168/16) and CGNAT "
                               "(100.64/10) hosts can be allowed; public addresses already need no entry", index)
    if host_networks is None:
        raise AllowListInvalid(HOST_ADDRESSES_UNREADABLE, "this computer's own addresses could not be read, so "
                               "a local-network host cannot be checked; try again", index)
    if any(address in ipaddress.IPv4Network(network) for network in host_networks):
        raise AllowListInvalid("address_this_computer", "this address belongs to this computer, so it would "
                               "reach Seraph itself; add a port entry for the one service instead", index)
    return str(address)


def _host_networks() -> tuple[str, ...] | None:
    """This computer's own addresses, or None when they cannot be read (then no LAN host is trusted).

    Off Linux there is no agent network at all (the tools are blocked), so
    there is nothing to compare against.
    """
    if sys.platform != "linux":
        return ()
    try:
        return local_networks()
    except (OSError, ValueError):
        return None


def parse_entries(entries: Any, *, refused_ports: Iterable[int] | None = None,
                  host_networks: Iterable[str] | None = None) -> AgentNetworkAllowList:
    """Validate operator entries into an allow-list; ``AllowListInvalid`` names the first refusal.

    ``refused_ports`` defaults to ``seraph_ports()`` and ``host_networks`` to
    this computer's addresses, both read now.

    An entry is ``{"kind": "this_computer", "protocol": "tcp"|"udp", "port": N}``
    or ``{"kind": "local_network", "address": "192.168.1.50"}``.
    """
    if not isinstance(entries, list):
        raise AllowListInvalid("entries_invalid", "entries must be a list")
    if len(entries) > ALLOWLIST_MAX_ENTRIES:
        raise AllowListInvalid("too_many_entries", f"at most {ALLOWLIST_MAX_ENTRIES} entries")
    refused = seraph_ports() if refused_ports is None else frozenset(refused_ports)
    hosts = _host_networks() if host_networks is None else tuple(host_networks)
    tcp: list[int] = []
    udp: list[int] = []
    lan: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise AllowListInvalid("entry_invalid", "each entry is an object", index)
        kind = entry.get("kind")
        if kind == "this_computer" and set(entry) == {"kind", "protocol", "port"}:
            port = _port(entry.get("port"), index)
            if port in refused:
                raise AllowListInvalid("seraph_port", f"port {port} is Seraph's own (or its ingress's) and can "
                                       "never be allowed: it would hand agent commands operator access", index)
            protocol = entry.get("protocol")
            if protocol == "tcp":
                tcp.append(port)
            elif protocol == "udp":
                udp.append(port)
            else:
                raise AllowListInvalid("protocol_invalid", "protocol is tcp or udp", index)
        elif kind == "local_network" and set(entry) == {"kind", "address"}:
            lan.append(_lan_host(entry.get("address"), index, hosts))
        else:
            raise AllowListInvalid("entry_invalid", "an entry is a port on this computer or one local-network "
                                   "host", index)
    return AgentNetworkAllowList(tuple(tcp), tuple(udp), tuple(lan))


def entries(allowlist: AgentNetworkAllowList) -> list[dict]:
    """The allow-list as operator entries (the API and file shape)."""
    return ([{"kind": "this_computer", "protocol": "tcp", "port": port} for port in allowlist.tcp_ports]
            + [{"kind": "this_computer", "protocol": "udp", "port": port} for port in allowlist.udp_ports]
            + [{"kind": "local_network", "address": host} for host in allowlist.lan_hosts])


def _read_shape() -> tuple[list | None, str | None]:
    path = settings_path()
    try:
        if not path.exists():
            return [], None
        if path.is_symlink() or path.stat().st_size > _MAX_SETTINGS_BYTES:
            raise ValueError("agent network settings are not a small regular file")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported agent network settings schema")
        raw = payload.get("entries")
        if not isinstance(raw, list):
            raise ValueError("agent network allow-list entries are missing")
    except (OSError, ValueError, UnicodeDecodeError):
        return None, SETTINGS_UNREADABLE
    return raw, None


def read_configured() -> tuple[AgentNetworkAllowList, str | None]:
    """The saved allow-list, shape- and range-checked again; empty with an error when unreadable.

    Port refusals are left to ``effective`` (they depend on what listens
    now), so a saved entry is shown with its reason instead of vanishing.
    """
    raw, error = _read_shape()
    if raw is None:
        return EMPTY_ALLOWLIST, error
    try:
        return parse_entries(raw, refused_ports=(), host_networks=()), None
    except AllowListInvalid:
        return EMPTY_ALLOWLIST, SETTINGS_UNREADABLE


def state() -> AllowListState:
    """The saved entries and those in effect now (Seraph's ports and this computer's addresses re-read)."""
    configured, error = read_configured()
    refused = seraph_ports()
    readable = _host_networks()
    hosts = None if readable is None else [ipaddress.IPv4Network(network) for network in readable]
    inactive: list[dict] = []
    tcp, udp, lan = [], [], []
    for protocol, ports, kept in (("tcp", configured.tcp_ports, tcp), ("udp", configured.udp_ports, udp)):
        for port in ports:
            if port in refused:
                inactive.append({"entry": {"kind": "this_computer", "protocol": protocol, "port": port},
                                 "reason": "seraph_port"})
            else:
                kept.append(port)
    for host in configured.lan_hosts:
        if hosts is None:
            # Fail closed: without this computer's addresses no host can be
            # shown not to be this computer (it would reach Seraph itself).
            inactive.append({"entry": {"kind": "local_network", "address": host},
                             "reason": HOST_ADDRESSES_UNREADABLE})
        elif any(ipaddress.IPv4Address(host) in network for network in hosts):
            inactive.append({"entry": {"kind": "local_network", "address": host}, "reason": "address_this_computer"})
        else:
            lan.append(host)
    return AllowListState(configured, AgentNetworkAllowList(tuple(tcp), tuple(udp), tuple(lan)),
                          tuple(inactive), error)


def effective() -> AgentNetworkAllowList:
    """The allow-list in effect now (before the posture's internet condition)."""
    return state().effective


def write(raw_entries: Any) -> tuple[AgentNetworkAllowList, bool]:
    """Validate and save the operator's entries; (saved allow-list, whether it really changed)."""
    allowlist = parse_entries(raw_entries)
    with _lock:
        current, error = read_configured()
        if error is None and current == allowlist and settings_path().exists():
            return allowlist, False
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        data = json.dumps({"schema_version": SCHEMA_VERSION, "entries": entries(allowlist)}, indent=2,
                          sort_keys=True).encode()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
        return allowlist, error is not None or current != allowlist
