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

``kill_members`` freezes before it kills: it sends SIGSTOP to every running
member, newest PID first, and rescans until a full scan finds no member that
is not stopped. A stopped process cannot fork, so a command that re-forks
faster than a scan (each generation forks and exits) is caught, and the scan
ends when nothing new appears, never after a round count or a time. Only then
is every member sent SIGKILL; none is ever continued. A fork already inside
the kernel when its parent is stopped (or killed) still completes, so its
child can appear after the last scan: freeze-then-kill repeats until a scan
finds no member at all.
"""

import ctypes
import errno
import json
import os
import select
import signal
import stat
import struct
import sys

SANDBOX_FILTER_NONE = 0
SANDBOX_FILTER_PATH = 1
SANDBOX_CHECK_NO_REPORT = 0x40000000
_MEMBER_OPERATION = b"file-read-metadata"
PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 136
# struct kinfo_proc (sys/sysctl.h) for sysctl {CTL_KERN, KERN_PROC,
# KERN_PROC_UID, uid}: kp_proc.p_stat and kp_proc.p_pid. A test proves them.
CTL_KERN, KERN_PROC, KERN_PROC_UID = 1, 14, 5
_KINFO_PROC_SIZE, _P_STAT, _P_PID = 648, 36, 40
SSTOP = 4
SZOMB = 5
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
        library.sysctl.restype = ctypes.c_int
        library.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                   ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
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


def user_processes():
    """{pid: state} of every process of this user, zombies included, from one sysctl listing."""
    library = _lib()
    mib = (ctypes.c_int * 4)(CTL_KERN, KERN_PROC, KERN_PROC_UID, os.geteuid())
    while True:
        size = ctypes.c_size_t(0)
        if library.sysctl(mib, 4, None, ctypes.byref(size), None, 0) != 0:
            raise OSError(ctypes.get_errno() or errno.EPERM, "sysctl kern.proc.uid")
        capacity = size.value + 64 * _KINFO_PROC_SIZE
        buffer = ctypes.create_string_buffer(capacity)
        size = ctypes.c_size_t(capacity)
        if library.sysctl(mib, 4, buffer, ctypes.byref(size), None, 0) != 0:
            if ctypes.get_errno() == errno.ENOMEM:
                continue  # more processes than room: list again
            raise OSError(ctypes.get_errno() or errno.EPERM, "sysctl kern.proc.uid")
        raw = buffer.raw
        return {struct.unpack_from("=i", raw, offset + _P_PID)[0]: raw[offset + _P_STAT]
                for offset in range(0, size.value - size.value % _KINFO_PROC_SIZE, _KINFO_PROC_SIZE)}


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


def freeze_members(token, canary):
    """SIGSTOP every member until a full round finds none still running; (frozen pids, all stoppable).

    Each round lists this user's processes with their state (one sysctl),
    newest PID first (macOS hands out PIDs in increasing order), so the
    newest generation of a re-forking command is signalled within
    microseconds of the listing. A process that was alive in the listing and
    has exited (or become a zombie) by its check may have forked a member
    the listing does not hold, so that round is not final either. A PID that
    stopped being a member between the check and the signal (reused by an
    unrelated process) is continued again at once; a member is never
    continued.
    """
    me = os.getpid()
    frozen = set()
    while True:
        settled = True
        listing = user_processes()
        for pid in sorted(listing, reverse=True):
            if pid == me or listing[pid] == SZOMB:
                continue
            info = bsd_info(pid)
            if info is None:
                settled = False  # exited since the listing, perhaps after a fork
                continue
            if info[2] == SSTOP and pid in frozen:
                continue
            if not is_member(pid, token, canary):
                continue
            try:
                os.kill(pid, signal.SIGSTOP)
            except ProcessLookupError:
                settled = False
                continue
            except PermissionError:
                return frozen, False
            if not is_member(pid, token, canary):
                try:
                    os.kill(pid, signal.SIGCONT)
                except OSError:
                    pass
                continue
            frozen.add(pid)
            settled = False  # signalled, or not yet observed stopped: list again
        if settled:
            return frozen, True


def kill_members(token, canary, *, liveness_seconds=EXIT_LIVENESS_SECONDS):
    """Freeze every member of ``token``, SIGKILL them all, and repeat while any is found.

    Returns 0 when a scan finds no member, else the number still found when
    a member could not be stopped or killed (EPERM, or one that outlived the
    exit wait): then cleanup is ``unknown``.
    """
    while True:
        _frozen, stoppable = freeze_members(token, canary)
        killed = []
        for pid in members(token, canary):
            if not is_member(pid, token, canary):
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                killed.append(pid)
            except ProcessLookupError:
                continue
            except PermissionError:
                stoppable = False
        exited = _await_exits(killed, liveness_seconds) if killed else True
        remaining = len(members(token, canary))
        if remaining == 0:
            return 0
        if not stoppable or not exited:
            return remaining
        # Only children of forks that were in flight at the freeze are left: again.


# ------------------------------------------------------------- supervisor

def _exit_status(returncode):
    return 128 - returncode if returncode < 0 else returncode


def _unlink_forwarded_socket(socket_path):
    """Best-effort unlink of a forwarded AF_UNIX socket owned by this user (never follow symlinks)."""
    if not isinstance(socket_path, str) or not socket_path:
        return
    try:
        info = os.lstat(socket_path)
    except OSError:
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        return
    try:
        os.unlink(socket_path)
    except OSError:
        pass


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
        forwarded_socket = spec.get("forwarded_socket")
        if forwarded_socket is not None and not isinstance(forwarded_socket, str):
            raise ValueError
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
    _unlink_forwarded_socket(forwarded_socket)
    if remaining:
        print("seatbelt_members_remaining:%d" % remaining, file=sys.stderr)
    return 137 if parent_gone else _exit_status(returncode)


if __name__ == "__main__":
    sys.exit(main())
