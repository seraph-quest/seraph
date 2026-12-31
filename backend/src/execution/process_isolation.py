"""OS-enforced workspace view for agent process tools (#1103).

``run_command`` and ``start_process`` (``ProcessRuntimeManager``) execute every
agent command inside a bubblewrap sandbox whose workspace is a *view*:

- the workspace root and every ancestor directory of a protected registry path
  (the "synthetic levels": ``.``, ``artifacts`` and ``artifacts/mail``) are a
  private tmpfs, remounted read-only once their children are placed, so no
  entry can be created, renamed or deleted there;
- each entry present at a synthetic level at launch is classified with the
  #1102 registry (name, NFC/casefold and inode identity) and placed as:
  READ_WRITE -> ``--bind-fd``, READ_ONLY -> ``--ro-bind-fd``, DENIED -> a
  mode-0000 placeholder (present, unopenable); absent DENIED names also get a
  placeholder;
- below a READ_WRITE child the host tree is bound unchanged; symlinks anywhere
  resolve inside the view, so a link to protected state lands on its
  placeholder.

The kernel enforces the view, so script content (``python``/``node`` file
opens, ``sed w``, ``sed -i``, shell redirection reached from a script) cannot
reach DENIED state or write READ_ONLY state.

Every launch is fail-closed. A host that cannot provide the sandbox yields
``process_isolation_unavailable:<reason>``; there is no unprotected mode.
The view is built with ``openat2(RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS)``
from one root directory fd, every child is classified by ``fstat`` identity
of the fd that is then bound (bwrap re-checks that identity after mounting and
aborts on a swap), and a per-launch guard inside the sandbox re-verifies the
view and the dropped capabilities before ``exec``.

Network (#1130, ADR-039): every launch joins an *agent network*, a user and
network namespace created by a bwrap anchor (``AgentNetwork``) and held by
Seraph through namespace fds. Inside there is only a private ``lo``, so host
loopback services (Seraph's API), host abstract Unix sockets (X11, D-Bus) and
other sessions' networks are unreachable. ``process_limit_bootstrap
--join-netns`` enters it before ``exec`` of bwrap, which then nests its own
user, pid, ipc and uts namespaces with every capability dropped.

Internet (#1130 slice 2): when ``pasta`` (package ``passt``) is usable, each
agent network gets a ``pasta`` interface attached to its anchor with fixed
flags (no port forwarding in either direction, IPv4 only, a TEST-NET-1
address) and ``prohibit`` routes for local, private, CGNAT, link-local (cloud
metadata) and multicast ranges plus this host's own addresses, set by a fixed
setup helper. DNS goes only to the host's resolver through pasta's
``--dns-forward`` address. Without pasta the network has no internet and a
typed ``agent_egress_unavailable:*`` reason; never the host network.

Allow-list (#1130 slice 3): the operator may open host loopback ports (pasta
``-T``/``-U``) and single local-network hosts (/32 routes through pasta, more
specific than the ``prohibit`` ranges) in Settings only. The entries in effect
are part of the posture digest and named in every approval; a change restarts
each live network's pasta.

Reused from #1065 (``repo_isolation``): the runtime binding helpers, the
runtime-root safety check and the host secret/forbidden path lists.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
from enum import StrEnum
import errno
import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import posixpath
import resource
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from types import MappingProxyType
import uuid
from typing import Callable, Iterable, Literal, Mapping, Sequence

from src.execution import process_seatbelt as _seatbelt
from src.execution.repo_isolation import (
    IsolationRuntime,
    _digest,
    _executable_paths,
    _file_sha256,
    _prefix_library_paths,
    _under_usr,
    host_forbidden_roots,
    host_secret_paths,
    runtime_root_problem,
)

READ_WRITE = "read_write"
READ_ONLY = "read_only"
DENIED = "denied"
_ACCESS_RANK = {READ_WRITE: 0, READ_ONLY: 1, DENIED: 2}

BLOCKED_PREFIX = "process_isolation_unavailable"
POSTURE_CHANGED = "process_isolation_posture_changed"
# Host reasons; the view adds ``workspace_view_unsafe:*`` per launch and the
# guard ``workspace_view_mismatch:*``. ``container_sandbox_denied`` is a prefix:
# a container answers ``container_sandbox_denied:<host reason>`` (#1135).
HOST_REASONS = frozenset({
    "platform_unsupported", "bwrap_missing", "bwrap_unsupported", "openat2_unavailable", "userns_denied",
    "probe_failed", "probe_mismatch", "runtime_root_unsafe", "container_apparmor_profile_missing",
    "container_sandbox_denied", "agent_network_unavailable", "namespace_limit_reached", "python_build_unsupported",
    # #1129: the macOS Seatbelt adapter (``process_seatbelt``).
    "sandbox_exec_missing", "seatbelt_api_unavailable",
})
# The backend container (#1135): its shipped Compose security options let
# bubblewrap build the same sandbox as on the host. Started any other way, or
# under an AppArmor profile that is not seraph-backend, commands are blocked.
CONTAINER_APPARMOR_REMEDY = (
    "the container runs under an AppArmor profile that forbids the sandbox's mounts; load the seraph-backend "
    "profile once on the Docker host (sudo deploy/apparmor/load.sh) and start "
    "with manage.sh, which then adds docker-compose.<env>.apparmor.yaml, or run Seraph on the host "
    "(./manage.sh -e prod host up)")
CONTAINER_DENIED_REMEDY = (
    "the container may not create the sandbox's namespaces or mounts; start the backend with the shipped "
    "docker-compose.<env>.yaml (seccomp=deploy/seccomp/seraph-backend.json, systempaths=unconfined), "
    "or run Seraph on the host (./manage.sh -e prod host up)")
_REMEDIES = {
    "platform_unsupported": ("agent command tools need the Linux bubblewrap sandbox or the macOS Seatbelt "
                             "sandbox; Windows is not supported"),
    "bwrap_missing": "install bubblewrap (apt install bubblewrap)",
    "bwrap_unsupported": "install bubblewrap 0.8 or newer (fd binds, --disable-userns, --perms)",
    "openat2_unavailable": "the kernel must provide openat2 (Linux 5.6 or newer)",
    "python_build_unsupported": ("this Python build lacks functions the command sandbox needs (some uv-managed Linux "
                                 "builds do); rebuild backend/.venv with a system or python.org Python 3.12 (the README "
                                 "quick start has the command) and restart Seraph"),
    "userns_denied": ("allow unprivileged user namespaces for bwrap: on Ubuntu install the bwrap-userns-restrict "
                      "AppArmor profile or set kernel.apparmor_restrict_unprivileged_userns=0"),
    "probe_failed": "the sandbox self-test did not complete; check that bwrap runs for this user",
    # ENOSPC from clone/unshare: the per-user namespace count (user.max_user_namespaces)
    # is used up, which is not a permission problem.
    "namespace_limit_reached": ("the limit on user namespaces for this user is used up (user.max_user_namespaces); "
                                "stop programs holding namespaces or raise the limit"),
    "probe_mismatch": "the sandbox self-test observed weaker isolation than required",
    "runtime_root_unsafe": "a command runtime lies in or contains $HOME, credentials or the workspace",
    "container_apparmor_profile_missing": CONTAINER_APPARMOR_REMEDY,
    "container_sandbox_denied": CONTAINER_DENIED_REMEDY,
    "sandbox_startup_failed": "bubblewrap exited before the command started; the host is re-probed on the next command",
    "workspace_view_mismatch": "the in-sandbox guard found the workspace view weaker than built; nothing ran",
    "workspace_view_unsafe": "the workspace cannot be represented safely in the sandbox view; fix the named entry",
    "worker_root_unsafe": ("a command's private runtime folder under the temp directory is not a directory "
                           "owned by this user (another user or a symlink got there first); remove it"),
    # #1130 (ADR-039): the agent network.
    "agent_network_unavailable": ("bubblewrap could not create a private network for agent commands; check that "
                                  "user namespaces are allowed for this user"),
    "agent_network_failed": ("bubblewrap could not create this session's private network; nothing ran, and the "
                             "host is re-probed on the next command"),
    "agent_network_lost": ("this session's private network stopped while its background processes still run; "
                           "stop this session's background processes, then run the command again"),
    "agent_network_mismatch": "the in-sandbox guard found the private network weaker than built; nothing ran",
    "agent_network_changed": ("this session's private network was built for a different internet setting and its "
                              "background processes still run; stop this session's background processes, then run "
                              "the command again"),
    # #1129: the macOS adapter's reasons.
    **_seatbelt.REMEDIES,
}
NOT_VISIBLE_NOTE = ("Outside the workspace the command sees only read-only /usr, /etc and the command "
                    "runtime, a fresh /proc and /dev, a private /tmp and its own worker folder; "
                    "your home directory and other host files are not visible.")

READ_ONLY_LEVEL_NOTE = ("New files cannot be created, renamed or deleted at the workspace top level, "
                        "artifacts/ or artifacts/mail/.")
STALE_INODE_NOTE = ("Top-level workspace files are bound by inode at launch: if Seraph replaces one by rename "
                    "while the command runs, the command keeps the old file and its writes to it are lost.")
# #1130 (ADR-039): both tools join the same private agent network, so they
# share these lines. Host loopback, host abstract Unix sockets (X11, D-Bus)
# and Seraph's API are not in that network namespace. Unix sockets at a path
# in the shared workspace are files, not network: those stay reachable across
# sessions (ADR-039 residual), so the text names network servers only.
_REACH = ("can reach each other's servers on 127.0.0.1. They cannot reach Seraph, other services on this "
          "computer, your desktop session or other sessions' network servers.")
SESSION_NETWORK_NOTE = "Network: this session's private network. Commands from this session " + _REACH
UNSCOPED_NETWORK_NOTE = ("Network: a private network shared by background tasks that have no session. "
                         "Commands on it " + _REACH)
# #1130 slice 2: internet through pasta, or off with a typed reason.
INTERNET_ON_NOTE = ("Internet: allowed. Blocked: your local network, cloud metadata addresses and this computer's "
                    "own addresses. Name lookups use this computer's DNS resolver.")
EGRESS_PREFIX = "agent_egress_unavailable"
# Why internet is off: the approval's reason sentence and the status remedy.
EGRESS_REASONS: Mapping[str, tuple[str, str]] = MappingProxyType({
    "pasta_missing": ("pasta is not installed (install the passt package to allow it).",
                      "install the passt package (apt install passt) to give agent commands internet access."),
    "pasta_unsupported": ("the installed pasta lacks a required option (install a newer passt to allow it).",
                          "install a newer passt; this one lacks a required option."),
    "tun_unavailable": ("pasta needs /dev/net/tun, which is missing or not usable by this user.",
                        "pasta needs /dev/net/tun; it is missing or not usable by this user."),
    "pasta_denied": ("pasta was refused by the host, for example by an AppArmor profile (check its system log).",
                     "pasta was refused by the host (for example an AppArmor profile); check its system log."),
    "iproute_missing": ("the ip command is missing (install iproute2 so Seraph can block local addresses).",
                        "install iproute2; Seraph needs `ip` to block local addresses."),
    # Not in the design's table: pasta started but the internet self-test
    # (interface, blocked routes) did not hold, so internet stays off.
    "probe_failed": ("the internet self-test for agent commands did not pass.",
                     "pasta started but the internet self-test failed; agent commands run without internet until "
                     "the sandbox is probed again (after a sandbox failure) or the backend restarts."),
    "not_probed": ("this host's internet support for agent commands was not checked.",
                   "the sandbox probe did not check internet support."),
})


def internet_off_note(reason: str | None) -> str:
    sentence = EGRESS_REASONS.get(reason or "not_probed", EGRESS_REASONS["not_probed"])[0]
    return f"Internet: off. Reason: {sentence}"


BROWSER_NOTE = "Servers it starts cannot be opened from your browser."

# #1129: the macOS Seatbelt adapter's wording. Seatbelt cannot keep a
# listener on loopback only, so macOS commands get no IP network at all.
SEATBELT_INTERNET_NOTE = "Internet: off. Reason: on macOS, agent commands have no network."
SEATBELT_NOT_VISIBLE_NOTE = ("Outside the workspace the command sees only read-only system folders (/usr "
                             "except /usr/local, /System, /bin, /etc), the command runtime and its own worker "
                             "folder; other host files cannot be read or listed. It can still test whether a path "
                             "it guesses exists (for example ~/.ssh/config), but not read it. /tmp is not "
                             "available: use $TMPDIR.")
SEATBELT_NETWORK_NOTE = ("Network: none. The command cannot reach Seraph, other services on this computer or the "
                         "internet, and cannot run a server; only Unix sockets inside the workspace or its worker "
                         "folder work.")
SEATBELT_MEMORY_NOTE = ("Memory is not capped: macOS refuses address-space limits. The CPU time and file size "
                        "limits still apply.")
SEATBELT_FORWARDED_LISTENER_NOTE = (
    "Forwarded loopback listener: host-side 127.0.0.1 forwarder bridged to a single private Unix socket "
    "(no IP bind or listen inside Seatbelt)."
)


def macos_listener_dispatch(posture: "ProcessIsolationPosture", *, forward_loopback: bool = False) -> str | None:
    """macOS listener dispatch hook (#1129, #1684): permit start_process only via governed loopback forwarder."""
    if not getattr(posture, "seatbelt", False):
        return None
    if forward_loopback:
        return None
    return "macos_listeners_not_supported"


# No wall-clock bound decides a launch or the probe (the operator rejects
# time-based gates): a launch ends on the guard's report or on EOF of the
# status pipe, which arrives exactly when bwrap and the guard are gone.
MAX_LEVEL_CHILDREN = 512
MAX_DENIED_WALK_ENTRIES = 50_000
VIEW_TMPFS_BYTES = 1024 * 1024
SANDBOX_TMP_BYTES = 256 * 1024 * 1024
_FD_HEADROOM = 64
_FORBIDDEN_VIEW_ROOTS = ("/usr", "/etc", "/proc", "/dev", "/sys", "/run")
# Every flag the sandbox uses; the probe requires each one in ``bwrap --help``.
REQUIRED_BWRAP_FLAGS = (
    "--args", "--bind-fd", "--ro-bind-fd", "--remount-ro", "--cap-drop", "--disable-userns",
    "--assert-userns-disabled", "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
    "--unshare-net", "--die-with-parent", "--perms", "--size", "--tmpfs", "--file", "--dir", "--symlink",
    "--proc", "--dev", "--chdir", "--ro-bind", "--bind", "--info-fd", "--ro-bind-data",
)
# Interfaces that may be up inside the agent network: ``lo``, plus pasta's in internet mode.
AGENT_NETWORK_INTERFACES_UP = ("lo",)
PASTA_INTERFACE = "seraph0"
# pasta's fixed side of the agent network (TEST-NET-1, never a host address,
# so no host-LAN connected route can shadow the blocked ranges).
PASTA_ADDRESS, PASTA_PREFIX, PASTA_GATEWAY, PASTA_DNS = "192.0.2.2", "24", "192.0.2.1", "192.0.2.53"
# Every pasta flag Seraph passes; the probe requires each one in ``pasta --help``.
REQUIRED_PASTA_FLAGS = (
    "--foreground", "--quiet", "--ipv4-only", "--config-net", "--no-dhcp", "--no-map-gw", "--tcp-ports",
    "--udp-ports", "--tcp-ns", "--udp-ns", "--ns-ifname", "--address", "--netmask", "--gateway",
    "--dns-forward", "--userns", "--netns",
)
# Unreachable from the agent network even with internet (``prohibit`` routes:
# a connect fails at once with EACCES, and no packet leaves). 127.0.0.0/8
# needs none: inside the namespace it is the agent's own ``lo``.
BLOCKED_RANGES = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
    "192.0.0.0/24", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
)
BLOCKED_RANGES_SHA256 = hashlib.sha256("\n".join(BLOCKED_RANGES).encode()).hexdigest()
# Where pasta and ip are looked up: system directories only, never the agent's PATH.
EGRESS_TOOL_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
TUN_DEVICE = "/dev/net/tun"


