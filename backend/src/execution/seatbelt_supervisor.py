"""macOS process helpers and the Seatbelt launch supervisor (#1129).

Standard library only: this file runs as the launch's leader with
``python -I -S -B`` (no backend imports), and the backend imports the same
helpers.

Seatbelt has no pid namespace, so a sandboxed command that double-forks and
calls ``setsid`` leaves its process group. Every launch's profile therefore
allows ``file-read-metadata`` on one private *token* file and on nothing
else of the token's directory (its *canary* sibling stays hidden). A process
is a member of that launch exactly when ``sandbox_check`` says it is
sandboxed, may stat the token and may not stat the canary. The sandbox is
inherited across fork, exec and ``setsid`` and cannot be replaced from
inside, so this finds every descendant however it detached. (The private
responsibility relation is not used: a sandboxed process can spawn a child
that disclaims it.)

The supervisor (``main``) is the launch's leader. It is not sandboxed, so a
sandboxed process cannot signal it. It starts ``sandbox-exec`` as its child,
and when that child exits, or the backend that started it exits, it kills
every member of the launch before it exits itself, as the end of a bwrap pid
namespace does on Linux. A supervisor killed with SIGKILL cannot clean up; the
backend then runs ``kill_members`` itself.
"""

import ctypes
import errno
import json
import os
import select
import signal
import struct
import sys

SANDBOX_FILTER_NONE = 0
SANDBOX_FILTER_PATH = 1
SANDBOX_CHECK_NO_REPORT = 0x40000000
_MEMBER_OPERATION = b"file-read-metadata"
PROC_PIDTBSDINFO = 3
PROC_PIDLISTFDS = 1
PROC_PIDFDSOCKETINFO = 3
PROX_FDTYPE_SOCKET = 2
_BSDINFO_SIZE = 136
_SOCKET_FDINFO_SIZE = 792
_PROC_FDINFO_SIZE = 8
# struct socket_fdinfo (sys/proc_info.h): psi.soi_family, psi.soi_kind and
# psi.soi_proto.pri_in.insi_lport (network byte order; the same offset for
# SOCKINFO_IN and SOCKINFO_TCP). The probe proves them on this host.
_SOI_FAMILY, _SOI_KIND, _INSI_LPORT = 184, 256, 268
SOCKINFO_IN, SOCKINFO_TCP = 1, 2
SZOMB = 5
# How many scan-and-kill rounds ``kill_members`` makes. A round finds
# processes forked since the last one; a command that out-forks this many
# rounds is reported, never assumed gone.
KILL_ROUNDS = 64
# Liveness bound (seconds) on waiting for the exit event of a killed member,
# like ``process_reap.KILL_REAP_LIVENESS_SECONDS``: it only keeps an unkillable
# process from hanging its owner and is reported, never a feature gate.
EXIT_LIVENESS_SECONDS = 30.0

_libc = None
_sandbox = None


def _lib():
    global _libc
    if _libc is None:
        library = ctypes.CDLL(None, use_errno=True)
        library.proc_listallpids.restype = ctypes.c_int
        library.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        library.proc_pidinfo.restype = ctypes.c_int
        library.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        library.proc_pidfdinfo.restype = ctypes.c_int
        library.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        _libc = library
    return _libc


def _check():
    """``sandbox_check`` with its fixed arguments declared.

    It is variadic; ctypes passes the extra path argument correctly (on the
    stack on Apple arm64) only when the fixed ones are declared.
    """
    global _sandbox
    if _sandbox is None:
        library = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib", use_errno=True)
        function = library.sandbox_check
        function.restype = ctypes.c_int
        function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        _sandbox = function
    return _sandbox


def api_available():
    """Whether this host has the process and sandbox functions the helpers call."""
    if sys.platform != "darwin":
        return False
    try:
        _lib()
        _check()
    except (OSError, AttributeError):
        return False
    return True


def list_pids():
    """Every process ID on the host (a fresh snapshot)."""
    library = _lib()
    count = library.proc_listallpids(None, 0)
    if count <= 0:
        raise OSError(ctypes.get_errno() or errno.EPERM, "proc_listallpids")
    while True:
        capacity = count + 64
        buffer = (ctypes.c_int * capacity)()
        count = library.proc_listallpids(buffer, ctypes.sizeof(buffer))
        if count <= 0:
            raise OSError(ctypes.get_errno() or errno.EPERM, "proc_listallpids")
        if count < capacity:
            return [pid for pid in buffer[:count] if pid > 0]


def bsd_info(pid):
    """(ppid, pgid, status, start_microseconds, uid) of a live process, or None (gone or a zombie)."""
    buffer = ctypes.create_string_buffer(_BSDINFO_SIZE)
    if _lib().proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, buffer, _BSDINFO_SIZE) != _BSDINFO_SIZE:
        return None
    raw = buffer.raw
    status, = struct.unpack_from("=I", raw, 4)
    ppid, = struct.unpack_from("=I", raw, 16)
    uid, = struct.unpack_from("=I", raw, 20)
    pgid, = struct.unpack_from("=I", raw, 100)
    seconds, microseconds = struct.unpack_from("=QQ", raw, 120)
    return ppid, pgid, status, seconds * 1_000_000 + microseconds, uid


def is_member(pid, token, canary):
    """Whether ``pid`` runs under the profile that alone may stat ``token`` (see module docstring)."""
    check = _check()
    if check(pid, None, SANDBOX_FILTER_NONE) != 1:
        return False
    flags = SANDBOX_FILTER_PATH | SANDBOX_CHECK_NO_REPORT
    return (check(pid, _MEMBER_OPERATION, flags, ctypes.c_char_p(os.fsencode(token))) == 0
            and check(pid, _MEMBER_OPERATION, flags, ctypes.c_char_p(os.fsencode(canary))) != 0)


