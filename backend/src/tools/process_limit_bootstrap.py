"""Fixed process-profile limits in an isolated, already-executed child.

No backend imports, shell, extra process, or Python callback between fork and
exec. The target replaces this interpreter and retains its PID/session/group.
"""

import os
import signal
import sys


def apply_process_limits(ceilings):
    import resource

    for name, requested in zip(
        ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_NPROC", "RLIMIT_FSIZE"), ceilings
    ):
        if name == "RLIMIT_AS" and sys.platform == "darwin":
            # macOS refuses any finite address-space limit (#1129): agent
            # commands there have no memory ceiling, which the approval and
            # the Current App Guide state.
            continue
        try:
            limit = getattr(resource, name)
            current_soft, current_hard = resource.getrlimit(limit)
            if name == "RLIMIT_NPROC":
                # Preserve the existing host-aware policy: finite soft limits
                # stay at least as high; unlimited hosts use the fixed fallback.
                requested = max(requested, current_soft) if current_soft != resource.RLIM_INFINITY else 1024
            hard = current_hard if current_hard != resource.RLIM_INFINITY else requested
            resource.setrlimit(limit, (min(requested, hard), hard))
        except (AttributeError, OSError, ValueError):
            # Keep the existing best-effort policy without leaking exception
            # text, target arguments, environment, or filesystem paths.
            print("process_resource_limit_unavailable:" + name, file=sys.stderr)


def set_parent_death_signal(expected_parent):
    """PR_SET_PDEATHSIG(SIGKILL); False when unavailable or the parent already exited."""
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            return False
    except (AttributeError, OSError):
        return False
    # The parent may have died before prctl: then this process was reparented.
    return os.getppid() == expected_parent


def join_network(userns_fd, netns_fd):
    """setns into the agent network's owning user namespace, then its network namespace; close both fds."""
    try:
        os.setns(userns_fd, os.CLONE_NEWUSER)
        os.setns(netns_fd, os.CLONE_NEWNET)
    finally:
        for fd in (userns_fd, netns_fd):
            try:
                os.close(fd)
            except OSError:
                pass


CAP_NET_ADMIN = 12
_RTMGRP_LINK, _RTMGRP_IPV4_IFADDR, _RTMGRP_IPV4_ROUTE = 0x1, 0x10, 0x40


def interface_ready(name):
    """Whether ``name`` is up and carries this namespace's IPv4 default route (pasta configured it)."""
    import fcntl
    import socket
    import struct

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        request = struct.pack("16sH", name.encode()[:15], 0)
        if not struct.unpack("16sH", fcntl.ioctl(probe, 0x8913, request))[1] & 1:  # SIOCGIFFLAGS, IFF_UP
            return False
    except OSError:  # ENODEV: pasta has not created it yet
        return False
    finally:
        probe.close()
    with open("/proc/thread-self/net/route") as handle:
        return any(fields[:2] == [name, "00000000"] for fields in (line.split() for line in handle))


def wait_for_interface(name):
    """Block on rtnetlink link, address and route events until ``name`` is ready; no clock.

    The socket subscribes before the first check, so an event between the
    check and the wait is never lost.
    """
    import socket

    events = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, 0)  # NETLINK_ROUTE
    try:
        events.bind((0, _RTMGRP_LINK | _RTMGRP_IPV4_IFADDR | _RTMGRP_IPV4_ROUTE))
        while not interface_ready(name):
            try:
                events.recv(65536)
            except OSError:  # ENOBUFS: events were dropped; the state is re-read
                pass
    finally:
        events.close()


def disable_ipv6(interface):
    """IPv6 off for new interfaces and for pasta's (#1130: internet is IPv4 only); lo keeps ::1.

    These are this namespace's own sysctls (``/proc/sys/net`` follows the
    caller's network namespace); a kernel without IPv6 has none to write.
    """
    for name in ("default", interface):
        path = "/proc/sys/net/ipv6/conf/%s/disable_ipv6" % name
        if os.path.exists("/proc/sys/net/ipv6"):
            with open(path, "w") as handle:
                handle.write("1\n")