# #1130 slice 3 (ADR-039): the operator allow-list. Host loopback entries are
# pasta's own ``-T``/``-U`` forwards (the agent network's 127.0.0.1:<port>
# reaches the host's 127.0.0.1:<port>); local-network entries are single
# hosts, routed through pasta by a /32 route more specific than the
# ``prohibit`` range. Only these ranges may hold a local-network entry:
# link-local (cloud metadata), loopback and every other blocked range never.
ALLOWLIST_MAX_ENTRIES = 32
ALLOWLIST_LAN_RANGES = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")


@dataclass(frozen=True)
class AgentNetworkAllowList:
    """Validated allow-list entries: host loopback ports (TCP, UDP) and local-network hosts.

    Built only from the operator's Settings (``agent_network_allowlist``);
    nothing an agent sends reaches it. Kept sorted and unique, so equal lists
    compare (and digest) equal.
    """

    tcp_ports: tuple[int, ...] = ()
    udp_ports: tuple[int, ...] = ()
    lan_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "tcp_ports", tuple(sorted(set(self.tcp_ports))))
        object.__setattr__(self, "udp_ports", tuple(sorted(set(self.udp_ports))))
        object.__setattr__(self, "lan_hosts", tuple(sorted(set(self.lan_hosts), key=ipaddress.IPv4Address)))

    @property
    def empty(self) -> bool:
        return not (self.tcp_ports or self.udp_ports or self.lan_hosts)

    def canonical(self) -> dict:
        return {"tcp": list(self.tcp_ports), "udp": list(self.udp_ports), "lan": list(self.lan_hosts)}

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.canonical(), sort_keys=True).encode()).hexdigest()

    def note(self) -> str | None:
        """The approval's consent line naming every active entry, or None when there is none."""
        if self.empty:
            return None
        parts = []
        loopback = [f"127.0.0.1:{port} (TCP)" for port in self.tcp_ports]
        loopback += [f"127.0.0.1:{port} (UDP)" for port in self.udp_ports]
        if loopback:
            parts.append(", ".join(loopback) + " on this computer")
        if self.lan_hosts:
            parts.append(", ".join(self.lan_hosts) + " on your local network (all ports)")
        return "You also allowed: " + "; ".join(parts) + "."

    def lan_routes_batch(self) -> str:
        """The setup helper's routes for local-network entries: each /32 through pasta's gateway,
        more specific than the ``prohibit`` range that covers it."""
        return "".join(f"route replace {host}/32 via {PASTA_GATEWAY} dev {PASTA_INTERFACE}\n"
                       for host in self.lan_hosts)


EMPTY_ALLOWLIST = AgentNetworkAllowList()


def _port_spec(ports: Sequence[int]) -> str:
    return ",".join(str(port) for port in ports) if ports else "none"


def interfaces_up(egress: str) -> list[str]:
    """The exact interfaces that must be up in an agent network of this egress mode."""
    return sorted([*AGENT_NETWORK_INTERFACES_UP, *([PASTA_INTERFACE] if egress == "pasta" else [])])


class ProcessIsolationBlocked(ValueError):
    """A launch refused because the OS sandbox or view cannot be provided."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        message = code if not detail else f"{code} ({detail})"
        super().__init__(message)


def blocked(reason: str, diagnostic: str = "") -> ProcessIsolationBlocked:
    base = reason.split(":", 1)[0]
    detail = "; ".join(part for part in (_REMEDIES.get(base, ""), diagnostic) if part)
    return ProcessIsolationBlocked(f"{BLOCKED_PREFIX}:{reason}", detail)


# ------------------------------------------------------------------ openat2

RESOLVE_NO_MAGICLINKS = 0x02
RESOLVE_NO_SYMLINKS = 0x04
RESOLVE_BENEATH = 0x08
_SYS_OPENAT2 = 437  # same number on every Linux architecture (unified table)


class _OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]


_libc = None


def _syscall():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.syscall.restype = ctypes.c_long
    return _libc.syscall


def openat2(dirfd: int, path: str, flags: int, resolve: int) -> int:
    """``openat2(2)`` (Python has no wrapper). Always ``O_CLOEXEC``."""
    if sys.platform != "linux":
        raise OSError(errno.ENOSYS, "openat2 is Linux-only")
    how = _OpenHow(flags | os.O_CLOEXEC, 0, resolve)
    encoded = os.fsencode(path)
    fd = _syscall()(ctypes.c_long(_SYS_OPENAT2), ctypes.c_int(dirfd), ctypes.c_char_p(encoded),
                    ctypes.byref(how), ctypes.c_size_t(ctypes.sizeof(how)))
    if fd < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), path)
    return int(fd)


def _beneath(dirfd: int, path: str, flags: int, *, symlinks: bool = False) -> int:
    resolve = RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS | (0 if symlinks else RESOLVE_NO_SYMLINKS)
    return openat2(dirfd, path, flags, resolve)


def openat2_available() -> bool:
    try:
        fd = openat2(-100, "/", os.O_PATH | os.O_DIRECTORY, 0)  # AT_FDCWD
    except OSError:
        return False
    os.close(fd)
    return True


# --------------------------------------------------------------- the view

def synthetic_levels(protected: Iterable[str]) -> frozenset[str]:
    """The workspace root plus every ancestor directory of a protected path."""
    levels = {"."}
    for logical in protected:
        parts = logical.split("/")
        for depth in range(1, len(parts)):
            levels.add("/".join(parts[:depth]))
    return frozenset(levels)


def _strictest(*accesses: str) -> str:
    return max(accesses, key=_ACCESS_RANK.__getitem__)


def missing_python_functions() -> tuple[str, ...]:
    """The Linux functions the sandbox calls that this interpreter was built without.

    CPython leaves them out when the build machine's libc or kernel headers
    were too old; the running kernel does not matter. ``os.memfd_create`` is
    not listed: ``_anonymous_file`` works without it.
    """
    needed = ((os, "pidfd_open"), (signal, "pidfd_send_signal"), (os, "setns"))
    return tuple(f"{module.__name__}.{name}" for module, name in needed if not hasattr(module, name))


def _anonymous_file() -> int:
    """An unlinked private file (memfd where the interpreter exposes it)."""
    if hasattr(os, "memfd_create"):
        return os.memfd_create("seraph-process-sandbox", os.MFD_CLOEXEC)
    return os.open(tempfile.gettempdir(), os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)


def _logical(level: str, name: str) -> str:
    return name if level == "." else f"{level}/{name}"


@dataclass
class WorkspaceView:
    """bwrap arguments and bound fds for one launch; ``close`` releases the fds."""
    root: Path
    args: list[str]
    fds: list[int]
    denied: tuple[str, ...]
    read_only: tuple[tuple[str, bool], ...]
    absent: tuple[str, ...]
    levels: tuple[str, ...]
    digest: str
    entries: int

    def close(self) -> None:
        while self.fds:
            try:
                os.close(self.fds.pop())
            except OSError:
                pass

    def summary(self) -> dict:
        return {"workspace_view": "os_enforced", "workspace_view_sha256": self.digest,
                "workspace_view_denied_paths": len(self.denied),
                "workspace_view_read_only_paths": len(self.read_only),
                "workspace_view_read_only_levels": list(self.levels)}


class _ViewBuilder:
    def __init__(self, root: Path, protected: Sequence[tuple[str, str]], access_for: Callable[[str], str],
                 *, max_children: int):
        self.root = root
        self.protected = {logical: access for logical, access in protected}
        self.access_for = access_for
        self.max_children = max_children
        self.levels = synthetic_levels(self.protected)
        self.args: list[str] = []
        self.fds: list[int] = []
        self.denied: list[str] = []
        self.read_only: list[tuple[str, bool]] = []
        self.absent: list[str] = []
        self.record: list[list] = []
        self.walked = 0
        self._placeholder_fd: int | None = None

    def fail(self, reason: str):
        self.close()
        raise blocked(f"workspace_view_unsafe:{reason}")

    def close(self) -> None:
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds.clear()

    def dest(self, logical: str) -> str:
        return str(self.root) if logical == "." else str(self.root / logical)

    def placeholder(self, logical: str, *, directory: bool) -> None:
        if directory:
            self.args += ["--perms", "0000", "--dir", self.dest(logical)]
        else:
            # Each --file consumes its fd, so every placeholder gets its own.
            fd = _anonymous_file()
            self.fds.append(fd)
            self.args += ["--perms", "0000", "--file", str(fd), self.dest(logical)]
        self.denied.append(self.dest(logical))

    def build(self) -> WorkspaceView:
        root = self.root
        if (str(root) == "/" or any(str(root) == item or str(root).startswith(item + "/")
                                    for item in _FORBIDDEN_VIEW_ROOTS)):
            self.fail("root_unbindable")
        try:
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            self.fail("root_unbindable")
        self.root_fd = root_fd
        try:
            if (os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino) != (os.stat(root).st_dev, os.stat(root).st_ino):
                self.fail("root_unbindable")
            identities = self._identity_map(root_fd)
            self.args += ["--perms", "0755", "--size", str(VIEW_TMPFS_BYTES), "--tmpfs", str(root)]
            ordered = sorted(self.levels - {"."}, key=lambda item: (item.count("/"), item))
            for level in ordered:
                self.args += ["--dir", self.dest(level)]
            for level in [".", *ordered]:
                self._level(root_fd, level, identities)
            self.args += ["--remount-ro", str(root)]
        finally:
            os.close(root_fd)
        digest = _digest({"root": str(root), "entries": self.record, "levels": sorted(self.levels)})
        return WorkspaceView(root, self.args, self.fds, tuple(self.denied), tuple(self.read_only),
                             tuple(self.absent), tuple(sorted(self.levels, key=lambda item: (item.count("/"), item))),
                             digest, len(self.record))

    def _identity_map(self, root_fd: int) -> dict[tuple[int, int], str]:
        identities: dict[tuple[int, int], str] = {}
        for logical, access in self.protected.items():
            try:
                fd = _beneath(root_fd, logical, os.O_PATH | os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                metadata = os.fstat(fd)
            finally:
                os.close(fd)
            key = (metadata.st_dev, metadata.st_ino)
            identities[key] = _strictest(identities.get(key, READ_WRITE), access)
        return identities

    def _level(self, root_fd: int, level: str, identities) -> None:
        try:
            level_fd = root_fd if level == "." else _beneath(root_fd, level, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            level_fd = None
        except OSError:
            self.fail(f"synthetic_level_not_directory:{level}")
        present: set[str] = set()
        try:
            if level_fd is not None:
                names = sorted(os.listdir(level_fd))
                if len(names) > self.max_children:
                    self.fail("too_many_entries")
                self._require_fd_headroom(len(names))
                for name in names:
                    logical = _logical(level, name)
                    present.add(logical)
                    if logical in self.levels:
                        continue
                    self._child(level_fd, level, name, logical, identities)
        finally:
            if level_fd is not None and level_fd != root_fd:
                os.close(level_fd)
        for logical, access in sorted(self.protected.items()):
            if (posixpath.dirname(logical) or ".") != level or logical in present or logical in self.levels:
                continue
            self.absent.append(self.dest(logical))
            if access == DENIED:
                self.placeholder(logical, directory=False)
            self.record.append([logical, "absent", access])

    def _require_fd_headroom(self, wanted: int) -> None:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft == resource.RLIM_INFINITY:
            return
        try:
            open_now = len(os.listdir("/proc/self/fd"))
        except OSError:
            open_now = 0
        if open_now + len(self.fds) + wanted + _FD_HEADROOM > soft:
            self.fail("too_many_entries")

    def _child(self, level_fd: int, level: str, name: str, logical: str, identities) -> None:
        try:
            fd = _beneath(level_fd, name, os.O_PATH | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno == errno.EMFILE:
                self.fail("too_many_entries")
            self.fail(f"entry_unreadable:{logical}")
        metadata = os.fstat(fd)
        access = _strictest(self.access_for(logical), identities.get((metadata.st_dev, metadata.st_ino), READ_WRITE))
        kind = ("symlink" if stat.S_ISLNK(metadata.st_mode) else "dir" if stat.S_ISDIR(metadata.st_mode)
                else "file")
        self.record.append([logical, kind, access, metadata.st_dev, metadata.st_ino])
        if kind == "symlink":
            os.close(fd)
            if access != READ_WRITE:
                # A protected name never becomes a link into writable content.
                self.placeholder(logical, directory=False)
                return
            target = os.readlink(name, dir_fd=level_fd)
            if not self._symlink_within_view(level, logical, target):
                self.fail(f"symlink_escapes_view:{logical}")
            self.args += ["--symlink", target, self.dest(logical)]
            return
        if access == DENIED:
            os.close(fd)
            if kind == "file" and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
                self.fail(f"hard_link_alias:{logical}")
            if kind == "dir":
                self._walk_denied(level_fd, name, logical)
            self.placeholder(logical, directory=kind == "dir")
            return
        self.fds.append(fd)
        if access == READ_ONLY:
            # READ_ONLY files may have extra hard links (uv/npm install from a
            # cache outside the workspace); link(2) across the read-only bind
            # fails with EXDEV, so no new alias can be made from inside.
            self.args += ["--ro-bind-fd", str(fd), self.dest(logical)]
            self.read_only.append((self.dest(logical), kind == "dir"))
        else:
            self.args += ["--bind-fd", str(fd), self.dest(logical)]

    def _walk_denied(self, parent_fd: int, name: str, logical: str) -> None:
        """Refuse a DENIED tree holding a regular file reachable by another name."""
        try:
            top = _beneath(parent_fd, name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return  # unreadable even to Seraph: nothing an alias could expose
        pending = [(top, logical)]
        try:
            while pending:
                directory_fd, directory = pending.pop()
                try:
                    for entry in sorted(os.listdir(directory_fd)):
                        self.walked += 1
                        if self.walked > MAX_DENIED_WALK_ENTRIES:
                            # The hard-link proof needs every DENIED entry;
                            # past the bound the launch is refused, never
                            # assumed safe.
                            self.fail(f"denied_tree_too_large:{logical}")
                        child = f"{directory}/{entry}"
                        try:
                            entry_fd = _beneath(directory_fd, entry, os.O_PATH | os.O_NOFOLLOW)
                        except OSError:
                            continue
                        try:
                            metadata = os.fstat(entry_fd)
                        finally:
                            os.close(entry_fd)
                        if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
                            self.fail(f"hard_link_alias:{child}")
                        if stat.S_ISDIR(metadata.st_mode):
                            try:
                                pending.append((_beneath(directory_fd, entry,
                                                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW), child))
                            except OSError:
                                continue
                finally:
                    os.close(directory_fd)
        finally:
            for directory_fd, _ in pending:
                os.close(directory_fd)

    def _symlink_within_view(self, level: str, logical: str, target: str) -> bool:
        """A level symlink is recreated only when its target stays beneath the view."""
        if not target:
            return False
        if target.startswith("/"):
            relative = os.path.relpath(posixpath.normpath(target), str(self.root))
        else:
            relative = posixpath.normpath(posixpath.join("" if level == "." else level, target))
        if relative == ".." or relative.startswith("../") or relative.startswith("/"):
            return False
        if relative == ".":
            return True
        try:
            fd = _beneath(self.root_fd, relative, os.O_PATH, symlinks=True)
        except FileNotFoundError:
            return True  # dangling, lexically inside: resolves within the view
        except OSError:
            return False  # EXDEV (escapes), ELOOP, ...
        os.close(fd)
        return True


def build_workspace_view(root: str | os.PathLike, protected: Sequence[tuple[str, str]],
                         access_for: Callable[[str], str], *,
                         max_children: int = MAX_LEVEL_CHILDREN) -> WorkspaceView:
    """Classify the synthetic levels of ``root`` into bwrap view arguments.

    ``protected`` lists every (logical path, access) the registry protects;
    ``access_for`` classifies one logical path. Raises ``ProcessIsolationBlocked``
    (``workspace_view_unsafe:*``) for anything the view cannot represent safely.
    """
    builder = _ViewBuilder(Path(os.path.normpath(Path(root).absolute())), protected, access_for,
                           max_children=max_children)
    try:
        return builder.build()
    except BaseException:
        builder.close()
        raise


# ------------------------------------------------------------------- guard

GUARD_SOURCE = r"""
import json, os, signal, sys
spec = json.loads(sys.argv[1])
status = spec["status_fd"]
def fail(reason):
    try:
        os.write(status, ("mismatch:" + reason + "\n").encode())
    finally:
        os._exit(125)