def members(token, canary, pids=None):
    """The live processes of one launch (or session) token; zombies are never members."""
    uid = os.getuid()
    found = []
    for pid in list_pids() if pids is None else pids:
        if pid == os.getpid():
            continue
        info = bsd_info(pid)
        if info is None or info[4] != uid or info[2] == SZOMB:
            continue
        if is_member(pid, token, canary):
            found.append(pid)
    return sorted(found)


def _await_exits(pids, liveness_seconds):
    """Block on the exit events of ``pids`` (kqueue, no polling); False if the liveness bound passed."""
    queue = select.kqueue()
    try:
        pending = set()
        for pid in pids:
            try:
                queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                             select.KQ_NOTE_EXIT)], 0)
                pending.add(pid)
            except ProcessLookupError:
                continue
            except OSError as exc:
                if exc.errno != errno.ESRCH:
                    raise
        while pending:
            events = queue.control(None, len(pending), liveness_seconds)
            if not events:
                return False
            for event in events:
                pending.discard(event.ident)
        return True
    finally:
        queue.close()


def kill_members(token, canary, *, rounds=KILL_ROUNDS, liveness_seconds=EXIT_LIVENESS_SECONDS):
    """SIGKILL every member of ``token`` until a scan finds none; the number still found at the end.

    Each round re-checks a process's membership right before signalling it,
    then waits for the exit events of the processes it killed. A process
    forked during a round is found by the next scan.
    """
    remaining = []
    for _ in range(rounds):
        remaining = members(token, canary)
        if not remaining:
            return 0
        killed = []
        for pid in remaining:
            if not is_member(pid, token, canary):
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                killed.append(pid)
            except ProcessLookupError:
                continue
        if killed and not _await_exits(killed, liveness_seconds):
            break
    return len(members(token, canary))


def listening_ports(pids):
    """The local ports of every IPv4/IPv6 socket held by ``pids``."""
    library = _lib()
    ports = set()
    for pid in pids:
        size = library.proc_pidinfo(pid, PROC_PIDLISTFDS, 0, None, 0)
        if size <= 0:
            continue
        buffer = ctypes.create_string_buffer(size + 32 * _PROC_FDINFO_SIZE)
        size = library.proc_pidinfo(pid, PROC_PIDLISTFDS, 0, buffer, len(buffer.raw))
        if size <= 0:
            continue
        for offset in range(0, size, _PROC_FDINFO_SIZE):
            fd, kind = struct.unpack_from("=iI", buffer.raw, offset)
            if kind != PROX_FDTYPE_SOCKET:
                continue
            info = ctypes.create_string_buffer(_SOCKET_FDINFO_SIZE)
            if library.proc_pidfdinfo(pid, fd, PROC_PIDFDSOCKETINFO, info, _SOCKET_FDINFO_SIZE) != _SOCKET_FDINFO_SIZE:
                continue
            family, = struct.unpack_from("=i", info.raw, _SOI_FAMILY)
            sock_kind, = struct.unpack_from("=i", info.raw, _SOI_KIND)
            if family not in (2, 30) or sock_kind not in (SOCKINFO_IN, SOCKINFO_TCP):  # AF_INET, AF_INET6
                continue
            port = int.from_bytes(info.raw[_INSI_LPORT:_INSI_LPORT + 2], "big")
            if port:
                ports.add(port)
    return ports


# ------------------------------------------------------------- supervisor

def _exit_status(returncode):
    return 128 - returncode if returncode < 0 else returncode


def main(argv=None):
    """``seatbelt_supervisor.py <spec-json> -- <sandbox-exec argv>``; see the module docstring."""
    import subprocess

    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) < 3 or argv[1] != "--":
            raise ValueError
        spec = json.loads(argv[0])
        token, canary, parent = spec["token"], spec["canary"], int(spec["parent"])
        pass_fds = [int(fd) for fd in spec["pass_fds"]]
    except (ValueError, KeyError, TypeError):
        print("seatbelt_supervisor_invalid", file=sys.stderr)
        return 125
    target = argv[2:]
    queue = select.kqueue()
    try:
        queue.control([select.kevent(parent, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
    except OSError:
        print("seatbelt_supervisor_parent_gone", file=sys.stderr)
        return 125
    # The parent may have died before the registration above.
    if os.getppid() != parent:
        print("seatbelt_supervisor_parent_gone", file=sys.stderr)
        return 125
    try:
        child = subprocess.Popen(target, pass_fds=pass_fds, close_fds=True)
    except OSError:
        print("seatbelt_sandbox_exec_unavailable", file=sys.stderr)
        return 127
    finally:
        # Only the sandbox holds the launch's fds (the guard's status pipe):
        # its EOF must mean the sandbox is gone.
        for fd in pass_fds:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        queue.control([select.kevent(child.pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)], 0)
    except OSError:
        pass  # already exited: the wait below returns at once
    parent_gone = False
    while child.poll() is None:
        for event in queue.control(None, 2):
            if event.ident == parent:
                parent_gone = True
        if parent_gone:
            break
    if parent_gone:
        try:
            child.kill()
        except OSError:
            pass
    returncode = child.wait()
    remaining = kill_members(token, canary)
    if remaining:
        print("seatbelt_members_remaining:%d" % remaining, file=sys.stderr)
    return 137 if parent_gone else _exit_status(returncode)


if __name__ == "__main__":
    sys.exit(main())