def keep_only_net_admin():
    """Keep exactly CAP_NET_ADMIN across exec, as an ambient capability (the joined user namespace's).

    Inheritable gets CAP_NET_ADMIN alone, every other capability leaves the
    bounding set, and CAP_NET_ADMIN is raised in the ambient set, so the
    exec'd ``ip`` holds that one capability in the agent network's user
    namespace and nothing else, whatever its uid there.
    """
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)

    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

    class Data(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]

    header = Header(0x20080522, 0)  # _LINUX_CAPABILITY_VERSION_3
    data = (Data * 2)()
    if libc.capget(ctypes.byref(header), data) != 0:
        raise OSError(ctypes.get_errno(), "capget")
    data[0].inheritable, data[1].inheritable = 1 << CAP_NET_ADMIN, 0
    if libc.capset(ctypes.byref(header), data) != 0:
        raise OSError(ctypes.get_errno(), "capset")
    with open("/proc/sys/kernel/cap_last_cap") as handle:
        last = int(handle.read())
    for capability in range(last + 1):
        if capability != CAP_NET_ADMIN and libc.prctl(24, capability, 0, 0, 0) != 0:  # PR_CAPBSET_DROP
            raise OSError(ctypes.get_errno(), "PR_CAPBSET_DROP")
    if libc.prctl(47, 2, CAP_NET_ADMIN, 0, 0) != 0:  # PR_CAP_AMBIENT, PR_CAP_AMBIENT_RAISE
        raise OSError(ctypes.get_errno(), "PR_CAP_AMBIENT_RAISE")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # The process sandbox (#1103) execs bubblewrap here.  Its monitor must
    # survive a group SIGTERM so the target can stop gracefully; the
    # in-sandbox guard restores SIGTERM to the default before exec.
    sandbox_monitor = bool(argv) and argv[0] == "--sandbox-monitor"
    if sandbox_monitor:
        argv = argv[1:]
    # The agent network anchor (#1130, ADR-039): SIGKILL when the launching
    # thread exits, set before exec (it survives exec of a non-setuid
    # binary), and refuse if that parent is already gone.
    if argv[:1] == ["--parent-death-signal"]:
        try:
            expected_parent = int(argv[1])
        except (IndexError, ValueError):
            print("process_limit_bootstrap_invalid", file=sys.stderr)
            return 125
        argv = argv[2:]
        if not set_parent_death_signal(expected_parent):
            print("process_parent_death_signal_unavailable", file=sys.stderr)
            return 125
    # pasta (#1130 slice 2): its stderr file is bounded by RLIMIT_FSIZE; a
    # write past it must fail with EFBIG, never kill pasta with SIGXFSZ.
    ignore_sigxfsz = argv[:1] == ["--ignore-sigxfsz"]
    if ignore_sigxfsz:
        argv = argv[1:]
    # The agent network (#1130, ADR-039): enter the anchor's user and network
    # namespaces through the fds Seraph holds, before bubblewrap is exec'd.
    # This process is fresh and single-threaded, so setns is safe here.
    joined = argv[:1] == ["--join-netns"]
    if joined:
        try:
            userns_fd, netns_fd = int(argv[1]), int(argv[2])
            if userns_fd <= 2 or netns_fd <= 2 or userns_fd == netns_fd:
                raise ValueError
        except (IndexError, ValueError):
            print("process_limit_bootstrap_invalid", file=sys.stderr)
            return 125
        argv = argv[3:]
        try:
            join_network(userns_fd, netns_fd)
        except (OSError, AttributeError):  # AttributeError: no os.setns (not Linux)
            # Never continue in the backend's network: the launch fails here.
            print("process_network_join_failed", file=sys.stderr)
            return 125
    # The agent network's setup helper (#1130 slice 2), only once joined:
    # wait for pasta's interface (netlink events, no clock), report it on
    # stdout, keep only CAP_NET_ADMIN, then exec the fixed ``ip -batch -``.
    if argv[:1] == ["--network-setup"]:
        if not joined or len(argv) < 2:
            print("process_limit_bootstrap_invalid", file=sys.stderr)
            return 125
        interface, argv = argv[1], argv[2:]
        try:
            if interface != "-":
                wait_for_interface(interface)
                disable_ipv6(interface)
                sys.stdout.write("link_ready\n")
                sys.stdout.flush()
            keep_only_net_admin()
        except (OSError, ValueError, AttributeError):
            print("process_network_setup_failed", file=sys.stderr)
            return 125
    try:
        if len(argv) < 6 or argv[4] != "--" or not argv[5]:
            raise ValueError
        ceilings = tuple(int(value) for value in argv[:4])
        if any(value <= 0 for value in ceilings):
            raise ValueError
    except (TypeError, ValueError):
        print("process_limit_bootstrap_invalid", file=sys.stderr)
        return 125
    apply_process_limits(ceilings)
    # Python ignores these on startup; restore Popen's original
    # restore_signals=True behavior before replacing Python with the target.
    for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    if sandbox_monitor:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if ignore_sigxfsz and hasattr(signal, "SIGXFSZ"):
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # an ignored disposition survives exec
    try:
        os.execvpe(argv[5], argv[5:], os.environ)
    except OSError:
        print("process_target_exec_unavailable", file=sys.stderr)
        return 127


if __name__ == "__main__":
    sys.exit(main())
