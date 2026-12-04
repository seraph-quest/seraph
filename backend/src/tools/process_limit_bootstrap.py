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
    # The agent network (#1130, ADR-039): enter the anchor's user and network
    # namespaces through the fds Seraph holds, before bubblewrap is exec'd.
    # This process is fresh and single-threaded, so setns is safe here.
    if argv[:1] == ["--join-netns"]:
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
    try:
        os.execvpe(argv[5], argv[5:], os.environ)
    except OSError:
        print("process_target_exec_unavailable", file=sys.stderr)
        return 127


if __name__ == "__main__":
    sys.exit(main())