fields = {}
with open("/proc/self/status") as handle:
    for line in handle:
        key, _, value = line.partition(":")
        fields[key] = value.strip()
if int(fields.get("CapEff", "1"), 16) or int(fields.get("CapBnd", "1"), 16):
    fail("capabilities_present")
import fcntl, socket, struct
def interface_up(name):
    probe_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        request = struct.pack("16sH", name.encode()[:15], 0)
        return bool(struct.unpack("16sH", fcntl.ioctl(probe_socket, 0x8913, request))[1] & 1)  # SIOCGIFFLAGS, IFF_UP
    finally:
        probe_socket.close()
# The namespace itself (#1130 review S3): a joined launch must be in exactly
# the agent network its spec was bound to at fork, never the host's or
# another session's. "unbound" (never bound at fork) fails too.
expected_netns = spec["netns_inode"]
if expected_netns is not None:
    try:
        actual_netns = os.stat("/proc/self/ns/net").st_ino
    except OSError:
        fail("network:netns_unreadable")
    if type(expected_netns) is not int or actual_netns != expected_netns:
        fail("network:netns")
up = sorted(name for _, name in socket.if_nameindex() if interface_up(name))
if up != spec["interfaces_up"]:
    fail("network:interfaces_up:" + ",".join(up))
def refused(path, flags):
    try:
        fd = os.open(path, flags | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    except OSError:
        return True
    os.close(fd)
    if flags & os.O_CREAT:
        try:
            os.unlink(path)
        except OSError:
            pass
    return False
probe = ".seraph-view-probe-%d" % os.getpid()
for path in spec["denied"]:
    if not refused(path, os.O_RDONLY):
        fail("denied_readable:" + path)
for path, directory in spec["read_only"]:
    target, flags = (os.path.join(path, probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL) if directory else (path, os.O_WRONLY)
    if not refused(target, flags):
        fail("read_only_writable:" + path)
for path in spec["levels"]:
    if not refused(os.path.join(path, probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL):
        fail("level_writable:" + path)
for path in spec["absent"]:
    if not refused(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL):
        fail("absent_creatable:" + path)
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ", "SIGTERM"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
os.write(status, b"ok\n")
# Close every inherited fd above stderr, however high (the listing fd is
# closed when listdir returns, so it is never in the list).
for fd in sorted(int(name) for name in os.listdir("/proc/self/fd")):
    if fd > 2:
        try:
            os.close(fd)
        except OSError:
            pass
argv = sys.argv[2:]
try:
    os.execvpe(argv[0], argv, os.environ)
except OSError:
    print("process_target_exec_unavailable", file=sys.stderr)
    os._exit(127)
"""

# The kernel's own answer on one interface's IPv6 (#1418). A refused connect
# cannot prove it: with IPv6 on, a link-local connect also fails while the
# address is still in duplicate-address detection. "off" also covers a kernel
# without IPv6, which has no IPv6 sysctls at all.
IPV6_STATE_SOURCE = r"""
import os
def ipv6_state(interface):
    if not os.path.exists("/proc/sys/net/ipv6"):
        return "off"
    try:
        with open("/proc/sys/net/ipv6/conf/%s/disable_ipv6" % interface) as handle:
            return "off" if handle.read().strip() == "1" else "on"
    except OSError:
        return "unknown"
"""

PROBE_SOURCE = IPV6_STATE_SOURCE + r"""
import errno, fcntl, json, os, socket, struct, sys
checks = json.loads(sys.argv[1])
def interface_up(name):
    probe_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        request = struct.pack("16sH", name.encode()[:15], 0)
        return bool(struct.unpack("16sH", fcntl.ioctl(probe_socket, 0x8913, request))[1] & 1)
    finally:
        probe_socket.close()
def abstract_connect(name):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(name)
        return "connected"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        client.close()
def attempt(path, flags):
    try:
        os.close(os.open(path, flags, 0o600))
        return "ok"
    except OSError as exc:
        return exc.errno
def ipv6_connect(interface):
    # No IPv6 on pasta's interface: a link-local connect fails at once.
    try:
        index = socket.if_nametoindex(interface)
    except OSError:
        return "no_interface"
    client = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        client.connect(("fe80::1", 80, 0, index))
        return "connected"
    except OSError as exc:
        return "refused"
    finally:
        client.close()
def blocked_connect(address):
    # A prohibit route refuses at once (EACCES); nothing is sent.
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect((address, 80))
        return "connected"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        client.close()
try:
    os.unshare(os.CLONE_NEWUSER)
    nested = "allowed"
except (OSError, AttributeError):
    nested = "denied"
try:
    init = open("/proc/1/cmdline", "rb").read().split(b"\0")[0].decode(errors="replace")
except OSError:
    init = ""
print(json.dumps({
    "interfaces_up": sorted(name for _, name in socket.if_nameindex() if interface_up(name)),
    "host_abstract_socket": abstract_connect(checks["abstract"]),
    "blocked": sorted(set(blocked_connect(address) for address in checks["blocked"])),
    "ipv6": ipv6_connect(checks["ipv6_interface"]) if checks["ipv6_interface"] else "skipped",
    "ipv6_state": ipv6_state(checks["ipv6_interface"]) if checks["ipv6_interface"] else "skipped",
    "visible": [path for path in checks["hidden"] if os.path.lexists(path)],
    "nested_userns": nested,
    "pid1": os.path.basename(init),
    "rw": attempt(checks["rw"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC),
    "ro": attempt(checks["ro"], os.O_WRONLY),
    "denied": attempt(checks["denied"], os.O_RDONLY),
    "level": attempt(checks["level"], os.O_WRONLY | os.O_CREAT | os.O_EXCL),
}))
"""


# --------------------------------------------------------------- posture

@dataclass(frozen=True)
class ProcessIsolationPosture:
    variant: Literal["isolated", "unavailable"]
    reason: str | None = None
    bwrap_path: str | None = None
    bwrap_sha256: str | None = None
    probe_sha256: str | None = None
    runtime_roots: str = ""
    in_container: bool = False
    # #1130 slice 2: "pasta" (internet through pasta) or "none" with a typed reason.
    egress: Literal["pasta", "none"] = "none"
    egress_reason: str | None = None
    pasta_path: str | None = None
    pasta_sha256: str | None = None
    ip_path: str | None = None
    ip_sha256: str | None = None
    # #1130 slice 3: the operator allow-list in effect (only with internet
    # through pasta; empty otherwise). Not probed: ``_sandbox_posture`` sets
    # it from Settings at each read, so a change re-keys the digest at once.
    allowlist: AgentNetworkAllowList = EMPTY_ALLOWLIST
    # #1129: "bwrap" (Linux) or "seatbelt" (macOS, ``process_seatbelt``).
    # A Seatbelt posture names sandbox-exec instead of bwrap, and the session's
    # loopback port block (set per session by the manager, never probed).
    mechanism: Literal["bwrap", "seatbelt"] = "bwrap"
    sandbox_exec_path: str | None = None
    sandbox_exec_sha256: str | None = None

    @property
    def seatbelt(self) -> bool:
        return self.mechanism == "seatbelt"

    @property
    def isolated(self) -> bool:
        return self.variant == "isolated"

    @property
    def code(self) -> str:
        return f"{BLOCKED_PREFIX}:{self.reason}"

    def approval_fields(self) -> dict:
        """Fields bound into the approval fingerprint (paths stay server-side)."""
        if self.seatbelt:
            fields = {"process_isolation_variant": self.variant,
                      "process_isolation_claim": _seatbelt.CLAIM,
                      "process_isolation_sandbox_exec_sha256": self.sandbox_exec_sha256,
                      "process_isolation_probe_sha256": self.probe_sha256,
                      "process_isolation_runtime_roots_sha256": hashlib.sha256(self.runtime_roots.encode()).hexdigest(),
                      **self.network_fields()}
            fields["process_isolation_posture_sha256"] = _digest(fields)
            return fields
        fields = {"process_isolation_variant": self.variant,
                  "process_isolation_claim": "bwrap_userns_workspace_view",
                  "process_isolation_bwrap_sha256": self.bwrap_sha256,
                  "process_isolation_probe_sha256": self.probe_sha256,
                  "process_isolation_runtime_roots_sha256": hashlib.sha256(self.runtime_roots.encode()).hexdigest(),
                  **self.network_fields()}
        fields["process_isolation_posture_sha256"] = _digest(fields)
        return fields

    def network_fields(self) -> dict:
        """The agent network's posture (#1130, ADR-039), bound into the posture digest.

        A change of egress, its reason, the pasta binary, the blocked ranges
        or the operator allow-list invalidates earlier approvals. On macOS
        (#1129) there is no IP network at all.
        """
        if self.seatbelt:
            return {"network_namespace": "none", "network_egress": "none",
                    "network_egress_reason": "seatbelt_no_ip_network", "network_listeners": "none",
                    "host_loopback_reachable": False, "local_network_reachable": False,
                    "host_abstract_unix_sockets_reachable": False}
        fields: dict = {"network_namespace": "session_agent_network", "network_egress": self.egress}
        if self.egress == "pasta":
            fields["network_pasta_sha256"] = self.pasta_sha256
            fields["network_ip_sha256"] = self.ip_sha256
        else:
            fields["network_egress_reason"] = self.egress_reason or "not_probed"
        allowlist = self.allowlist
        fields.update({"network_blocked_ranges_sha256": BLOCKED_RANGES_SHA256,
                       "network_allowlist_sha256": allowlist.digest,
                       "host_loopback_reachable": ("allow_listed_ports_only" if allowlist.tcp_ports
                                                   or allowlist.udp_ports else False),
                       "local_network_reachable": "allow_listed_hosts_only" if allowlist.lan_hosts else False,
                       "host_abstract_unix_sockets_reachable": False})
        return fields

    @property
    def internet_note(self) -> str:
        if self.seatbelt:
            return SEATBELT_INTERNET_NOTE
        return INTERNET_ON_NOTE if self.egress == "pasta" else internet_off_note(self.egress_reason)

    @property
    def allowlist_note(self) -> str | None:
        return self.allowlist.note()

    @property
    def digest(self) -> str:
        return self.approval_fields()["process_isolation_posture_sha256"]


def with_allowlist(posture: ProcessIsolationPosture, allowlist: AgentNetworkAllowList) -> ProcessIsolationPosture:
    """``posture`` with the operator allow-list in effect: only with internet through pasta.

    Without pasta there is no path to host loopback or the local network at
    all, so the allow-list is inactive and the posture carries none.
    """
    effective = allowlist if posture.isolated and posture.egress == "pasta" else EMPTY_ALLOWLIST
    if effective == posture.allowlist:
        return posture
    return ProcessIsolationPosture(**{**posture.__dict__, "allowlist": effective})


def _unavailable(reason: str, *, in_container: bool = False) -> ProcessIsolationPosture:
    return ProcessIsolationPosture("unavailable", reason=reason, in_container=in_container)


_CONTAINER_MARKERS = ("docker", "containerd", "kubepods", "libpod", "containers/storage", "/kubelet/")


def apparmor_label(*, root: Path = Path("/")) -> str | None:
    """This process's AppArmor profile name, or None without AppArmor (no mode suffix).

    ``attr/apparmor/current`` is readable only where AppArmor is active
    (kernels since 5.1). The generic ``attr/current`` is read only when AppArmor is the
    enabled LSM: on an SELinux host it holds an SELinux context, which is no
    AppArmor confinement.
    """
    paths = [root / "proc" / "self" / "attr" / "apparmor" / "current"]
    try:
        if (root / "sys" / "module" / "apparmor" / "parameters" / "enabled").read_text().strip() == "Y":
            paths.append(root / "proc" / "self" / "attr" / "current")
    except OSError:
        pass
    for name in paths:
        try:
            text = name.read_text(errors="replace").strip("\0\n ")
        except OSError:
            continue
        label = text.split(" (", 1)[0].strip()
        return label or None
    return None


def container_apparmor_blocks(label: str | None) -> bool:
    """True when a container's AppArmor profile is known to forbid bubblewrap's mounts.

    Only ``seraph-backend`` (deploy/apparmor) allows them; ``unconfined`` and
    hosts without AppArmor leave the decision to the probe.
    """
    return label is not None and label not in {"unconfined", "seraph-backend"}


def _container_reason(reason: str, container: bool) -> str:
    """A container's denied namespace or mount is most likely its security options (the host's typed reason kept)."""
    if container and reason in {"userns_denied", "probe_failed"}:
        return f"container_sandbox_denied:{reason}"
    return reason


def in_container(*, root: Path = Path("/"), environ: Mapping[str, str] | None = None) -> bool:
    """True inside Docker, Podman, Kubernetes or another OCI container runtime.

    Several independent signals, because cgroup v2 with a private cgroup
    namespace (Docker's default) shows only ``0::/`` in ``/proc/1/cgroup``:
    the runtime marker files, the ``container``/Kubernetes environment, cgroup
    v1 paths, and a root filesystem mounted from a container runtime's
    storage (``/proc/self/mountinfo``).
    """
    environ = os.environ if environ is None else environ
    if (root / ".dockerenv").exists() or (root / "run" / ".containerenv").exists():
        return True
    if environ.get("container") or environ.get("KUBERNETES_SERVICE_HOST"):
        return True
    try:
        if any(marker in (root / "proc" / "1" / "cgroup").read_text(errors="replace") for marker in _CONTAINER_MARKERS):
            return True
    except OSError:
        pass
    try:
        mountinfo = (root / "proc" / "self" / "mountinfo").read_text(errors="replace").splitlines()
    except OSError:
        return False
    for line in mountinfo:
        fields = line.split()
        if len(fields) > 4 and fields[4] == "/" and any(marker in line for marker in _CONTAINER_MARKERS):
            return True
    return False


_help_cache: dict[str, frozenset[str]] = {}


def bwrap_flags(bwrap_path: str) -> frozenset[str]:
    if bwrap_path not in _help_cache:
        try:
            completed = subprocess.run([bwrap_path, "--help"], capture_output=True,
                                       env={"PATH": "/usr/bin:/bin"})
            text = (completed.stdout + completed.stderr).decode(errors="replace")
        except (OSError, subprocess.SubprocessError):
            text = ""
        _help_cache[bwrap_path] = frozenset(token for token in text.split() if token.startswith("--"))
    return _help_cache[bwrap_path]


def pasta_flags(pasta_path: str) -> frozenset[str]:
    """The long options ``pasta --help`` lists (cached per path, like bwrap's)."""
    return bwrap_flags(pasta_path)


def classify_startup_failure(stderr: str) -> str:
    """Map a bwrap startup diagnostic to a typed host reason."""
    text = stderr or ""
    # ENOSPC is checked first: bwrap prints it as "Creating new namespace
    # failed: No space left on device", which must not read as a denial.
    if "No space left on device" in text:
        return "namespace_limit_reached"
    userns = ("No permissions to create new namespace" in text or "setting up uid map" in text
              or "Creating new namespace failed" in text or "unshare" in text.lower() and "permitted" in text)
    if userns or "Operation not permitted" in text or "Permission denied" in text:
        return "userns_denied"
    return "probe_failed"


def sandbox_path(executables: Mapping[str, Path]) -> str:
    """PATH inside the sandbox: the bound executable directories, then /usr."""
    entries: list[str] = []
    for path in executables.values():
        directory = str(Path(path).parent)
        if directory not in entries and not _under_usr(Path(directory)):
            entries.append(directory)
    return ":".join([*entries, "/usr/local/bin", "/usr/bin", "/bin"])


def _asdf_shim_target(path: Path, name: str) -> Path | None:
    """The real binary behind an asdf shim, from the shim header and ~/.tool-versions."""
    try:
        if path.stat().st_size > 4096:
            return None
        text = path.read_text(errors="replace")
    except OSError:
        return None
    if not text.startswith("#!") or "asdf exec" not in text:
        return None
    plugins = {}
    for line in text.splitlines():
        if line.startswith("# asdf-plugin:"):
            parts = line.split()
            if len(parts) >= 4:
                plugins.setdefault(parts[2], []).append(parts[3])
    data_dir = path.parent.parent
    try:
        versions = (Path.home() / ".tool-versions").read_text(errors="replace").splitlines()
    except OSError:
        versions = []
    for plugin, available in plugins.items():
        selected = next((line.split()[1:] for line in versions if line.split()[:1] == [plugin]), [])
        for version in [*selected, *reversed(available)]:
            candidate = data_dir / "installs" / plugin / version / "bin" / name
            if version in available and candidate.is_file():
                return candidate
    return None


def resolve_executables(names: Iterable[str], path_env: str) -> dict[str, Path]:
    """Host executables for allowlisted names, version-manager shims resolved."""
    resolved: dict[str, Path] = {}
    for name in names:
        found = shutil.which(name, path=path_env)
        if found is None:
            continue
        path = Path(found).absolute()
        resolved[name] = _asdf_shim_target(path, name) or path
    return resolved


def process_runtime(executables: Mapping[str, Path], *, interpreter: str | os.PathLike = sys.executable
                    ) -> IsolationRuntime:
    """Read-only host paths for the interpreter and the allowlisted executables.

    Each executable file and its symlink hops; Node additionally gets only its
    bundled npm tree; the interpreter its library trees (``for_python``).
    Directories such as ``~/.local/bin`` are never bound wholesale.
    """
    base = IsolationRuntime.for_python(interpreter)
    paths: set[Path] = set(base.read_only_paths)
    for path in executables.values():
        paths.update(_executable_paths(path))
        real = Path(path).resolve()
        if real.name.startswith("node") and real.parent.name == "bin":
            paths.update(_prefix_library_paths(real.parent.parent, node=True))
    if sys.platform == "darwin":
        # #1129: install directories and dylib dependencies (Homebrew, asdf, uv).
        paths.update(_seatbelt.runtime_paths(executables, interpreter))
    paths = {Path(os.path.normpath(path)) for path in paths if not _under_usr(path)}
    identity = _digest({"interpreter": str(interpreter), "paths": sorted(map(str, paths))})
    return IsolationRuntime(Path(interpreter), tuple(sorted(paths)), identity)


# ------------------------------------------------------- command assembly

@dataclass
class SandboxLaunch:
    argv: list[str]
    pass_fds: list[int]
    status_read_fd: int
    view: WorkspaceView
    _owned: list[int] = field(default_factory=list)
    # Resolves the launch's agent network on the launcher thread (#1130).
    network: Callable[[], "AgentNetwork"] | None = None

    def close_child_fds(self) -> None:
        """Release the fds only the child needed (after spawn or on failure)."""
        for fd in self._owned:
            try:
                os.close(fd)
            except OSError:
                pass
        self._owned.clear()
        self.view.close()

    def close(self) -> None:
        self.close_child_fds()
        try:
            os.close(self.status_read_fd)
        except OSError:
            pass


def _runtime_args(runtime_paths: Iterable[Path]) -> list[str]:
    args: list[str] = []
    seen: set[Path] = set()
    for path in sorted({Path(os.path.normpath(item)) for item in runtime_paths}, key=lambda item: len(item.parts)):
        if _under_usr(path) or path in seen:
            continue
        seen.add(path)
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        else:
            args += ["--ro-bind", str(path), str(path)]
    return args


def _system_root_args() -> list[str]:
    """Read-only ``/usr`` with the merged-usr top-level links, and read-only ``/etc``."""
    args = ["--ro-bind", "/usr", "/usr"]
    for name in ("bin", "sbin", "lib", "lib64", "lib32"):
        if Path("/" + name).is_symlink() and os.readlink("/" + name).lstrip("/").startswith("usr/"):
            args += ["--symlink", os.readlink("/" + name).lstrip("/"), "/" + name]
    return args + ["--ro-bind", "/etc", "/etc"]


def sandbox_launch(target: Sequence[str], *, posture: ProcessIsolationPosture, runtime: IsolationRuntime,
                   view: WorkspaceView, cwd: Path, writable: Sequence[Path] = (), network: Literal["none", "joined"],
                   bootstrap: Sequence[str] = ()) -> SandboxLaunch:
    """The argv (bootstrap -> bwrap -> guard -> target) and fds for one launch.

    ``network="joined"`` (every product launch, #1130): bwrap shares the
    network namespace it starts in, which is the agent network the bootstrap
    joined (``--join-netns``). There is no host-network mode. ``"none"``
    (``--unshare-net``, a fresh loopback-only namespace) is used only by the
    probe's baseline run.
    """
    if not posture.isolated:
        raise blocked(posture.reason or "probe_failed")
    if not target or any(type(item) is not str or "\x00" in item for item in target):
        raise ValueError("argv must be non-empty strings")
    if network not in ("none", "joined"):
        raise ValueError("network must be 'none' or 'joined'")
    args = ["--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-uts"]
    if network == "none":
        args.append("--unshare-net")
    # No --new-session: the leader keeps the bootstrap's session and process
    # group so the manager's group tree-kill reaches every sandbox process.
    args += ["--die-with-parent", "--cap-drop", "ALL", "--disable-userns", "--assert-userns-disabled",
             *_system_root_args(), "--proc", "/proc", "--dev", "/dev",
             "--size", str(SANDBOX_TMP_BYTES), "--tmpfs", "/tmp"]
    # Only the probed runtime is bound: never a path read from agent-writable
    # state (#1399 review B1: a workspace .venv's pyvenv.cfg named arbitrary
    # host files and sockets through its interpreter symlink).
    args += _runtime_args(runtime.read_only_paths)
    for path in sorted({Path(os.path.normpath(item)) for item in writable}, key=lambda item: len(item.parts)):
        if _under_usr(path) or path == view.root or view.root in path.parents:
            raise ValueError("writable sandbox paths must lie outside /usr and the workspace")
        args += ["--bind", str(path), str(path)]
    args += view.args
    egress = posture.egress if network == "joined" else "none"
    resolv_fd = _anonymous_file()
    try:
        os.write(resolv_fd, resolv_conf(egress).encode())
        os.lseek(resolv_fd, 0, os.SEEK_SET)
    except OSError:
        os.close(resolv_fd)
        raise
    args += _resolv_conf_args(resolv_fd, view.root)
    args += ["--remount-ro", "/", "--chdir", str(cwd)]
    status_read, status_write = os.pipe2(os.O_CLOEXEC)
    args_fd = _anonymous_file()
    try:
        os.write(args_fd, b"".join(os.fsencode(item) + b"\0" for item in args))
        os.lseek(args_fd, 0, os.SEEK_SET)
    except OSError:
        for fd in (status_read, status_write, args_fd, resolv_fd):
            os.close(fd)
        raise
    spec = {"status_fd": status_write, "denied": list(view.denied), "read_only": [list(item) for item in view.read_only],
            "levels": [str(view.root) if level == "." else str(view.root / level) for level in view.levels],
            "absent": list(view.absent), "interfaces_up": interfaces_up(egress),
            # A joined launch is bound to its network's inode at fork
            # (``bind_guard_network``); until then the guard refuses it.
            "netns_inode": None if network == "none" else NETNS_UNBOUND}
    argv = [*bootstrap, posture.bwrap_path, "--args", str(args_fd), "--",
            str(runtime.interpreter), "-I", "-S", "-B", "-c", GUARD_SOURCE, json.dumps(spec), *target]
    return SandboxLaunch(argv, [args_fd, status_write, resolv_fd, *view.fds], status_read, view,
                         [args_fd, status_write, resolv_fd])


def resolv_conf(egress: str) -> str:
    """The sandbox's own resolv.conf (#1130): pasta's DNS forward, or no name server at all."""
    if egress == "pasta":
        return f"# Seraph agent network: DNS goes only to this computer's resolver, through pasta.\nnameserver {PASTA_DNS}\n"
    # No name server: lookups go to the agent's own loopback and fail at once.
    return "# Seraph agent network: no internet, so no name server.\n"


_RESOLV_FORBIDDEN_ROOTS = ("/proc", "/dev", "/sys", "/tmp")


def _resolv_conf_args(fd: int, workspace_root: Path, *, host: Path = Path("/etc/resolv.conf")) -> list[str]:
    """bwrap arguments that put the sandbox's resolv.conf where the host's ``/etc/resolv.conf`` resolves.

    ``/etc`` is the host's, read-only; its ``resolv.conf`` is often a link
    (systemd-resolved: ``/run/systemd/resolve/stub-resolv.conf``), so the
    data is bound at the link's resolved target, whose directory is created
    in the sandbox root when it lies outside ``/etc`` and ``/usr``. A host
    without one, or one that resolves into ``/proc``, ``/dev``, ``/sys``,
    ``/tmp`` or the workspace, gets none: lookups then fail at once.
    """
    if not os.path.lexists(host):
        return []
    target = Path(os.path.realpath(host))
    if target in (workspace_root, *workspace_root.parents) or workspace_root in target.parents or any(
            str(target) == root or str(target).startswith(root + "/") for root in _RESOLV_FORBIDDEN_ROOTS):
        return []
    args: list[str] = []
    if _under_usr(target) or target.parts[1:2] == ("etc",):
        if not target.is_file():
            return []
    else:
        args += ["--dir", str(target.parent)]
    return args + ["--ro-bind-data", str(fd), str(target)]


NETNS_UNBOUND = "unbound"


def bind_guard_network(argv: Sequence[str], netns_inode: int) -> list[str]:
    """``argv`` with the guard's spec bound to the agent network ``netns_inode`` (at fork).

    The guard then requires ``/proc/self/ns/net`` to be exactly that
    namespace, so a launch that joined another network, or none, is refused
    inside the sandbox before the command runs.
    """
    argv = list(argv)
    index = argv.index(GUARD_SOURCE) + 1
    spec = json.loads(argv[index])
    if spec.get("netns_inode") != NETNS_UNBOUND:
        raise ValueError("the guard spec is not awaiting an agent network")
    argv[index] = json.dumps({**spec, "netns_inode": int(netns_inode)})
    return argv


STARTUP_INTERRUPTED = "interrupted"


def await_startup(popen: subprocess.Popen, status_read_fd: int, *,
                  interrupted: Callable[[], bool] | None = None, poll_seconds: float = 0.05) -> str | None:
    """None once the guard reported ``ok``; otherwise why the launch never reached the command.

    The status pipe's write end is held only by bwrap and the guard (the
    backend closed its copy after the fork), so the wait ends on the guard's
    line or on EOF, which means the launch is over: there is no deadline.
    bwrap exits before ``exec`` without the guard's sentinel when it cannot
    build the sandbox; the guard reports ``mismatch:<reason>`` when the view
    or capabilities are not what was requested. ``interrupted`` (the
    command's own deadline or cancellation) is re-read every
    ``poll_seconds`` and returns ``STARTUP_INTERRUPTED``; the caller stops
    the group, which ends the launch.
    """
    del popen  # the pipe alone decides; kept for the callers' symmetry
    buffer = b""
    while b"\n" not in buffer:
        if interrupted is not None:
            if interrupted():
                return STARTUP_INTERRUPTED
            ready, _, _ = select.select([status_read_fd], [], [], poll_seconds)
            if not ready:
                continue
        chunk = os.read(status_read_fd, 512)
        if not chunk:
            break
        buffer += chunk
    line = buffer.split(b"\n", 1)[0].decode(errors="replace")
    if line == "ok":
        return None
    if line.startswith("mismatch:network:"):
        return "agent_network_mismatch:" + line[len("mismatch:network:"):]
    if line.startswith("mismatch:"):
        return "workspace_view_mismatch:" + line[len("mismatch:"):]
    return "sandbox_startup_failed"


# ---------------------------------------------------------- agent network

NS_GET_USERNS = 0xB701  # _IO(0xb7, 0x1): the user namespace that owns a namespace fd
# The anchor's fixed program: it blocks until Seraph closes the hold pipe (or
# dies). It takes no agent input and sees no workspace.
ANCHOR_SOURCE = "import os\nos.read(0, 1)\n"
_BOOTSTRAP = Path(__file__).resolve().parents[1] / "tools" / "process_limit_bootstrap.py"
# Fixed rlimit ceilings for the probe's and the anchor's bootstrap (the process tools pass their own).
_PROBE_CEILINGS = ("300", str(8 * 1024 ** 3), "64", str(1024 * 1024))


# pasta lives as long as its network: a CPU-seconds ceiling would cut a busy
# session's internet mid-use, so its CPU ceiling is out of reach; the others
# are the probe's.
_PASTA_CEILINGS = (str(2 ** 40), *_PROBE_CEILINGS[1:])
# The setup helper's batch goes through a pipe written before the helper runs.
_MAX_SETUP_BATCH = 60_000
# How often a network setup re-reads its ``interrupted`` callback (a fence or
# teardown), as ``await_startup`` does; never a deadline.
_SETUP_POLL_SECONDS = 0.05


class AgentNetworkFailed(Exception):
    """The agent network could not be built; ``diagnostic`` is the failing step's line.

    ``egress`` names an ``agent_egress_unavailable`` reason when the anchor
    worked and only the internet side (pasta, its interface or the blocked
    routes) failed.
    """

    def __init__(self, diagnostic: str = "", *, egress: str | None = None):
        super().__init__(diagnostic or "agent network anchor failed")
        self.diagnostic = diagnostic
        self.egress = egress


class AgentNetworkInterrupted(AgentNetworkFailed):
    """A workspace fence or session teardown stopped a network setup that was waiting."""


def pasta_argv(pasta_path: str, userns_fd: int, netns_fd: int,
               allowlist: AgentNetworkAllowList = EMPTY_ALLOWLIST) -> list[str]:
    """pasta's fixed invocation (#1130): no agent input, no port mapping in either direction.

    ``-t/-u none``: nothing on the host reaches into the agent network.
    ``-T/-U none``: the agent network's 127.0.0.1 never reaches host loopback;
    with an operator allow-list (slice 3) exactly its ports, so
    ``127.0.0.1:<port>`` inside reaches the host's ``127.0.0.1:<port>`` and
    nothing else does (pasta holds that port, so no agent server can bind it).
    ``--no-map-gw``: the gateway address is not host loopback. IPv4 only. The
    namespaces are the held fds (as ``/proc/self/fd`` paths of pasta itself).
    """
    return [pasta_path, "--foreground", "--quiet", "-4", "--config-net", "--no-dhcp", "--no-map-gw",
            "-t", "none", "-u", "none", "-T", _port_spec(allowlist.tcp_ports), "-U", _port_spec(allowlist.udp_ports),
            "-I", PASTA_INTERFACE,
            "-a", PASTA_ADDRESS, "-n", PASTA_PREFIX, "-g", PASTA_GATEWAY, "--dns-forward", PASTA_DNS,
            "--userns", f"/proc/self/fd/{userns_fd}", "--netns", f"/proc/self/fd/{netns_fd}"]


def classify_pasta_failure(stderr: str) -> str:
    """The egress reason for a pasta that exited before its interface was ready."""
    return "tun_unavailable" if "tun" in (stderr or "").lower() else "pasta_denied"


def _local_routes(fib_trie: str | None) -> set[ipaddress.IPv4Network]:
    """Every ``/<n> host LOCAL`` entry of the kernel's routing tables (this host's own addresses)."""
    if fib_trie is None:
        fib_trie = Path("/proc/self/net/fib_trie").read_text()
    found: set[ipaddress.IPv4Network] = set()
    last: str | None = None
    for line in fib_trie.splitlines():
        text = line.strip()
        if text.startswith("|-- "):
            last = text[4:].strip()
            continue
        fields = text.split()
        if last is None or len(fields) != 3 or fields[1:] != ["host", "LOCAL"] or not fields[0].startswith("/"):
            continue
        try:
            found.add(ipaddress.IPv4Network(f"{last}{fields[0]}", strict=False))
        except ValueError:
            continue
    return found


def local_networks(fib_trie: str | None = None) -> tuple[str, ...]:
    """Every address (or AnyIP prefix) of this host, private ones included, loopback excluded.

    A local-network allow-list entry that is one of these would reach every
    service of this computer listening on that address (Seraph's API
    included), so such an entry is never in effect (#1130 slice 3).
    """
    return tuple(str(network) for network in sorted(_local_routes(fib_trie))
                 if not network.network_address.is_loopback)


def host_addresses(fib_trie: str | None = None) -> tuple[str, ...]:
    """This host's own IPv4 local routes that the blocked ranges do not cover, as CIDR blocks.

    Read from the kernel's local routing table (``/proc/self/net/fib_trie``,
    the backend's network namespace, which is where pasta opens its
    sockets): every ``/<n> host LOCAL`` entry, so an interface address is a
    ``/32`` and an AnyIP local route (``ip route add local 203.0.113.0/24 dev
    lo``) is its whole prefix. A public server address would otherwise reach
    host services listening on 0.0.0.0 through pasta, so each gets a
    ``prohibit`` route.
    """
    found = _local_routes(fib_trie)
    ranges = [ipaddress.IPv4Network(item) for item in BLOCKED_RANGES]
    return tuple(str(network) for network in sorted(found) if not network.network_address.is_loopback
                 and not any(network.subnet_of(blocked) for blocked in ranges))


def blocked_routes_batch(host_blocks: Iterable[str], *, ipv6: bool | None = None) -> str:
    """The setup helper's ``ip -batch`` input for a new network: every blocked range and host block.

    With IPv6 in the kernel, ``::/0`` is prohibited too (the helper also turns
    IPv6 off on pasta's interface): internet is IPv4 only (#1130 Q4).
    """
    if ipv6 is None:
        ipv6 = os.path.exists("/proc/sys/net/ipv6")
    targets = [*BLOCKED_RANGES, *host_blocks, *(["::/0"] if ipv6 else [])]
    return "".join(f"route add prohibit {target}\n" for target in targets)


def _readable(fd: int) -> bool:
    """Whether ``fd`` is readable right now (a non-blocking check, not a wait)."""
    ready, _, _ = select.select([fd], [], [], 0)
    return bool(ready)


def _close_quietly(*fds: int | None) -> None:
    for fd in fds:
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class AgentNetwork:
    """One agent network (#1130, ADR-039): a private user + network namespace.

    A bwrap *anchor* (``--unshare-user --unshare-net``, every capability
    dropped, no workspace, a fixed pause program) creates the namespaces.
    Seraph opens the anchor's ``ns/net`` and gets its owning user namespace
    with ``NS_GET_USERNS``; launches join through these held fds, never a
    ``/proc/<pid>`` path. The anchor's init is held as a pidfd, so its stop is
    proven by identity. Fork it from the sandbox launcher thread:
    ``--die-with-parent`` then ties it to the backend process.
    """

    def __init__(self, anchor: subprocess.Popen, *, pidfd: int, userns_fd: int, netns_fd: int, hold_fd: int,
                 stderr_fd: int, scope: str):
        self.anchor = anchor
        self.pidfd = pidfd
        self.userns_fd = userns_fd
        self.netns_fd = netns_fd
        self.hold_fd = hold_fd
        self.stderr_fd = stderr_fd
        self.scope = scope
        self.members: list[subprocess.Popen] = []
        self.stopped = False
        # #1130 slice 2: pasta attached to the anchor, and the host addresses
        # whose /32 routes are in place.
        self.egress: Literal["pasta", "none"] = "none"
        self.pasta: subprocess.Popen | None = None
        self.pasta_pidfd: int | None = None
        self.pasta_stderr_fd: int | None = None
        self.ip_path: str | None = None
        self.host_blocks: tuple[str, ...] = ()
        # #1130 slice 3: the operator allow-list pasta and the routes were built with.
        self.allowlist: AgentNetworkAllowList = EMPTY_ALLOWLIST
        # A route update that failed leaves the routes unproven: the network
        # is then treated as lost (rebuilt, or refused while commands run).
        self.broken = False

    @classmethod
    def create(cls, posture: ProcessIsolationPosture, runtime: IsolationRuntime, *, scope: str,
               host_blocks: Sequence[str] | None = None,
               interrupted: Callable[[], bool] | None = None) -> "AgentNetwork":
        """Start an anchor and take its namespace fds; ``AgentNetworkFailed`` otherwise.

        There is no deadline: the wait ends on bwrap's ``--info-fd`` report
        or on EOF, which means bwrap is gone (its write end is held only by
        bwrap; the anchor's program never gets it). With an internet posture
        (``posture.egress == "pasta"``), pasta is then attached and the
        blocked routes set (``attach_pasta``); a failure there stops the
        anchor and raises with ``egress`` set.
        """
        network = cls._create_anchor(posture, runtime, scope=scope)
        if posture.egress == "pasta":
            try:
                network.attach_pasta(posture, host_addresses() if host_blocks is None else host_blocks,
                                     interrupted=interrupted)
            except BaseException as exc:
                stopped = network.stop()
                unproven = "" if stopped == "stopped" else "; the partial network could not be proven stopped"
                if isinstance(exc, AgentNetworkInterrupted):
                    raise AgentNetworkInterrupted(exc.diagnostic + unproven, egress=exc.egress) from None
                if isinstance(exc, AgentNetworkFailed):
                    raise AgentNetworkFailed(exc.diagnostic + unproven, egress=exc.egress) from None
                if isinstance(exc, (OSError, ValueError)):
                    raise AgentNetworkFailed(type(exc).__name__ + unproven, egress="probe_failed") from None
                raise
        return network

    @classmethod
    def _create_anchor(cls, posture: ProcessIsolationPosture, runtime: IsolationRuntime, *,
                       scope: str) -> "AgentNetwork":
        if not posture.isolated or not posture.bwrap_path:
            raise AgentNetworkFailed("the sandbox posture is not available")
        info_read = info_write = hold_read = hold_write = stderr_fd = None
        pidfd = netns_fd = userns_fd = None
        anchor: subprocess.Popen | None = None
        try:
            info_read, info_write = os.pipe2(os.O_CLOEXEC)
            hold_read, hold_write = os.pipe2(os.O_CLOEXEC)
            stderr_fd = _anonymous_file()
            # Through the bootstrap: bwrap's own --die-with-parent covers only its
            # child, so the bootstrap arms PR_SET_PDEATHSIG for bwrap itself (the
            # anchor dies when the forking thread does, whatever else holds its pipes).
            argv = [sys.executable, "-I", "-S", "-B", str(_BOOTSTRAP), "--parent-death-signal", str(os.getpid()),
                    *_PROBE_CEILINGS, "--",
                    posture.bwrap_path, "--unshare-user", "--unshare-net", "--unshare-pid", "--unshare-ipc",
                    "--unshare-uts", "--die-with-parent", "--cap-drop", "ALL", *_system_root_args(),
                    *_runtime_args(runtime.read_only_paths), "--remount-ro", "/", "--info-fd", str(info_write),
                    "--", str(runtime.interpreter), "-I", "-S", "-B", "-c", ANCHOR_SOURCE]
            anchor = subprocess.Popen(argv, stdin=hold_read, stdout=subprocess.DEVNULL, stderr=stderr_fd,
                                      pass_fds=[info_write], close_fds=True,
                                      env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, start_new_session=True)
            _close_quietly(info_write, hold_read)
            info_write = hold_read = None
            info = _read_anchor_info(info_read)
            if info is None:
                raise AgentNetworkFailed(_anchor_diagnostic(anchor, stderr_fd))
            child = int(info["child-pid"])
            pidfd = os.pidfd_open(child)
            netns_fd = os.open(f"/proc/{child}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
            # The namespace bwrap reported, and never the backend's own.
            if os.fstat(netns_fd).st_ino != int(info["net-namespace"]):
                raise AgentNetworkFailed("the anchor's network namespace changed identity")
            if os.fstat(netns_fd).st_ino == os.stat("/proc/self/ns/net").st_ino:
                raise AgentNetworkFailed("the anchor shares the host network namespace")
            userns_fd = int(fcntl.ioctl(netns_fd, NS_GET_USERNS))
            # Alive after the opens: the pid was never reused in between.
            signal.pidfd_send_signal(pidfd, 0)
        except BaseException as exc:
            diagnostic = exc.diagnostic if isinstance(exc, AgentNetworkFailed) else type(exc).__name__
            if anchor is not None:
                try:
                    if anchor.poll() is None:
                        anchor.kill()
                    anchor.wait()
                except OSError:
                    pass
            _close_quietly(info_read, info_write, hold_read, hold_write, stderr_fd, pidfd, netns_fd, userns_fd)
            if isinstance(exc, (AgentNetworkFailed, OSError, ValueError, KeyError, TypeError)):
                raise AgentNetworkFailed(diagnostic) from None
            raise
        _close_quietly(info_read)
        return cls(anchor, pidfd=pidfd, userns_fd=userns_fd, netns_fd=netns_fd, hold_fd=hold_write,
                   stderr_fd=stderr_fd, scope=scope)

    def attach_pasta(self, posture: ProcessIsolationPosture, host_blocks: Sequence[str], *,
                     interrupted: Callable[[], bool] | None = None, restart: bool = False) -> None:
        """Attach pasta to this anchor and set the blocked routes (#1130 slice 2).

        pasta starts from the calling (launcher) thread through the bootstrap,
        which arms ``PR_SET_PDEATHSIG`` before exec, so it dies with the
        backend. Readiness has no clock: the setup helper waits on netlink
        events for pasta's interface, and this waits for the helper's result
        or for pasta's exit on its pidfd, whichever comes first.

        The operator allow-list (``posture.allowlist``, slice 3) gives pasta
        its ``-T``/``-U`` ports and the helper its local-network /32 routes.
        ``restart`` (``restart_pasta``) re-adds only those routes: the
        ``prohibit`` routes have no device and outlive the old interface.
        """
        if not posture.pasta_path or not posture.ip_path:
            raise AgentNetworkFailed("pasta or ip is not available", egress="pasta_missing")
        self.ip_path = posture.ip_path
        self.pasta_stderr_fd = _anonymous_file()
        allowlist = posture.allowlist
        # ``--ignore-sigxfsz``: pasta's stderr file stays bounded by its RLIMIT_FSIZE,
        # and a write past it fails with EFBIG instead of killing pasta.
        argv = [sys.executable, "-I", "-S", "-B", str(_BOOTSTRAP), "--parent-death-signal", str(os.getpid()),
                "--ignore-sigxfsz", *_PASTA_CEILINGS, "--",
                *pasta_argv(posture.pasta_path, self.userns_fd, self.netns_fd, allowlist)]
        self.pasta = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=self.pasta_stderr_fd, pass_fds=[self.userns_fd, self.netns_fd],
                                      close_fds=True, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                                      start_new_session=True)
        self.pasta_pidfd = os.pidfd_open(self.pasta.pid)
        self.egress = "pasta"
        hosts = tuple(host_blocks)
        batch = "" if restart else blocked_routes_batch(hosts)
        self._setup(batch + allowlist.lan_routes_batch(), wait_interface=PASTA_INTERFACE, interrupted=interrupted)
        self.host_blocks = hosts
        self.allowlist = allowlist

    def restart_pasta(self, posture: ProcessIsolationPosture, *,
                      interrupted: Callable[[], bool] | None = None) -> None:
        """Restart this network's pasta with ``posture.allowlist`` (#1130 slice 3).

        Called on a real change of the operator allow-list, for a network that
        keeps running commands. The old pasta is killed and reaped first, so
        its forwards and its interface (with every route through it) are gone
        before the new one starts: a removed entry stops working at once, for
        open connections too (every connection through pasta is reset). A
        failure leaves the network without pasta and marked broken, so it is
        never used again (rebuilt, or ``agent_network_lost`` while commands
        run): never an unproven allow-list, never the host network.
        """
        if self.egress != "pasta" or self.pasta is None:
            raise AgentNetworkFailed("this agent network has no internet to restart")
        try:
            if self.pasta.poll() is None:
                self.pasta.kill()
            self.pasta.wait()
        except BaseException:
            self.broken = True
            raise
        finally:
            _close_quietly(self.pasta_pidfd, self.pasta_stderr_fd)
            self.pasta_pidfd = self.pasta_stderr_fd = None
        try:
            self.attach_pasta(posture, self.host_blocks, interrupted=interrupted, restart=True)
        except BaseException:
            self.broken = True
            if self.pasta is not None:
                try:
                    if self.pasta.poll() is None:
                        self.pasta.kill()
                    self.pasta.wait()
                except OSError:
                    pass
            raise

    def refresh_host_blocks(self, current: Sequence[str], *,
                            interrupted: Callable[[], bool] | None = None) -> bool:
        """Bring the host-address routes (CIDR blocks) up to ``current``; True when they changed.

        Called at each launch with the host's addresses read then (#1130 Q6):
        the routes change only when the address list really changed. A failed
        update marks the network broken (it is never used with unproven routes).
        """
        current = tuple(current)
        if self.egress != "pasta" or current == self.host_blocks:
            return False
        added = [address for address in current if address not in self.host_blocks]
        removed = [address for address in self.host_blocks if address not in current]
        batch = "".join([*(f"route replace prohibit {block}\n" for block in added),
                         *(f"route del prohibit {block}\n" for block in removed)])
        try:
            self._setup(batch, wait_interface=None, interrupted=interrupted)
        except BaseException:
            self.broken = True
            raise
        self.host_blocks = current
        return True

    def _setup(self, batch: str, *, wait_interface: str | None,
               interrupted: Callable[[], bool] | None) -> None:
        """Run the fixed setup helper once and require its success.

        The helper is the bootstrap joined to the anchor (``--join-netns``),
        holding only ``CAP_NET_ADMIN`` as an ambient capability in the anchor's
        user namespace (``--network-setup``); it waits on netlink for
        ``wait_interface`` when given, then execs ``ip -batch -`` with the
        input generated here. Its stdout reaches EOF when it and ``ip`` are
        gone; pasta's exit (pidfd) ends the wait first if it comes first.
        """
        data = batch.encode()
        if len(data) >= _MAX_SETUP_BATCH:
            raise AgentNetworkFailed("too many host addresses to block", egress="probe_failed")
        stdin_read = stdin_write = out_read = out_write = stderr_fd = None
        helper: subprocess.Popen | None = None
        try:
            stdin_read, stdin_write = os.pipe2(os.O_CLOEXEC)
            out_read, out_write = os.pipe2(os.O_CLOEXEC)
            stderr_fd = _anonymous_file()
            os.write(stdin_write, data)  # below the pipe's capacity: never blocks
            _close_quietly(stdin_write)
            stdin_write = None
            argv = [sys.executable, "-I", "-S", "-B", str(_BOOTSTRAP), "--parent-death-signal", str(os.getpid()),
                    *join_bootstrap_args(self), "--network-setup", wait_interface or "-", *_PROBE_CEILINGS, "--",
                    str(self.ip_path), "-batch", "-"]
            helper = subprocess.Popen(argv, stdin=stdin_read, stdout=out_write, stderr=stderr_fd,
                                      pass_fds=[self.userns_fd, self.netns_fd], close_fds=True,
                                      env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, start_new_session=True)
            _close_quietly(stdin_read, out_write)
            stdin_read = out_write = None
            output = self._await_setup(out_read, interrupted)
            helper.wait()  # its stdout reached EOF: the helper and ip are gone
            if helper.returncode != 0 or (wait_interface is not None and b"link_ready" not in output):
                raise AgentNetworkFailed(_last_line(stderr_fd) or "the network setup helper failed",
                                         egress="probe_failed")
        finally:
            if helper is not None and helper.returncode is None:
                try:
                    helper.kill()
                    helper.wait()
                except OSError:
                    pass
            _close_quietly(stdin_read, stdin_write, out_read, out_write, stderr_fd)

    def _await_setup(self, out_read: int, interrupted: Callable[[], bool] | None) -> bytes:
        """The helper's stdout up to EOF; raises when pasta exits first or the wait is interrupted."""
        buffer = b""
        while True:
            watched = [out_read, *([self.pasta_pidfd] if self.pasta_pidfd is not None else [])]
            if interrupted is not None:
                if interrupted():
                    raise AgentNetworkInterrupted("a workspace fence or session teardown stopped the network setup")
                ready, _, _ = select.select(watched, [], [], _SETUP_POLL_SECONDS)
            else:
                ready, _, _ = select.select(watched, [], [])
            if self.pasta_pidfd is not None and self.pasta_pidfd in ready:
                lines = self._pasta_diagnostic()
                raise AgentNetworkFailed((lines[-1] if lines else "pasta exited")[:240],
                                         egress=classify_pasta_failure("\n".join(lines)))
            if out_read in ready:
                chunk = os.read(out_read, 512)
                if not chunk:
                    return buffer
                buffer += chunk

    def _pasta_diagnostic(self) -> list[str]:
        """pasta's stderr lines after it exited (reaped here: pasta belongs to this network).

        pasta also logs to syslog; without one it adds "Failed to send ... to
        syslog" lines, which are dropped.
        """
        if self.pasta is None or self.pasta_stderr_fd is None:
            return []
        try:
            self.pasta.wait()
            os.lseek(self.pasta_stderr_fd, 0, os.SEEK_SET)
            text = os.read(self.pasta_stderr_fd, 65536).decode(errors="replace")
        except OSError:
            return []
        return [line.strip() for line in text.splitlines()
                if line.strip() and not (line.startswith("Failed to send") and "syslog" in line)]

    def drop_egress(self) -> None:
        """Kill and reap this network's pasta and mark it broken (#1130 slice 3 review).

        Used when an allow-list change cannot be applied to this network: it
        then keeps no path out at all (no internet, no allow-listed service)
        instead of an older, wider allow-list, and is never used again
        (rebuilt when idle, ``agent_network_lost`` while its commands run).
        """
        self.broken = True
        if self.pasta is not None:
            try:
                if self.pasta.poll() is None:
                    self.pasta.kill()
                self.pasta.wait()
            except OSError:
                pass
        _close_quietly(self.pasta_pidfd, self.pasta_stderr_fd)
        self.pasta_pidfd = self.pasta_stderr_fd = None

    def alive(self) -> bool:
        """Whether the anchor (and pasta, in internet mode) still runs: seen at a launch, no watcher, no clock."""
        return (not self.stopped and not self.broken and self.anchor.poll() is None and not _readable(self.pidfd)
                and (self.pasta_pidfd is None or not _readable(self.pasta_pidfd)))

    @property
    def netns_inode(self) -> int:
        return os.fstat(self.netns_fd).st_ino

    def has_live_members(self) -> bool:
        """Whether a command launched into this network still runs; exited ones are dropped.

        Called on each launch and release, so the list stays as long as the
        network's running commands. The check never reaps (``member_running``):
        each leader belongs to its owner (``run_owned_argv``, the manager's
        stop and identity checks), which must be the one to collect it.
        """
        self.members = [member for member in self.members if member_running(member)]
        return bool(self.members)

    def join_fds(self) -> tuple[int, int]:
        if self.stopped:
            raise AgentNetworkFailed("the agent network was stopped")
        return self.userns_fd, self.netns_fd

    def stop(self) -> str:
        """Stop the anchor by identity and release the namespace fds: ``stopped`` or ``unknown``.

        The anchor is killed and reaped; its namespace init (the pidfd) gets
        SIGKILL and the wait ends when it has exited, which the kernel
        reports on the pidfd. Commands still running keep the namespace until
        they exit; nothing here touches them.
        """
        if self.stopped:
            return "stopped"
        status = "stopped"
        try:
            if self.pasta is not None:
                # pasta is this network's own child (the bootstrap exec'd it):
                # killed and reaped, so its stop is proven.
                if self.pasta.poll() is None:
                    self.pasta.kill()
                self.pasta.wait()
            _close_quietly(self.hold_fd)
            if self.anchor.poll() is None:
                self.anchor.kill()
            self.anchor.wait()
            try:
                signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            select.select([self.pidfd], [], [])  # readable once that process has exited
        except Exception:
            status = "unknown"
        finally:
            self.stopped = True
            _close_quietly(self.pidfd, self.userns_fd, self.netns_fd, self.stderr_fd, self.pasta_pidfd,
                           self.pasta_stderr_fd)
        return status


def member_running(process: subprocess.Popen) -> bool:
    """Whether a launched leader is still running, without reaping it.

    ``Popen.poll()`` would reap an exited leader from under its owner, whose
    verified group stop relies on an unreaped PID. ``waitid(WNOWAIT)``
    reports an exited child and leaves it to be collected; a child already
    collected elsewhere (``ChildProcessError``) is not running.
    """
    if process.returncode is not None:
        return False
    if not hasattr(os, "waitid"):  # not Linux: no agent network exists there
        return True
    try:
        state = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return False
    return state is None


def _read_anchor_info(fd: int) -> dict | None:
    """bwrap's ``--info-fd`` JSON (``child-pid``, ``net-namespace``), or None on EOF first."""
    buffer = b""
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            return None
        buffer += chunk
        try:
            info = json.loads(buffer.decode())
        except (UnicodeDecodeError, ValueError):
            continue
        return info if isinstance(info, dict) and "child-pid" in info and "net-namespace" in info else None


def _last_line(fd: int) -> str:
    """The last non-empty line written to the anonymous file ``fd`` (a diagnostic, at most 240 chars)."""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        text = os.read(fd, 8192).decode(errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:240] if lines else ""


def _anchor_diagnostic(anchor: subprocess.Popen, stderr_fd: int) -> str:
    """bwrap's last diagnostic line, after stopping the failed anchor.

    The anchor may still run (its report lacked a field), so it is killed
    before the wait: the launcher thread never waits on a live anchor.
    """
    try:
        if anchor.poll() is None:
            anchor.kill()
        anchor.wait()
        os.lseek(stderr_fd, 0, os.SEEK_SET)
        text = os.read(stderr_fd, 8192).decode(errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:240] if lines else ""


def join_bootstrap_args(network: AgentNetwork) -> list[str]:
    """``process_limit_bootstrap`` arguments that enter ``network`` before ``exec`` of bwrap."""
    userns_fd, netns_fd = network.join_fds()
    return ["--join-netns", str(userns_fd), str(netns_fd)]


# ------------------------------------------------------------------ probe

_cache: dict[tuple, ProcessIsolationPosture] = {}
_cache_lock = threading.Lock()


def egress_dependencies() -> tuple[str, str, str, str] | str:
    """(pasta path, pasta sha256, ip path, ip sha256) when internet through pasta can be tried; else the egress reason.

    pasta and ip are looked up in system directories only. pasta must list
    every flag Seraph passes, and ``/dev/net/tun`` must open for this user.
    The real attach is the probe's joined run.
    """
    pasta = shutil.which("pasta", path=EGRESS_TOOL_PATH)
    if pasta is None:
        return "pasta_missing"
    # Not resolved: pasta is usually a link to passt, and the one binary acts
    # by the name it is run as (``passt --help`` lists passt's options).
    pasta_path = str(Path(pasta).absolute())
    if not set(REQUIRED_PASTA_FLAGS) <= pasta_flags(pasta_path):
        return "pasta_unsupported"
    ip = shutil.which("ip", path=EGRESS_TOOL_PATH)
    if ip is None:
        return "iproute_missing"
    try:
        os.close(os.open(TUN_DEVICE, os.O_RDWR | os.O_CLOEXEC))
    except OSError:
        return "tun_unavailable"
    ip_path = str(Path(ip).resolve())
    return pasta_path, _file_sha256(Path(pasta_path)), ip_path, _file_sha256(Path(ip_path))


def probe(runtime: IsolationRuntime, *, hidden_paths: Sequence[str] = (), forbidden_ancestors: Sequence[str] = (),
          forbidden_trees: Sequence[str] = (), use_cache: bool = True,
          interrupted: Callable[[], bool] | None = None) -> ProcessIsolationPosture:
    """Verify, inside an actual sandbox built with the exact flags, that the view holds.

    The probe builds a synthetic view in a private temporary directory (never
    the workspace), runs the guard and a fixed check in a fresh unshared
    network and then joined to a probe agent network (#1130), and requires:
    exactly the expected interfaces up, a host abstract Unix socket
    unreachable, no nested user namespaces, a bwrap init as pid 1, CapEff/CapBnd
    0 (guard), writable READ_WRITE, read-only READ_ONLY, unopenable DENIED, a
    non-creatable level and no hidden host path. With pasta usable, the joined
    run has internet and must also find cloud metadata and this host's own
    addresses refused at once (prohibit routes); if that run fails on its
    internet side, the posture has no internet and a typed
    ``agent_egress_unavailable`` reason (never the host network). No packet
    leaves the host. ``interrupted`` (a fence or shutdown) ends a probe
    network's wait for pasta's interface: the probe then reports
    ``probe_failed`` and caches nothing.
    """
    if sys.platform == "darwin":
        # #1129: the Seatbelt adapter, behind the same posture contract.
        return _seatbelt.probe(runtime, hidden_paths=hidden_paths, forbidden_ancestors=forbidden_ancestors,
                               forbidden_trees=forbidden_trees, use_cache=use_cache)
    container = in_container()
    if sys.platform != "linux":
        return _unavailable("platform_unsupported", in_container=container)
    if container and container_apparmor_blocks(apparmor_label()):
        # docker-default and other container profiles deny every mount (#1135).
        return _unavailable("container_apparmor_profile_missing", in_container=True)
    if runtime_root_problem(runtime.read_only_paths, forbidden_ancestors=forbidden_ancestors,
                            forbidden_trees=forbidden_trees):
        return _unavailable("runtime_root_unsafe", in_container=container)
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return _unavailable("bwrap_missing", in_container=container)
    bwrap_path = str(Path(bwrap).resolve())
    if not set(REQUIRED_BWRAP_FLAGS) <= bwrap_flags(bwrap_path):
        return _unavailable("bwrap_unsupported", in_container=container)
    if not openat2_available():
        return _unavailable("openat2_unavailable", in_container=container)
    missing = missing_python_functions()
    if missing:
        return _unavailable("python_build_unsupported:" + ",".join(missing), in_container=container)
    hidden = sorted(str(Path(os.path.normpath(path))) for path in hidden_paths)
    egress = egress_dependencies()
    key = (_file_sha256(Path(bwrap_path)), runtime.identity, str(runtime.interpreter), tuple(hidden), container,
           egress)
    if use_cache:
        with _cache_lock:
            if key in _cache:
                return _cache[key]
    candidate = ProcessIsolationPosture("isolated", bwrap_path=bwrap_path, bwrap_sha256=key[0],
                                        runtime_roots=runtime.roots_text, in_container=container)
    if isinstance(egress, str):
        candidate = ProcessIsolationPosture(**{**candidate.__dict__, "egress_reason": egress})
    else:
        candidate = ProcessIsolationPosture(**{**candidate.__dict__, "egress": "pasta", "pasta_path": egress[0],
                                               "pasta_sha256": egress[1], "ip_path": egress[2],
                                               "ip_sha256": egress[3]})
    observed = []
    # A host listener on an abstract Unix socket stands in for X11 and D-Bus:
    # neither network may reach it.
    abstract_name = f"\0seraph-probe-{uuid.uuid4().hex}"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(abstract_name)
        listener.listen(1)
        result = _run_probe(candidate, runtime, hidden, network="none", abstract=abstract_name)
        if isinstance(result, str):
            return _unavailable(_container_reason(result, container), in_container=container)
        observed.append(result)
        result = _run_probe(candidate, runtime, hidden, network="joined", abstract=abstract_name,
                            interrupted=interrupted)
        if result == _PROBE_INTERRUPTED:
            return _unavailable("probe_failed", in_container=container)
        if candidate.egress == "pasta" and not _probe_matches(result, candidate):
            # The internet side failed (pasta, its interface or the blocked
            # routes): no internet, a typed reason, and the private network
            # is probed again on its own. Never the host network.
            reason = result.egress if isinstance(result, _EgressFailed) else "probe_failed"
            candidate = ProcessIsolationPosture(**{**candidate.__dict__, "egress": "none", "egress_reason": reason,
                                                   "pasta_path": None, "pasta_sha256": None, "ip_path": None,
                                                   "ip_sha256": None})
            result = _run_probe(candidate, runtime, hidden, network="joined", abstract=abstract_name)
        if isinstance(result, _EgressFailed):
            result = "agent_network_unavailable"
        if isinstance(result, str):
            return _unavailable(_container_reason(result, container), in_container=container)
        observed.append(result)
    finally:
        listener.close()
    if not all(_probe_matches(result, candidate, joined=index == 1) for index, result in enumerate(observed)):
        return _unavailable("probe_mismatch", in_container=container)
    posture = ProcessIsolationPosture(**{**candidate.__dict__, "probe_sha256": _digest(
        {"source": PROBE_SOURCE, "guard": GUARD_SOURCE, "anchor": ANCHOR_SOURCE, "flags": REQUIRED_BWRAP_FLAGS,
         "pasta_flags": REQUIRED_PASTA_FLAGS, "blocked": BLOCKED_RANGES, "observed": observed})})
    if use_cache:
        with _cache_lock:
            _cache[key] = posture
    return posture


@dataclass(frozen=True)
class _EgressFailed:
    """The joined probe run's agent network failed on its internet side only."""

    egress: str


def _probe_matches(result: object, candidate: ProcessIsolationPosture, *, joined: bool = True) -> bool:
    if not isinstance(result, dict):
        return False
    egress = candidate.egress if joined else "none"
    expected = {"visible": [], "nested_userns": "denied", "pid1": "bwrap", "rw": "ok", "ro": errno.EROFS,
                "denied": errno.EACCES, "level": errno.EROFS, "host_abstract_socket": "ECONNREFUSED",
                "interfaces_up": interfaces_up(egress), "blocked": ["EACCES"] if egress == "pasta" else [],
                "ipv6": "refused" if egress == "pasta" else "skipped",
                "ipv6_state": "off" if egress == "pasta" else "skipped"}
    return all(result.get(name) == value for name, value in expected.items())


_PROBE_INTERRUPTED = "probe_interrupted"


def _run_probe(candidate: ProcessIsolationPosture, runtime: IsolationRuntime, hidden: Sequence[str], *,
               network: Literal["none", "joined"], abstract: str,
               interrupted: Callable[[], bool] | None = None) -> dict | str | _EgressFailed:
    """One probe run; ``joined`` runs inside a probe agent network, stopped before returning."""
    agent_network: AgentNetwork | None = None
    bootstrap: list[str] = []
    blocked_addresses: list[str] = []
    if network == "joined":
        try:
            agent_network = AgentNetwork.create(candidate, runtime, scope="probe", interrupted=interrupted)
        except AgentNetworkInterrupted:
            return _PROBE_INTERRUPTED
        except AgentNetworkFailed as exc:
            return _EgressFailed(exc.egress) if exc.egress else "agent_network_unavailable"
        bootstrap = [sys.executable, "-I", "-S", "-B", str(_BOOTSTRAP), *join_bootstrap_args(agent_network),
                     *_PROBE_CEILINGS, "--"]
        if agent_network.egress == "pasta":
            # Cloud metadata and this host's own addresses: refused at once.
            blocked_addresses = ["169.254.169.254", *(str(ipaddress.IPv4Network(block).network_address)
                                                      for block in agent_network.host_blocks)]
    try:
        result = _run_probe_launch(candidate, runtime, hidden, network=network, abstract=abstract,
                                   bootstrap=bootstrap, pass_fds=() if agent_network is None else (
                                       agent_network.userns_fd, agent_network.netns_fd),
                                   netns_inode=None if agent_network is None else agent_network.netns_inode,
                                   blocked=blocked_addresses)
    finally:
        if agent_network is not None and agent_network.stop() != "stopped":
            result = "agent_network_unavailable"
    if network == "joined" and isinstance(result, str) and result != "probe_mismatch":
        # The unshared run passed, so a failure here is the join itself.
        return "agent_network_unavailable"
    return result


def _run_probe_launch(candidate: ProcessIsolationPosture, runtime: IsolationRuntime, hidden: Sequence[str], *,
                      network: Literal["none", "joined"], abstract: str, bootstrap: Sequence[str],
                      pass_fds: Sequence[int], netns_inode: int | None, blocked: Sequence[str] = ()) -> dict | str:
    with tempfile.TemporaryDirectory(prefix="seraph-process-probe-") as scratch:
        root = Path(scratch).resolve() / "view"
        (root / "rw").mkdir(parents=True)
        (root / "ro.txt").write_text("ro\n")
        (root / "denied.txt").write_text("denied\n")
        protected = [("ro.txt", READ_ONLY), ("denied.txt", DENIED), ("absent.json", DENIED)]
        accesses = dict(protected)
        try:
            view = build_workspace_view(root, protected, lambda logical: accesses.get(logical, READ_WRITE))
        except ProcessIsolationBlocked:
            return "probe_failed"
        checks = {"hidden": list(hidden), "rw": str(root / "rw" / "probe.txt"), "ro": str(root / "ro.txt"),
                  "denied": str(root / "denied.txt"), "level": str(root / "created.txt"), "abstract": abstract,
                  "blocked": list(blocked), "ipv6_interface": PASTA_INTERFACE if blocked else ""}
        try:
            launch = sandbox_launch([str(runtime.interpreter), "-I", "-S", "-c", PROBE_SOURCE, json.dumps(checks)],
                                    posture=candidate, runtime=runtime, view=view, cwd=root, network=network,
                                    bootstrap=bootstrap)
            if netns_inode is not None:
                launch.argv = bind_guard_network(launch.argv, netns_inode)
        except (OSError, ValueError):
            view.close()
            return "probe_failed"
        try:
            process = subprocess.Popen(launch.argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, pass_fds=[*launch.pass_fds, *pass_fds],
                                       close_fds=True,
                                       env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, start_new_session=True)
        except OSError:
            launch.close()
            return "probe_failed"
        launch.close_child_fds()
        try:
            # The probe is a fixed program: it ends on its own, or its
            # launch ends with EOF on the status pipe (no deadline).
            started = await_startup(process, launch.status_read_fd)
            stdout, stderr = process.communicate()
        finally:
            launch.close()
        if started is not None:
            if started.startswith(("workspace_view_mismatch", "agent_network_mismatch")):
                return "probe_mismatch"
            return classify_startup_failure(stderr.decode(errors="replace"))
        if process.returncode != 0:
            return "probe_failed"
        try:
            return json.loads(stdout.decode())
        except (UnicodeDecodeError, ValueError):
            return "probe_failed"


def clear_probe_cache() -> None:
    with _cache_lock:
        _cache.clear()
    _help_cache.clear()
    _seatbelt.clear_probe_cache()


def host_probe_inputs(workspace_dir: str | os.PathLike) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """(hidden home secrets, forbidden ancestors, forbidden trees) for this host."""
    ancestors, trees = host_forbidden_roots(workspace_dir)
    return host_secret_paths(None), ancestors, trees


def host_report(posture: ProcessIsolationPosture) -> dict:
    """A JSON-safe description of the host's sandbox posture; reports, never blocks.

    For readers that must not refuse anything themselves (runtime status, the
    native-mode preflight, #1138): ``available`` is whether agent
    command tools can run here, and an unavailable host names its typed code
    and remedy (``platform_unsupported`` on Windows).
    """
    payload = {"available": posture.isolated, "status": "ready", "variant": posture.variant,
               "platform": sys.platform, "in_container": posture.in_container,
               "isolation": _seatbelt.CLAIM if posture.seatbelt or (
                   not posture.isolated and sys.platform == "darwin") else "bwrap_userns_workspace_view"}
    if not posture.isolated:
        reason = posture.reason or "probe_failed"
        code = f"{BLOCKED_PREFIX}:{reason}"
        payload.update({"status": code, "reason": reason, "code": code,
                        "remedy": _REMEDIES.get(reason.split(":", 1)[0], "")})
    # #1130 (ADR-039): one private network per session; internet through
    # pasta, or off with a typed reason and remedy.
    network = {"status": payload["status"], "scope": "per_session", "egress": posture.egress,
               "egress_note": posture.internet_note}
    if posture.seatbelt or (not posture.isolated and sys.platform == "darwin"):
        # #1129: no IP network on macOS; unforwarded start_process stays refused,
        # while governed loopback forwarding bridges 127.0.0.1 <-> private Unix socket (#1684).
        network.update({"egress_reason": "seatbelt_no_ip_network", "loopback": "none",
                        "background_processes": "process_isolation_unavailable:macos_listeners_not_supported",
                        "forwarded_loopback_listener": "unix_socket_forwarder",
                        "egress_note": SEATBELT_INTERNET_NOTE})
        payload["agent_network"] = network
        return payload
    if posture.egress != "pasta":
        egress_reason = posture.egress_reason or "not_probed"
        network.update({"egress_reason": egress_reason, "egress_code": f"{EGRESS_PREFIX}:{egress_reason}",
                        "egress_remedy": EGRESS_REASONS.get(egress_reason, EGRESS_REASONS["not_probed"])[1]})
    if not posture.allowlist.empty:
        # #1130 slice 3: the operator allow-list in effect (present only when there is one).
        network.update({"allowlist": posture.allowlist.canonical(), "allowlist_note": posture.allowlist_note})
    payload["agent_network"] = network
    return payload


def approval_lines(tool: Literal["run_command", "start_process"], view_counts: Mapping[str, int] | None = None, *,
                   session_scoped: bool = True, internet_note: str | None = None,
                   allowlist_note: str | None = None, seatbelt: bool = False,
                   forwarded_loopback: bool = False) -> list[str]:
    """Operator-visible approval text for a sandboxed process launch.

    Both tools join the same agent network (#1130), so they get the same
    network lines (``internet_note`` is the posture's internet line, and
    ``allowlist_note`` names every operator allow-list entry in effect);
    ``start_process`` adds that its servers are not reachable from the
    operator's browser.
    """
    counts = view_counts or {}
    if seatbelt:
        # #1129: the macOS Seatbelt adapter (run_command, or start_process with governed forwarder).
        lines = ["Runs in an OS sandbox (macOS Seatbelt).",
                 ("Runtime-owned workspace state is unreadable"
                  + (f" ({counts['denied']})" if "denied" in counts else "")
                  + " or read-only" + (f" ({counts['read_only']})" if "read_only" in counts else "") + "."),
                 READ_ONLY_LEVEL_NOTE, SEATBELT_NOT_VISIBLE_NOTE,
                 SEATBELT_NETWORK_NOTE, SEATBELT_INTERNET_NOTE, SEATBELT_MEMORY_NOTE]
        if forwarded_loopback:
            lines.append(SEATBELT_FORWARDED_LISTENER_NOTE)
        return lines
    lines = ["Runs in an OS sandbox (bubblewrap, all capabilities dropped).",
             ("Runtime-owned workspace state is unreadable"
              + (f" ({counts['denied']})" if "denied" in counts else "")
              + " or read-only" + (f" ({counts['read_only']})" if "read_only" in counts else "") + "."),
             READ_ONLY_LEVEL_NOTE, NOT_VISIBLE_NOTE, STALE_INODE_NOTE]
    lines.append(SESSION_NETWORK_NOTE if session_scoped else UNSCOPED_NETWORK_NOTE)
    lines.append(internet_note or internet_off_note(None))
    if allowlist_note:
        lines.append(allowlist_note)
    if tool == "start_process":
        lines.append(BROWSER_NOTE)
    return lines


# -------------------------------------------- macOS document RSS watchdog

MACOS_SEATBELT_RSS_WATCHDOG = "macos_seatbelt_rss_watchdog"
DOCUMENT_MEMORY_LIMIT_EXCEEDED = "document_memory_limit_exceeded"
DOCUMENT_WALL_CLOCK_EXCEEDED = "document_wall_clock_exceeded"
DOCUMENT_MEMORY_LIMIT_UNSUPPORTED = "document_memory_limit_unsupported"
DEFAULT_DOCUMENT_MAX_RSS_BYTES = 512 * 1024 * 1024
DEFAULT_DOCUMENT_WALL_SECONDS = 30.0
_DOCUMENT_SAFE_READ_SUBPATHS = (
    "/usr/bin", "/usr/lib", "/usr/libexec", "/usr/sbin", "/usr/share",
    "/System", "/bin", "/sbin", "/private/etc",
)
DEFAULT_DOCUMENT_SEATBELT_PROFILE = (
    "(version 1)"
    "(deny default)"
    "(deny network*)"
    "(deny process-fork)"
    "(allow process-exec "
    + " ".join(f'(subpath "{path}")' for path in _DOCUMENT_SAFE_READ_SUBPATHS)
    + ")"
    "(allow file-read* "
    + " ".join(f'(subpath "{path}")' for path in _DOCUMENT_SAFE_READ_SUBPATHS)
    + ' (literal "/dev/null") (literal "/dev/zero") (literal "/dev/random")'
    ' (literal "/dev/urandom") (literal "/dev/stdin") (literal "/dev/stdout")'
    ' (literal "/dev/stderr") (subpath "/dev/fd"))'
    '(allow file-write-data (literal "/dev/null") (literal "/dev/zero")'
    ' (literal "/dev/stdout") (literal "/dev/stderr") (subpath "/dev/fd"))'
)
_PROC_PIDTASKINFO = 4
_PROC_TASKINFO_SIZE = 96
_PTI_RESIDENT_SIZE_OFFSET = 8
_WATCHDOG_WAIT_TIMEOUT_SECONDS = 5.0
_WATCHDOG_THREAD_JOIN_SECONDS = 1.0


class DocumentSandboxVariant(StrEnum):
    """Truthful isolation mechanism enforced for a document worker launch."""

    RLIMIT_AS_SECCOMP = "rlimit_as_seccomp"
    MACOS_SEATBELT_RSS_WATCHDOG = MACOS_SEATBELT_RSS_WATCHDOG
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class DocumentSandboxPosture:
    """Declared document worker isolation posture (never overclaims RLIMIT_AS)."""

    isolation_variant: DocumentSandboxVariant
    mechanism: str
    memory_limit_bytes: int
    wall_clock_seconds: float
    network_denied: bool
    rlimit_as_enforced: bool
    sandbox_exec_path: str | None = None
    reason: str | None = None

    @property
    def available(self) -> bool:
        return self.isolation_variant != DocumentSandboxVariant.UNAVAILABLE

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "isolation_variant": self.isolation_variant.value,
            "mechanism": self.mechanism,
            "memory_limit_bytes": self.memory_limit_bytes,
            "wall_clock_seconds": self.wall_clock_seconds,
            "network_denied": self.network_denied,
            "rlimit_as_enforced": self.rlimit_as_enforced,
        }
        if self.sandbox_exec_path is not None:
            payload["sandbox_exec_path"] = self.sandbox_exec_path
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class MacosRssWatchdogResult:
    """Outcome of executing a document worker under Seatbelt + RSS watchdog."""

    returncode: int | None
    stdout: bytes
    stderr: bytes
    peak_rss_bytes: int | None
    killed_reason: str | None
    isolation_variant: DocumentSandboxVariant
    rlimit_as_enforced: bool
    wall_elapsed_seconds: float
    sandbox_exec_path: str

    def posture_dict(self) -> dict[str, object]:
        return {
            "isolation_variant": self.isolation_variant.value,
            "rlimit_as_enforced": self.rlimit_as_enforced,
            "network_denied": True,
            "peak_rss_bytes": self.peak_rss_bytes,
            "killed_reason": self.killed_reason,
            "wall_elapsed_seconds": self.wall_elapsed_seconds,
        }


_DOCUMENT_SANDBOX_EXEC_PATH: str = _seatbelt.SANDBOX_EXEC
_MAX_DOCUMENT_SEATBELT_PROFILE_BYTES = 16384
_MAX_DOCUMENT_SEATBELT_SEXP_DEPTH = 4
_DOCUMENT_ASCII_WHITESPACE = frozenset((" ", "\t", "\n", "\r"))
_DOCUMENT_ATOM_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789*-")
_ALLOWED_DOCUMENT_DENY_OPS = frozenset({
    "default",
    "network*",
    "network",
    "process-fork",
})
_ALLOWED_DOCUMENT_SEATBELT_ALLOW_OPS = frozenset({
    "process-exec",
    "file-read*",
    "file-read-data",
    "file-read-metadata",
    "file-write-data",
})
_DOCUMENT_SAFE_READ_DEV_LITERALS = frozenset({
    "/dev/null",
    "/dev/zero",
    "/dev/random",
    "/dev/urandom",
    "/dev/stdin",
    "/dev/stdout",
    "/dev/stderr",
})
_ALLOWED_DOCUMENT_WRITE_DEV_LITERALS = frozenset({
    "/dev/null",
    "/dev/zero",
    "/dev/stdout",
    "/dev/stderr",
})


def _resolve_document_sandbox_exec_path() -> str | None:
    """Return the pinned non-symlink executable path for ``sandbox-exec``, else ``None``."""
    candidate = _DOCUMENT_SANDBOX_EXEC_PATH
    if (
        not isinstance(candidate, str)
        or not candidate
        or "\x00" in candidate
        or not os.path.isabs(candidate)
    ):
        return None
    try:
        st = os.lstat(candidate)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not os.access(candidate, os.X_OK):
        return None
    return candidate


def _is_under_safe_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def _validate_document_target_path(target_path: str) -> str:
    if (
        not target_path
        or not target_path.startswith("/")
        or target_path == "/"
        or any(ch.isspace() for ch in target_path)
        or ".." in target_path.split("/")
        or posixpath.normpath(target_path) != target_path
    ):
        raise ValueError(f"seatbelt target path rejected: {target_path!r}")
    return target_path


def _tokenize_seatbelt_sexp(profile: str) -> list[tuple[str, bool] | str]:
    tokens: list[tuple[str, bool] | str] = []
    idx = 0
    length = len(profile)
    while idx < length:
        ch = profile[idx]
        if ch in _DOCUMENT_ASCII_WHITESPACE:
            idx += 1
            continue
        code = ord(ch)
        if code < 0x20 or code > 0x7E:
            raise ValueError("seatbelt profile must contain printable ASCII only")
        if ch in ("(", ")"):
            tokens.append(ch)
            idx += 1
            continue
        if ch == '"':
            idx += 1
            start = idx
            closed = False
            while idx < length:
                cur = profile[idx]
                cur_code = ord(cur)
                if cur == "\\":
                    raise ValueError("seatbelt profile string must not contain backslash escapes")
                if cur == '"':
                    closed = True
                    break
                if cur_code < 0x20 or cur_code > 0x7E:
                    raise ValueError("seatbelt profile string must contain printable ASCII only")
                idx += 1
            if not closed:
                raise ValueError("seatbelt profile contains unclosed string literal")
            tokens.append((profile[start:idx], True))
            idx += 1
            continue
        start = idx
        while (
            idx < length
            and profile[idx] not in _DOCUMENT_ASCII_WHITESPACE
            and profile[idx] not in ("(", ")")
        ):
            atom_ch = profile[idx]
            if atom_ch not in _DOCUMENT_ATOM_CHARS:
                raise ValueError(f"seatbelt profile atom contains rejected character: {atom_ch!r}")
            idx += 1
        atom = profile[start:idx]
        if not atom:
            raise ValueError("seatbelt profile contains empty atom")
        tokens.append((atom, False))
    return tokens


def _parse_seatbelt_sexp(profile: str) -> list[list[object]]:
    tokens = _tokenize_seatbelt_sexp(profile)
    forms: list[list[object]] = []
    stack: list[list[object]] = []
    for tok in tokens:
        if tok == "(":
            if len(stack) >= _MAX_DOCUMENT_SEATBELT_SEXP_DEPTH:
                raise ValueError("seatbelt profile exceeds maximum nesting depth")
            stack.append([])
        elif tok == ")":
            if not stack:
                raise ValueError("seatbelt profile contains unexpected ')'")
            finished = stack.pop()
            if stack:
                stack[-1].append(finished)
            else:
                forms.append(finished)
        else:
            if not stack:
                raise ValueError("seatbelt profile contains trailing non-list token")
            stack[-1].append(tok)
    if stack:
        raise ValueError("seatbelt profile contains unclosed '('")
    return forms


def _render_canonical_sexp(forms: list[list[object]]) -> str:
    def _emit(node: object) -> str:
        if isinstance(node, list):
            return "(" + " ".join(_emit(item) for item in node) + ")"
        if isinstance(node, tuple) and len(node) == 2 and isinstance(node[0], str) and isinstance(node[1], bool):
            text, is_string = node
            return f'"{text}"' if is_string else text
        raise ValueError(f"invalid seatbelt AST node: {node!r}")

    return "".join(_emit(form) for form in forms)


def _validate_document_seatbelt_profile(profile: str) -> str:
    """Strictly parse a Seatbelt SBPL profile against a closed allowlist and emit canonical SBPL."""
    if not isinstance(profile, str) or not profile.strip() or "\x00" in profile:
        raise ValueError("seatbelt profile must be a non-empty string without NUL bytes")
    if len(profile.encode("utf-8")) > _MAX_DOCUMENT_SEATBELT_PROFILE_BYTES:
        raise ValueError("seatbelt profile exceeds maximum allowed size")
    if ";" in profile:
        raise ValueError("seatbelt profile must not contain comments")
    forms = _parse_seatbelt_sexp(profile)
    if not forms:
        raise ValueError("seatbelt profile must contain at least one form")
    version_form: list[object] = [("version", False), ("1", False)]
    if forms[0] != version_form:
        raise ValueError("seatbelt profile must begin with (version 1)")
    has_deny_default = False
    has_deny_network = False
    has_deny_fork = False
    canonical_forms: list[list[object]] = []
    for index, form in enumerate(forms):
        if not form or not isinstance(form[0], tuple) or form[0][1]:
            raise ValueError("seatbelt profile form must begin with an atom")
        head = form[0][0]
        if head == "import":
            raise ValueError("seatbelt profile must not use (import ...)")
        if head == "version":
            if index != 0 or form != version_form:
                raise ValueError("seatbelt profile must contain only leading (version 1)")
            canonical_forms.append(form)
            continue
        if head == "deny":
            if len(form) != 2 or not isinstance(form[1], tuple) or form[1][1]:
                raise ValueError("seatbelt deny form must be a bare (deny <op>) without nested forms")
            target_op = form[1][0]
            if target_op not in _ALLOWED_DOCUMENT_DENY_OPS:
                raise ValueError(f"seatbelt profile rejects deny operation: {target_op}")
            if target_op == "default":
                has_deny_default = True
            elif target_op in ("network*", "network"):
                has_deny_network = True
            elif target_op == "process-fork":
                has_deny_fork = True
            canonical_forms.append(form)
            continue
        if head == "allow":
            if len(form) < 2 or not isinstance(form[1], tuple) or form[1][1]:
                raise ValueError("seatbelt allow form must specify an operation atom")
            op = form[1][0]
            if op == "default":
                raise ValueError("seatbelt profile must not contain (allow default)")
            if op not in _ALLOWED_DOCUMENT_SEATBELT_ALLOW_OPS:
                raise ValueError(f"seatbelt profile forbids allow operation: {op}")
            if len(form) < 3:
                raise ValueError(f"seatbelt allow {op} must specify explicit path filters")
            for arg in form[2:]:
                if (
                    not isinstance(arg, list)
                    or len(arg) != 2
                    or not isinstance(arg[0], tuple)
                    or arg[0][1]
                    or not isinstance(arg[1], tuple)
                    or not arg[1][1]
                ):
                    raise ValueError(f"seatbelt allow {op} filter must be (literal|subpath \"...\")")
                filter_kind = arg[0][0]
                target_path = _validate_document_target_path(arg[1][0])
                if filter_kind not in ("literal", "subpath"):
                    raise ValueError(f"seatbelt allow {op} filter kind rejected: {filter_kind}")
                if op == "file-write-data":
                    allowed_target = (
                        (filter_kind == "literal" and target_path in _ALLOWED_DOCUMENT_WRITE_DEV_LITERALS)
                        or (filter_kind == "subpath" and target_path == "/dev/fd")
                    )
                elif op == "process-exec":
                    allowed_target = _is_under_safe_prefix(target_path, _DOCUMENT_SAFE_READ_SUBPATHS)
                else:
                    allowed_target = (
                        _is_under_safe_prefix(target_path, _DOCUMENT_SAFE_READ_SUBPATHS)
                        or (filter_kind == "literal" and target_path in _DOCUMENT_SAFE_READ_DEV_LITERALS)
                        or (filter_kind == "subpath" and target_path == "/dev/fd")
                    )
                if not allowed_target:
                    raise ValueError(f"seatbelt allow {op} target rejected: {target_path}")
            canonical_forms.append(form)
            continue
        raise ValueError(f"seatbelt profile forbids top-level directive: {head}")
    if not has_deny_default:
        raise ValueError("seatbelt profile must contain (deny default)")
    if not has_deny_network:
        raise ValueError("seatbelt profile must deny network access")
    if not has_deny_fork:
        raise ValueError("seatbelt profile must contain (deny process-fork)")
    return _render_canonical_sexp(canonical_forms)


def _linux_rlimit_seccomp_available() -> tuple[bool, str | None]:
    """Verify Linux exposes RLIMIT_AS and libseccomp without mutating process limits."""
    if not hasattr(resource, "RLIMIT_AS"):
        return False, "rlimit_as_unavailable"
    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError:
        return False, "libseccomp_unavailable"
    return True, None


def probe_document_sandbox_posture(
    *,
    platform: str | None = None,
    max_rss_bytes: int = DEFAULT_DOCUMENT_MAX_RSS_BYTES,
    wall_clock_seconds: float = DEFAULT_DOCUMENT_WALL_SECONDS,
) -> DocumentSandboxPosture:
    """Report the truthful document sandbox posture for this host, failing closed."""
    if type(max_rss_bytes) is not int or max_rss_bytes <= 0:
        raise ValueError("max_rss_bytes must be a positive integer")
    if not math.isfinite(wall_clock_seconds) or wall_clock_seconds <= 0:
        raise ValueError("wall_clock_seconds must be a finite positive number")
    target_platform = sys.platform if platform is None else platform
    if target_platform == "darwin":
        candidate = _resolve_document_sandbox_exec_path()
        if candidate is None:
            return DocumentSandboxPosture(
                isolation_variant=DocumentSandboxVariant.UNAVAILABLE,
                mechanism="seatbelt",
                memory_limit_bytes=max_rss_bytes,
                wall_clock_seconds=wall_clock_seconds,
                network_denied=False,
                rlimit_as_enforced=False,
                sandbox_exec_path=None,
                reason="sandbox_exec_missing",
            )
        return DocumentSandboxPosture(
            isolation_variant=DocumentSandboxVariant.MACOS_SEATBELT_RSS_WATCHDOG,
            mechanism="seatbelt",
            memory_limit_bytes=max_rss_bytes,
            wall_clock_seconds=wall_clock_seconds,
            network_denied=True,
            rlimit_as_enforced=False,
            sandbox_exec_path=candidate,
        )
    if target_platform == "linux":
        ready, reason = _linux_rlimit_seccomp_available()
        if not ready:
            return DocumentSandboxPosture(
                isolation_variant=DocumentSandboxVariant.UNAVAILABLE,
                mechanism="rlimit_as_seccomp",
                memory_limit_bytes=max_rss_bytes,
                wall_clock_seconds=wall_clock_seconds,
                network_denied=False,
                rlimit_as_enforced=False,
                reason=reason,
            )
        return DocumentSandboxPosture(
            isolation_variant=DocumentSandboxVariant.RLIMIT_AS_SECCOMP,
            mechanism="rlimit_as_seccomp",
            memory_limit_bytes=max_rss_bytes,
            wall_clock_seconds=wall_clock_seconds,
            network_denied=True,
            rlimit_as_enforced=True,
        )
    return DocumentSandboxPosture(
        isolation_variant=DocumentSandboxVariant.UNAVAILABLE,
        mechanism="none",
        memory_limit_bytes=max_rss_bytes,
        wall_clock_seconds=wall_clock_seconds,
        network_denied=False,
        rlimit_as_enforced=False,
        reason="platform_unsupported",
    )


def _darwin_libproc_rss_bytes(pid: int) -> int | None:
    """Read resident bytes on macOS via ``proc_pidinfo(PROC_PIDTASKINFO)`` (no subprocess)."""
    if sys.platform != "darwin" or pid <= 0:
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.proc_pidinfo.restype = ctypes.c_int
        libc.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        buffer = ctypes.create_string_buffer(_PROC_TASKINFO_SIZE)
        copied = libc.proc_pidinfo(pid, _PROC_PIDTASKINFO, 0, buffer, _PROC_TASKINFO_SIZE)
        if copied != _PROC_TASKINFO_SIZE:
            return None
        return int(int.from_bytes(buffer.raw[_PTI_RESIDENT_SIZE_OFFSET:_PTI_RESIDENT_SIZE_OFFSET + 8], sys.byteorder))
    except (OSError, AttributeError, ValueError):
        return None


def read_process_rss_bytes(pid: int) -> int | None:
    """Best-effort live RSS read without spawning subprocesses; ``None`` if unavailable."""
    if pid <= 0:
        return None
    if sys.platform == "darwin":
        return _darwin_libproc_rss_bytes(pid)
    if sys.platform == "linux":
        try:
            fields = Path(f"/proc/{pid}/statm").read_text(encoding="ascii").split()
            if len(fields) >= 2:
                return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError):
            return None
    return None


def _kill_process_group(process: subprocess.Popen) -> None:
    """Send SIGKILL to the launched session process group, falling back to direct kill."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
        return
    except ProcessLookupError:
        return
    except OSError:
        pass
    try:
        process.kill()
    except OSError:
        pass


def _close_stream_quietly(stream) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except OSError:
        pass


def _drain_stream(stream, sink: list[bytes], *, limit: int) -> None:
    if stream is None:
        return
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            remaining = limit - total
            if remaining > 0:
                piece = chunk[:remaining]
                sink.append(piece)
                total += len(piece)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_under_macos_seatbelt_rss_watchdog(
    target: Sequence[str],
    *,
    profile: str | None = None,
    max_rss_bytes: int = DEFAULT_DOCUMENT_MAX_RSS_BYTES,
    wall_clock_seconds: float = DEFAULT_DOCUMENT_WALL_SECONDS,
    input_bytes: bytes = b"",
    env: Mapping[str, str] | None = None,
    poll_interval_seconds: float = 0.02,
    max_output_bytes: int = 16 * 1024 * 1024,
    rss_reader: Callable[[int], int | None] | None = None,
    popen_factory: Callable[..., subprocess.Popen] | None = None,
    clock: object | None = None,
) -> MacosRssWatchdogResult:
    """Execute ``target`` under macOS ``sandbox-exec`` with RSS and wall-clock kill.

    Never falls back to unprotected execution: if not running on darwin or
    pinned ``sandbox-exec`` is missing, symlinked, or not executable, raises
    ``ProcessIsolationBlocked``. Truthfully reports
    ``isolation_variant=macos_seatbelt_rss_watchdog`` and ``rlimit_as_enforced=False``.
    """
    from src.utils.clock import get_clock

    if (
        isinstance(target, (str, bytes))
        or not target
        or any(type(item) is not str or "\x00" in item for item in target)
    ):
        raise ValueError("target argv must be non-empty strings without NUL bytes")
    if target[0].startswith("-"):
        raise ValueError("target executable must not start with '-'")
    if type(max_rss_bytes) is not int or max_rss_bytes <= 0:
        raise ValueError("max_rss_bytes must be a positive integer")
    if not math.isfinite(wall_clock_seconds) or wall_clock_seconds <= 0:
        raise ValueError("wall_clock_seconds must be a finite positive number")
    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be a finite positive number")
    if type(max_output_bytes) is not int or max_output_bytes < 0:
        raise ValueError("max_output_bytes must be a non-negative integer")
    if sys.platform != "darwin":
        raise blocked("macos_seatbelt_requires_darwin")
    posture = probe_document_sandbox_posture(
        platform=sys.platform,
        max_rss_bytes=max_rss_bytes,
        wall_clock_seconds=wall_clock_seconds,
    )
    if not posture.available or posture.sandbox_exec_path is None:
        raise blocked(posture.reason or "sandbox_exec_missing")
    active_profile = _validate_document_seatbelt_profile(
        DEFAULT_DOCUMENT_SEATBELT_PROFILE if profile is None else profile
    )
    active_clock = get_clock() if clock is None else clock
    monotonic = getattr(active_clock, "monotonic")
    reader = read_process_rss_bytes if rss_reader is None else rss_reader
    argv = [posture.sandbox_exec_path, "-p", active_profile, *target]
    started = float(monotonic())
    child_env = {} if env is None else dict(env)
    if popen_factory is None:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            close_fds=True,
            start_new_session=True,
        )
    else:
        process = popen_factory(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
            close_fds=True,
            start_new_session=True,
        )
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_thread = threading.Thread(
        target=_drain_stream,
        args=(process.stdout, stdout_chunks),
        kwargs={"limit": max_output_bytes},
        daemon=True,
    )
    stderr_thread = threading.Thread(
        target=_drain_stream,
        args=(process.stderr, stderr_chunks),
        kwargs={"limit": max_output_bytes},
        daemon=True,
    )
    def _feed_stdin() -> None:
        stdin_stream = process.stdin
        if stdin_stream is None:
            return
        try:
            if input_bytes:
                stdin_stream.write(input_bytes)
                stdin_stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stdin_stream.close()
            except OSError:
                pass

    stdin_thread = threading.Thread(target=_feed_stdin, daemon=True)
    started_threads: list[threading.Thread] = []
    stop_event = threading.Event()
    peak_rss: int | None = None
    killed_reason: str | None = None
    forced_abort = False
    returncode: int | None = None
    try:
        for thread in (stdout_thread, stderr_thread, stdin_thread):
            thread.start()
            started_threads.append(thread)
        while process.poll() is None:
            rss = reader(process.pid)
            if rss is not None and rss >= 0:
                peak_rss = rss if peak_rss is None else max(peak_rss, rss)
                if rss > max_rss_bytes:
                    killed_reason = DOCUMENT_MEMORY_LIMIT_EXCEEDED
                    forced_abort = True
                    _kill_process_group(process)
                    break
            elapsed = float(monotonic()) - started
            if elapsed >= wall_clock_seconds:
                killed_reason = DOCUMENT_WALL_CLOCK_EXCEEDED
                forced_abort = True
                _kill_process_group(process)
                break
            stop_event.wait(poll_interval_seconds)
    except BaseException:
        forced_abort = True
        raise
    finally:
        if process.poll() is None:
            forced_abort = True
            _kill_process_group(process)
        if forced_abort:
            _close_stream_quietly(process.stdin)
            _close_stream_quietly(process.stdout)
            _close_stream_quietly(process.stderr)
        try:
            returncode = process.wait(timeout=_WATCHDOG_WAIT_TIMEOUT_SECONDS)
        except TypeError:
            returncode = process.wait()
        except subprocess.TimeoutExpired:
            _kill_process_group(process)
            returncode = process.poll()
        for thread in started_threads:
            if thread.is_alive():
                thread.join(timeout=_WATCHDOG_THREAD_JOIN_SECONDS)
    elapsed_total = max(0.0, float(monotonic()) - started)
    return MacosRssWatchdogResult(
        returncode=returncode,
        stdout=b"".join(stdout_chunks),
        stderr=b"".join(stderr_chunks),
        peak_rss_bytes=peak_rss,
        killed_reason=killed_reason,
        isolation_variant=DocumentSandboxVariant.MACOS_SEATBELT_RSS_WATCHDOG,
        rlimit_as_enforced=False,
        wall_elapsed_seconds=elapsed_total,
        sandbox_exec_path=posture.sandbox_exec_path,
    )
