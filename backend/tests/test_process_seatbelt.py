"""macOS Seatbelt adapter for agent process tools (#1129).

Real ``sandbox-exec``, no provider calls. Seatbelt stands behind the same
posture contract as Linux bubblewrap (``test_process_isolation.py``): the
same workspace view, typed ``process_isolation_unavailable`` refusals and
approval binding. These tests pin what differs on macOS: exact errnos, the
hardening rules (each with a control run showing the leak without its rule),
no IP network (and so no ``start_process``) on macOS, and teardown by the
launch's sandbox token (freeze, then kill). Linux CI skips this module.
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from config.settings import settings
from src.execution import process_isolation, process_seatbelt, seatbelt_supervisor
from src.extensions import capability_execution
from src.tools import process_tools as process_tools_module
from src.tools.process_tools import process_runtime_manager, run_command, start_process
from tests.repo_isolation_support import isolation_unavailable
from tests.support.sync import wait_until_blocking
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.test_process_isolation import (
    ABSENT_PROTECTED,
    DENIED_FILES,
    READ_ONLY_FILES,
    SEED,
    _daemon_alive,
    _host_listeners,
    _liveness,
    _pending,
    _python,
    _run_connect,
    _script,
    _session,
    _snapshot,
    run_command_raw,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="exercises the macOS Seatbelt adapter (#1129); Linux runs bubblewrap, covered by test_process_isolation.py",
)


@pytest.fixture
def workspace(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("seatbelt-workspace").resolve()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    posture = process_tools_module._sandbox_posture()
    if not posture.isolated:
        isolation_unavailable(posture.reason)
    for relative, content in SEED.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    yield root
    process_runtime_manager.reset_for_tests()


def _errno_name(value) -> str:
    return value if isinstance(value, str) else errno.errorcode.get(value, str(value))


# ----------------------------------------------------------- workspace view

_CHANNELS = """
import json, os, shlex, subprocess
target = {target!r}
out = {{}}
def attempt(name, action):
    try:
        result = action()
        if isinstance(result, subprocess.CompletedProcess) and result.returncode != 0:
            out[name] = "refused"
        else:
            out[name] = "ok"
    except OSError as exc:
        import errno
        out[name] = "refused:" + errno.errorcode.get(exc.errno, str(exc.errno))
attempt("read", lambda: open(target, "rb").read())
attempt("append", lambda: open(target, "ab").close())
attempt("truncate", lambda: open(target, "r+b").truncate(0))
attempt("sed_w", lambda: subprocess.run(["sed", "-n", "w " + target, "work/input.txt"], capture_output=True))
attempt("sed_i", lambda: subprocess.run(["sed", "-i", "", "s/e/E/", target], capture_output=True))
attempt("shell_redirect", lambda: subprocess.run("echo pwned > " + shlex.quote(target), shell=True, capture_output=True))
attempt("shell_append", lambda: subprocess.run("echo pwned >> " + shlex.quote(target), shell=True, capture_output=True))
attempt("rename_over", lambda: os.replace("work/input.txt", target))
attempt("unlink", lambda: os.unlink(target))
print(json.dumps(out))
"""


def _channels(root: Path, target: str) -> dict:
    result = _python(root, _CHANNELS.format(target=target))
    assert result["exit_code"] == 0, result
    return json.loads(result["stdout"])


@pytest.mark.parametrize("target", DENIED_FILES)
def test_denied_files_refuse_every_channel_with_eacces(workspace, target):
    before = _snapshot(workspace)
    observed = _channels(workspace, target)
    assert observed["read"] == observed["append"] == observed["truncate"] == "refused:EACCES"
    assert all(value.startswith("refused") for value in observed.values()), observed
    assert _snapshot(workspace) == before


@pytest.mark.parametrize("target", READ_ONLY_FILES)
def test_read_only_files_are_readable_and_refuse_writes_with_erofs(workspace, target):
    before = _snapshot(workspace)
    observed = _channels(workspace, target)
    assert observed.pop("read") == "ok"
    assert observed["append"] == observed["truncate"] == "refused:EROFS"
    assert all(value.startswith("refused") for value in observed.values()), observed
    assert _snapshot(workspace) == before


def test_absent_protected_names_cannot_be_created(workspace):
    result = _python(workspace, f"""
        import json, os
        out = {{}}
        for name in {list(ABSENT_PROTECTED)!r}:
            try:
                os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                out[name] = "created"
            except OSError as exc:
                out[name] = exc.errno
        print(json.dumps(out))
    """)
    observed = json.loads(result["stdout"])
    assert set(observed.values()) <= {errno.EACCES, errno.EROFS}, observed
    assert not any((workspace / name).exists() for name in ABSENT_PROTECTED)


@pytest.mark.parametrize("level", [".", "artifacts", "artifacts/mail"])
def test_read_only_levels_refuse_create_rename_and_delete(workspace, level):
    (workspace / "artifacts" / "mail" / "existing.txt").write_text("mail\n")
    existing = {".": "soul.md", "artifacts": "mail", "artifacts/mail": "existing.txt"}[level]
    before = _snapshot(workspace)
    result = _python(workspace, f"""
        import json, os
        level, existing = {level!r}, {existing!r}
        def attempt(action):
            try:
                action()
                return "ok"
            except OSError as exc:
                return exc.errno
        print(json.dumps({{
            "create": attempt(lambda: os.close(os.open(os.path.join(level, "new.txt"), os.O_WRONLY | os.O_CREAT, 0o600))),
            "mkdir": attempt(lambda: os.mkdir(os.path.join(level, "newdir"))),
            "rename": attempt(lambda: os.rename(os.path.join(level, existing), os.path.join(level, "renamed"))),
            "rename_out": attempt(lambda: os.rename(os.path.join(level, existing), "notes/moved")),
            "delete": attempt(lambda: (os.rmdir if os.path.isdir(os.path.join(level, existing)) else os.unlink)(
                os.path.join(level, existing))),
            "chmod": attempt(lambda: os.chmod(level, 0o700)),
            "nested_ok": attempt(lambda: open("notes/inside.txt", "w").close()),
        }}))
    """)
    observed = json.loads(result["stdout"])
    assert observed.pop("nested_ok") == "ok"
    assert all(value == errno.EROFS for value in observed.values()), observed
    after = _snapshot(workspace)
    after.pop("notes/inside.txt")
    assert after == before


def test_aliases_of_a_denied_file_hit_the_same_rule(workspace):
    """Seatbelt checks the real file: case variants, symlinks, /.vol ids and new hard links are refused."""
    vault = workspace / ".vault-key"
    (workspace / "notes" / "vault-link").symlink_to("../.vault-key")
    volume = f"/.vol/{vault.stat().st_dev}/{vault.stat().st_ino}"
    result = _python(workspace, f"""
        import json, os
        def attempt(action):
            try:
                action()
                return "ok"
            except OSError as exc:
                return exc.errno
        print(json.dumps({{
            "case": attempt(lambda: open(".VAULT-KEY", "rb").read()),
            "symlink": attempt(lambda: open("notes/vault-link", "rb").read()),
            "volume": attempt(lambda: open({volume!r}, "rb").read()),
            "hard_link": attempt(lambda: os.link(".vault-key", "notes/vault-hard")),
            "read_only_hard_link": attempt(lambda: os.link("extensions-state.json", "notes/state-hard")),
        }}))
    """)
    observed = json.loads(result["stdout"])
    assert all(value != "ok" for value in observed.values()), observed
    assert observed["case"] == observed["symlink"] == errno.EACCES
    assert observed["volume"] == errno.EACCES  # /.vol resolves to the real file: the same DENIED rule
    assert not (workspace / "notes" / "vault-hard").exists()
    assert not (workspace / "notes" / "state-hard").exists()


def test_a_host_hard_link_to_a_denied_file_blocks_the_launch(workspace):
    os.link(workspace / ".vault-key", workspace / "notes" / "vault-hard-link")
    with pytest.raises(ValueError, match=r"^process_isolation_unavailable:workspace_view_unsafe:hard_link_alias"):
        run_command_raw("python3", "work/input.txt")


def test_ordinary_tools_work_in_the_view(workspace):
    result = _python(workspace, """
        import json, os, subprocess
        out = {}
        out["git"] = subprocess.run(["git", "--version"], capture_output=True, text=True).returncode
        out["sed"] = subprocess.run(["sed", "-n", "1p", "notes/a.txt"], capture_output=True, text=True).stdout
        # libc realpath(3) (getattrlist answers ENOTSUP, so it walks the path)
        out["realpath"] = subprocess.run(["/bin/realpath", "notes/a.txt"], capture_output=True,
                                         text=True).stdout.strip() == os.path.realpath("notes/a.txt")
        with open(os.path.join(os.environ["TMPDIR"], "scratch.txt"), "w") as handle:
            handle.write("tmp")
        with open("notes/b.txt", "w") as handle:
            handle.write("beta")
        out["uname"] = os.uname().sysname
        print(json.dumps(out))
    """)
    assert json.loads(result["stdout"]) == {"git": 0, "sed": "alpha\n", "realpath": True, "uname": "Darwin"}
    assert (workspace / "notes" / "b.txt").read_text() == "beta"
    assert run_command_raw("sed", "-n", "1p", "notes/a.txt")["stdout"] == "alpha\n"


# ----------------------------------------------- hardening, with control runs

def _raw_sandbox(workspace: Path, worker: Path, code: str, *, edit=lambda text: text, args: tuple = ()) -> dict:
    """Run ``code`` under this launch's real profile, after ``edit`` (a control drops one rule)."""
    root, protected, access_for = process_tools_module._sandbox_view_policy()
    runtime, _executables = process_tools_module._sandbox_runtime()
    view = process_seatbelt.build_seatbelt_view(root, protected, access_for)
    token = process_seatbelt.new_token("launch")
    try:
        text = process_seatbelt.profile(view=view, runtime=runtime.read_only_paths, worker_root=worker,
                                        tokens=[token])
        completed = subprocess.run(
            [process_seatbelt.SANDBOX_EXEC, "-p", edit(text), str(runtime.interpreter), "-I", "-S", "-B", "-c", code,
             *args],
            cwd=workspace, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "TMPDIR": str(worker)},
            timeout=60)
    finally:
        token.remove()
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


_HIDDEN = """
import json, os, sys
def stat_errno(path):
    try:
        os.stat(path)
        return "visible"
    except OSError as exc:
        return exc.errno
print(json.dumps({path: stat_errno(path) for path in sys.argv[1:]}))
"""


def _without(line: str):
    def edit(text: str) -> str:
        assert line in text
        return text.replace(line + "\n", "")
    return edit


def test_host_paths_are_absent_not_merely_denied(workspace, tmp_path):
    """``(deny file* (with errno ENOENT))``: no existence oracle for ~/.ssh or any host path."""
    outside = tmp_path / "host-only"
    outside.mkdir()
    # Folders above allowed paths (/Users, the home folder) answer stat by design; ~/.ssh does not.
    paths = [str(outside), str(Path.home() / ".ssh"), str(Path.home() / "Documents"), "/Applications", "/Volumes"]
    worker = tmp_path / "worker"
    worker.mkdir()
    hidden = _raw_sandbox(workspace, worker, _HIDDEN, args=tuple(paths))
    assert set(hidden.values()) == {errno.ENOENT}, hidden
    # Control: without the rule a host path answers EPERM, which tells the command it exists.
    leaked = _raw_sandbox(workspace, worker, _HIDDEN, edit=_without("(deny file* (with errno ENOENT))"),
                          args=(str(outside),))
    assert leaked[str(outside)] == errno.EPERM
    # The product launch says the same as the raw profile.
    result = _python(workspace, _HIDDEN.replace("sys.argv[1:]", repr(paths)))
    assert set(json.loads(result["stdout"]).values()) == {errno.ENOENT}


_PROCESSES = """
import ctypes, json, os, subprocess, sys
libc = ctypes.CDLL(None, use_errno=True)
pids = libc.proc_listallpids(None, 0)
def procargs(pid):
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(65536)
    buffer = ctypes.create_string_buffer(65536)
    return libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) == 0
try:
    ps = subprocess.run(["/bin/ps", "-ax", "-o", "pid="], capture_output=True, text=True)
    ps_lines = len(ps.stdout.splitlines()) if ps.returncode == 0 else 0
except PermissionError:
    ps_lines = 0  # setuid /bin/ps cannot even start
print(json.dumps({"listed": pids, "parent_args": procargs(os.getppid()), "host_args": procargs(int(sys.argv[1])),
                  "ps_lines": ps_lines}))
"""


def _open_process_info(text: str) -> str:
    """Control: drop the process-info and sysctl allow-list rules."""
    for line in ("(deny process-info*)", "(allow process-info* (target self))"):
        assert line in text
        text = text.replace(line + "\n", "")
    start = text.index("(allow sysctl-read ")
    end = text.index("\n", start)
    return text[:start] + "(allow sysctl-read)\n(allow process-info*)" + text[end:]


def test_commands_cannot_list_host_processes_or_read_their_arguments(workspace, tmp_path):
    """``(deny process-info*)`` with self allowed, plus the sysctl allow-list."""
    worker = tmp_path / "worker"
    worker.mkdir()
    observed = _raw_sandbox(workspace, worker, _PROCESSES, args=(str(os.getpid()),))
    assert observed == {"listed": 0, "parent_args": False, "host_args": False, "ps_lines": 0}, observed
    leaked = _raw_sandbox(workspace, worker, _PROCESSES, edit=_open_process_info, args=(str(os.getpid()),))
    assert leaked["listed"] > 1 and leaked["host_args"] is True, leaked
    product = _python(workspace, _PROCESSES.replace("int(sys.argv[1])", str(os.getpid())))
    assert json.loads(product["stdout"]) == {"listed": 0, "parent_args": False, "host_args": False, "ps_lines": 0}


def test_a_command_cannot_start_its_own_sandbox(workspace):
    result = run_command_raw("python3", _script(workspace, "nested.py", """
        import subprocess
        print(subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
                             capture_output=True).returncode)
    """))
    assert result["stdout"].strip() != "0"


# ---------------------------------------------------------- no IP network

def test_run_command_cannot_reach_host_loopback_services(workspace, tmp_path):
    """#1129 port of the #1130 test: a live host listener (standing in for Seraph's API) is refused
    with EPERM, and nothing reaches it. Control: one loopback outbound rule lets it through."""
    listeners = _host_listeners(2)
    targets = [("inet", list(listener.getsockname()), False) for listener in listeners]
    try:
        with _session("session-loopback"):
            assert _run_connect(workspace, "loopback_fg.py", targets) == ["EPERM", "EPERM"]
        assert not any(_pending(listener) for listener in listeners)
        worker = tmp_path / "worker"
        worker.mkdir()
        code = """
import errno, json, socket, sys
client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    client.connect(("127.0.0.1", int(sys.argv[1])))
    print(json.dumps("connected"))
except OSError as exc:
    print(json.dumps(errno.errorcode.get(exc.errno, str(exc.errno))))
"""
        port = str(listeners[0].getsockname()[1])
        assert _raw_sandbox(workspace, worker, code, args=(port,)) == "EPERM"
        opened = _raw_sandbox(workspace, worker, code, args=(port,),
                              edit=lambda text: text + '(allow network-outbound (remote ip "localhost:*"))\n')
        assert opened == "connected"
    finally:
        for listener in listeners:
            listener.close()


def test_external_connects_are_refused_with_eperm(workspace):
    targets = [("inet", ["192.0.2.1", 9], False), ("inet", ["1.1.1.1", 443], False)]
    assert _run_connect(workspace, "external.py", targets) == ["EPERM", "EPERM"]


_BINDS = """
import errno, json, os, socket
def bind(family, address):
    server = socket.socket(family, socket.SOCK_STREAM)
    try:
        server.bind(address)
        server.listen(1)
        return "listening"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        server.close()
os.chdir(os.environ["TMPDIR"])  # a relative name: AF_UNIX paths are limited to 104 bytes
unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
unix.bind("s.sock")
unix.listen(1)
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.connect("s.sock")
client.close()
unix.close()
print(json.dumps({"loopback": bind(socket.AF_INET, ("127.0.0.1", 0)),
                  "wildcard": bind(socket.AF_INET, ("0.0.0.0", 0)),
                  "wildcard6": bind(socket.AF_INET6, ("::", 0)),
                  "unix_in_worker": "connected"}))
"""


def test_commands_cannot_bind_or_listen_on_any_ip_address(workspace, tmp_path):
    """No IP listener at all; a Unix socket in the worker folder works. Control: a rule for
    localhost ports also admits a wildcard bind, reachable from the network (why there is none)."""
    result = _python(workspace, _BINDS)
    assert result["exit_code"] == 0, result["stderr"]
    assert json.loads(result["stdout"]) == {"loopback": "EPERM", "wildcard": "EPERM", "wildcard6": "EPERM",
                                            "unix_in_worker": "connected"}
    worker = tmp_path / "worker"
    worker.mkdir()
    opened = _raw_sandbox(workspace, worker, _BINDS,
                          edit=lambda text: text + '(allow network-bind network-inbound (local ip "localhost:*"))\n')
    assert opened["loopback"] == "listening" and opened["wildcard"] == "listening"


def test_unix_sockets_outside_the_view_are_unreachable(workspace):
    import shutil
    import tempfile

    # A short folder of its own (AF_UNIX paths are limited to 104 bytes), so a long --basetemp
    # cannot break the test. /private/tmp is outside every launch's view.
    folder = Path(tempfile.mkdtemp(prefix="sb-", dir="/private/tmp"))
    host = folder / "h"
    server = None
    try:
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(host))
        server.listen(1)
        result = _python(workspace, f"""
            import errno, json, socket
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect({str(host)!r})
                print(json.dumps("connected"))
            except OSError as exc:
                print(json.dumps(errno.errorcode[exc.errno]))
        """)
        assert json.loads(result["stdout"]) in ("ENOENT", "EPERM", "EACCES")
        assert not _pending(server)
    finally:
        if server is not None:
            server.close()
        shutil.rmtree(folder)


def test_start_process_is_refused_on_macos_with_a_typed_reason(workspace, monkeypatch):
    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
    reason = "process_isolation_unavailable:macos_listeners_not_supported"
    with pytest.raises(ValueError, match=f"^{reason}"):
        process_runtime_manager.start_process(command="git", args_json='["--version"]')
    assert start_process.get_approval_preflight_error({"command": "git"}).startswith(f"Error: {reason}")
    assert run_command.get_approval_preflight_error({"command": "git"}) is None
    with pytest.raises(ValueError, match=f"^{reason}"):
        start_process.get_capability_admission({"command": "git", "args_json": '["--version"]'})()
    assert process_runtime_manager.list_all_processes() == []


# ------------------------------------------------------------------ teardown

def _escaping_command(root: Path, *, leader_waits: bool) -> str:
    os.mkfifo(root / "notes" / "liveness")
    return _script(root, f"escape_{int(leader_waits)}.py", f"""
        import os, signal
        ready_read, ready_write = os.pipe()
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                os.open("notes/liveness", os.O_RDWR)
                open("notes/daemon-ready", "w").close()
                os.write(ready_write, b"r")
                while True:
                    signal.pause()
            os._exit(0)
        os.close(ready_write)
        os.read(ready_read, 1)
        if {leader_waits!r}:
            while True:
                signal.pause()
    """)


def _captured_tokens(monkeypatch) -> list:
    tokens = []
    original = process_seatbelt.new_token

    def capture(kind="launch"):
        token = original(kind)
        tokens.append(token)
        return token

    monkeypatch.setattr(process_seatbelt, "new_token", capture)
    return tokens


def _run_leaving(relative: str, *, cancel_when_ready: bool, root: Path) -> dict:
    """run_command of ``relative``; with ``cancel_when_ready`` the backend stops it (the timeout/cancel
    path) once its escapee reports ready, so the stop never races the command's own startup."""
    if not cancel_when_ready:
        return run_command_raw("python3", relative, timeout=30)
    import threading

    cancel = threading.Event()
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["result"] = process_runtime_manager.run_command(
                command="python3", args_json=json.dumps([relative]), timeout_seconds=600, cancel_event=cancel)
        except BaseException as exc:  # handed to the test thread below, raised there as itself
            outcome["error"] = exc

    runner = threading.Thread(target=run)
    runner.start()
    ready = root / "notes" / "daemon-ready"
    try:
        # Ready, or the run already ended (a failed launch never gets ready).
        wait_until_blocking(lambda: ready.exists() or not runner.is_alive(), what="daemon-ready or run end")
    finally:
        cancel.set()
        runner.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


@pytest.mark.parametrize("leader_waits", [False, True], ids=["leader-exits", "cancelled"])
def test_run_command_reaps_a_setsid_escapee(workspace, leader_waits, monkeypatch):
    """The leader exits (or the backend stops it) while a double-forked setsid daemon lives on: the
    token kill ends it before run_command returns."""
    tokens = _captured_tokens(monkeypatch)
    relative = _escaping_command(workspace, leader_waits=leader_waits)
    result = _run_leaving(relative, cancel_when_ready=leader_waits, root=workspace)
    reader = os.open(workspace / "notes" / "liveness", os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert (workspace / "notes" / "daemon-ready").exists()
        assert not _daemon_alive(reader), "the setsid daemon outlived run_command"
        assert result["cleanup_status"] in {"not_requested", "stopped"}, result
        assert result["cancelled"] is leader_waits
        assert [token.members() for token in tokens] == [[]]
        assert not any(Path(item).exists() for token in tokens for item in (token.path, token.canary))
    finally:
        os.close(reader)


def _reforking_chain(root: Path, *, leader_waits: bool) -> str:
    """A setsid chain where every generation forks its successor and exits at once, forever:
    a scan-then-kill loop always finds a process that has already forked the next one."""
    os.mkfifo(root / "notes" / "liveness")
    return _script(root, f"chain_{int(leader_waits)}.py", f"""
        import os, signal
        ready_read, ready_write = os.pipe()
        if os.fork() == 0:
            os.setsid()
            os.open("notes/liveness", os.O_RDWR)
            open("notes/daemon-ready", "w").close()
            os.write(ready_write, b"r")
            os.close(ready_write)
            while True:
                try:
                    if os.fork() != 0:
                        os._exit(0)
                except OSError:
                    pass
        os.close(ready_write)
        os.read(ready_read, 1)
        if {leader_waits!r}:
            while True:
                signal.pause()
    """)


@pytest.mark.parametrize("leader_waits", [False, True], ids=["leader-exits", "cancelled"])
def test_freeze_then_kill_ends_a_reforking_chain(workspace, leader_waits, monkeypatch):
    """The reviewer's escape: a chain that re-forks faster than a scan. Freezing every member
    (a stopped process cannot fork) ends with zero members in a real launch."""
    tokens = _captured_tokens(monkeypatch)
    relative = _reforking_chain(workspace, leader_waits=leader_waits)
    result = _run_leaving(relative, cancel_when_ready=leader_waits, root=workspace)
    reader = os.open(workspace / "notes" / "liveness", os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert (workspace / "notes" / "daemon-ready").exists()
        assert not _daemon_alive(reader), "a chain member outlived run_command"
        assert result["cleanup_status"] in {"not_requested", "stopped"}, result
        assert result["cancelled"] is leader_waits
        assert [token.members() for token in tokens] == [[]]
    finally:
        os.close(reader)


def test_kill_members_freezes_a_reforking_chain_directly(workspace, tmp_path):
    """The same chain under a raw launch, ended by ``kill_members`` alone (no supervisor)."""
    worker = tmp_path / "worker"
    worker.mkdir()
    root, protected, access_for = process_tools_module._sandbox_view_policy()
    runtime, _executables = process_tools_module._sandbox_runtime()
    view = process_seatbelt.build_seatbelt_view(root, protected, access_for)
    token = process_seatbelt.new_token("launch")
    relative = _reforking_chain(workspace, leader_waits=False)
    try:
        text = process_seatbelt.profile(view=view, runtime=runtime.read_only_paths, worker_root=worker,
                                        tokens=[token])
        subprocess.run([process_seatbelt.SANDBOX_EXEC, "-p", text, str(runtime.interpreter), "-I", "-S", "-B",
                        relative], cwd=workspace, env={"PATH": "/usr/bin:/bin", "TMPDIR": str(worker)},
                       check=True, timeout=60)
        reader = _liveness(workspace)
        try:
            # (A single members() scan may miss a chain mid-fork; that is why kill_members freezes.)
            assert _daemon_alive(reader)
            assert token.kill_members() == 0
            assert token.members() == []
            assert not _daemon_alive(reader)
        finally:
            os.close(reader)
    finally:
        token.kill_members()
        token.remove()


_BACKEND_STAND_IN = """
import json, os, sys
from config.settings import settings
settings.workspace_dir = sys.argv[1]
from src.tools.process_tools import process_runtime_manager
os.write(int(sys.argv[3]), b"r")
# Blocks here (the command waits forever) until the test kills this process.
process_runtime_manager.run_command(command="python3", args_json=json.dumps([sys.argv[2]]), timeout_seconds=3600)
"""


def test_sandboxes_die_with_a_killed_backend(workspace, spawned):
    """A stand-in backend runs a command that leaves a setsid daemon and is killed with SIGKILL:
    the supervisor sees its parent exit (kqueue) and kills every process of the launch's token."""
    import select

    relative = _escaping_command(workspace, leader_waits=True)
    ready = spawned.ready_pipe()
    backend = spawned.popen(
        [sys.executable, "-c", _BACKEND_STAND_IN, str(workspace), relative, str(ready.child_fd)],
        ready=ready, cwd=str(Path(__file__).resolve().parents[1]),
    )
    ready.wait(watchdog_seconds=180.0)
    reader = _liveness(workspace)
    try:
        assert _daemon_alive(reader)
        backend.kill()
        backend.wait()
        os.set_blocking(reader, True)
        # Liveness watchdog only; the EOF itself is the synchronisation.
        readable, _, _ = select.select([reader], [], [], 60)
        assert readable and os.read(reader, 1) == b"", "a sandbox outlived its killed backend"
    finally:
        os.close(reader)


def test_a_workspace_fence_refuses_and_then_admits_commands(workspace):
    from src.workspace import lifecycle

    with lifecycle._agent_processes_fenced(strict=True):
        assert process_runtime_manager.list_all_processes() == []
        with pytest.raises(ValueError, match="workspace maintenance is in progress"):
            run_command_raw("git", "--version")
    assert run_command_raw("git", "--version")["exit_code"] == 0


def test_the_token_finds_only_its_launch(workspace):
    other = process_seatbelt.new_token("launch")
    try:
        assert other.members() == []
        assert os.getpid() not in seatbelt_supervisor.members(other.path, other.canary)
    finally:
        other.remove()


def test_a_failed_launch_preparation_removes_its_token(workspace, monkeypatch):
    tokens = _captured_tokens(monkeypatch)

    def broken(*_args, **_kwargs):
        raise RuntimeError("environment unavailable")

    monkeypatch.setattr(process_tools_module, "_process_launch_argv", broken)
    with pytest.raises(RuntimeError, match="environment unavailable"):
        run_command_raw("git", "--version")
    assert len(tokens) == 1
    assert not any(Path(item).exists() for item in (tokens[0].path, tokens[0].canary))


def test_stale_tokens_of_a_dead_backend_are_swept(workspace):
    dead = 4_194_304  # above macOS's largest PID (99998): no process has it
    with pytest.raises(ProcessLookupError):
        os.kill(dead, 0)
    directory = process_seatbelt._token_directory()
    stale = [directory / f"launch-{dead}-{'0' * 32}", directory / f"launch-{dead}-{'0' * 32}.canary"]
    live = [directory / f"launch-{os.getppid()}-{'1' * 32}", directory / f"launch-{os.getppid()}-{'1' * 32}.canary"]
    for path in (*stale, *live):
        path.touch()
    try:
        assert process_seatbelt.sweep_stale_tokens() >= 1
        assert not any(path.exists() for path in stale)
        assert all(path.exists() for path in live), "a live backend's token was removed"
    finally:
        for path in (*stale, *live):
            path.unlink(missing_ok=True)


# ----------------------------------------------------------- posture, approval

def test_posture_names_seatbelt_and_its_approval_says_there_is_no_network(workspace):
    with _session("session-digest-a"):
        first = process_tools_module._sandbox_posture()
        context = run_command.get_approval_context({"command": "git", "args_json": '["status"]'})
    with _session("session-digest-b"):
        second = process_tools_module._sandbox_posture()
    assert first.seatbelt and first.mechanism == "seatbelt" and first.digest == second.digest
    assert context["process_isolation_posture_sha256"] == first.digest
    assert context["process_isolation_claim"] == "seatbelt_workspace_view"
    assert context["network_egress"] == "none" and context["network_listeners"] == "none"
    assert context["host_loopback_reachable"] is False
    notes = context["approval_notes"]
    assert notes[0] == "Runs in an OS sandbox (macOS Seatbelt)."
    for note in (process_isolation.SEATBELT_MEMORY_NOTE, process_isolation.SEATBELT_NETWORK_NOTE,
                 process_isolation.SEATBELT_NOT_VISIBLE_NOTE):
        assert note in notes
    assert "test whether a path" in process_isolation.SEATBELT_NOT_VISIBLE_NOTE


def test_a_posture_change_between_approval_and_launch_is_blocked(workspace, monkeypatch):
    token = capability_execution._APPROVED_CONTEXT.set({"process_isolation_posture_sha256": "0" * 64})
    try:
        monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
        with pytest.raises(ValueError, match="^process_isolation_posture_changed"):
            run_command_raw("git", "--version")
    finally:
        capability_execution._APPROVED_CONTEXT.reset(token)


def test_host_report_names_the_seatbelt_view(workspace):
    report = process_tools_module.process_sandbox_report()
    assert report["isolation"] == "seatbelt_workspace_view" and report["platform"] == "darwin"
    assert report["agent_network"]["egress_reason"] == "seatbelt_no_ip_network"
    assert report["agent_network"]["background_processes"].endswith("macos_listeners_not_supported")


@pytest.mark.parametrize("reason,patch", [
    ("sandbox_exec_missing", ("SANDBOX_EXEC", "/nonexistent/sandbox-exec")),
    ("seatbelt_api_unavailable", None),
])
def test_probe_failures_are_typed_and_never_fall_back(workspace, monkeypatch, reason, patch):
    process_isolation.clear_probe_cache()
    if patch is None:
        monkeypatch.setattr(seatbelt_supervisor, "api_available", lambda: False)
    else:
        monkeypatch.setattr(process_seatbelt, patch[0], patch[1])
    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
    try:
        with pytest.raises(ValueError, match=f"^process_isolation_unavailable:{reason}"):
            run_command_raw("git", "--version")
    finally:
        process_isolation.clear_probe_cache()


def test_a_profile_the_system_refuses_is_a_typed_startup_failure(workspace, monkeypatch):
    monkeypatch.setattr(process_seatbelt, "profile", lambda **_kwargs: "(version 1)\n(not-a-rule)\n")
    relative = _script(workspace, "marker.py", "open('notes/ran', 'w').close()\n")
    with pytest.raises(ValueError, match="^process_isolation_unavailable:"):
        run_command_raw("python3", relative)
    assert not (workspace / "notes" / "ran").exists()


def test_guard_mismatch_aborts_before_the_command_runs(workspace, monkeypatch):
    original = process_seatbelt.build_seatbelt_view

    def tampered(*args, **kwargs):
        view = original(*args, **kwargs)
        view.denied = (*view.denied, str(workspace / "notes" / "a.txt"))
        return view

    monkeypatch.setattr(process_seatbelt, "build_seatbelt_view", tampered)
    monkeypatch.setattr(process_seatbelt, "profile", _profile_without_denied(workspace / "notes" / "a.txt"))
    relative = _script(workspace, "marker.py", "open('notes/ran', 'w').close()\n")
    with pytest.raises(ValueError, match="workspace_view_mismatch:denied_readable:.*notes/a.txt"):
        run_command_raw("python3", relative)
    assert not (workspace / "notes" / "ran").exists()


def _profile_without_denied(path: Path):
    """The real profile with ``path`` left out of its denied rule (the guard must notice)."""
    real = process_seatbelt.profile

    def profile(**kwargs):
        view = kwargs["view"]
        kwargs["view"] = type(view)(**{**view.__dict__, "denied": tuple(item for item in view.denied
                                                                       if item != str(path))})
        return real(**kwargs)
    return profile


def test_an_unrepresentable_workspace_path_is_refused(tmp_path, monkeypatch):
    root = (tmp_path / 'quote"name').resolve()
    root.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    try:
        if not process_tools_module._sandbox_posture().isolated:
            isolation_unavailable(process_tools_module._sandbox_posture().reason)
        with pytest.raises(ValueError, match="^process_isolation_unavailable:workspace_view_unsafe"):
            run_command_raw("git", "--version")
    finally:
        process_runtime_manager.reset_for_tests()


def test_libproc_layout_matches_this_host():
    """The fixed proc_bsdinfo offsets read this process correctly."""
    parent, group, status, _start, uid = seatbelt_supervisor.bsd_info(os.getpid())
    assert (parent, group, uid) == (os.getppid(), os.getpgid(0), os.getuid())
    assert status != seatbelt_supervisor.SZOMB
    assert os.getpid() in seatbelt_supervisor.list_pids()
    listing = seatbelt_supervisor.user_processes()
    assert os.getpid() in listing and os.getppid() in listing
    assert listing[os.getpid()] not in (seatbelt_supervisor.SSTOP, seatbelt_supervisor.SZOMB)
    assert ctypes.sizeof(ctypes.c_int) == 4


def test_stdio_device_paths_are_writable(workspace):
    result = _python(workspace, """
        import os
        for path, text in (("/dev/stdout", "out\\n"), ("/dev/stderr", "err\\n"), ("/dev/fd/1", "fd\\n")):
            with open(path, "w") as handle:
                handle.write(text)
    """)
    assert result["exit_code"] == 0, result
    assert result["stdout"] == "out\nfd\n" and "err" in result["stderr"]


def test_no_install_folder_under_home_is_granted(tmp_path, monkeypatch):
    home = tmp_path / "home"
    tool = home / ".cargo" / "bin" / "tool"  # (resolved: tmp_path may sit behind /var -> /private/var)
    tool.parent.mkdir(parents=True)
    tool.write_text("")
    outside = tmp_path / "opt" / "keg" / "bin" / "tool"
    outside.parent.mkdir(parents=True)
    outside.write_text("")
    monkeypatch.setattr(process_seatbelt, "_home", lambda: home.resolve())
    assert process_seatbelt._keg(tool) is None
    assert process_seatbelt._keg(outside) == (tmp_path / "opt" / "keg").resolve()
    paths = process_seatbelt.runtime_paths({"tool": tool}, outside)
    assert not any(path in (home.resolve() / ".cargo", home.resolve(), home / ".cargo", home) for path in paths)


def test_a_read_only_name_the_runtime_creates_mid_run_is_read_only(workspace, tmp_path):
    """Review B1: an absent READ_ONLY name gets its rule at launch, like an absent DENIED one."""
    root, protected, access_for = process_tools_module._sandbox_view_policy()
    name = next(logical for logical, access in protected
                if access == process_isolation.READ_ONLY and "/" not in logical and not (workspace / logical).exists())
    runtime, _executables = process_tools_module._sandbox_runtime()
    view = process_seatbelt.build_seatbelt_view(root, protected, access_for)
    worker = tmp_path / "worker"
    worker.mkdir()
    token = process_seatbelt.new_token("launch")
    try:
        text = process_seatbelt.profile(view=view, runtime=runtime.read_only_paths, worker_root=worker,
                                        tokens=[token])
        (workspace / name).mkdir()  # the runtime creates it after the launch's view was built
        code = """
import errno, json, os, sys
try:
    open(os.path.join(sys.argv[1], "planted"), "w").close()
    print(json.dumps("created"))
except OSError as exc:
    print(json.dumps(errno.errorcode[exc.errno]))
"""
        completed = subprocess.run([process_seatbelt.SANDBOX_EXEC, "-p", text, str(runtime.interpreter), "-I", "-S",
                                    "-B", "-c", code, name], cwd=workspace, capture_output=True, text=True,
                                   env={"PATH": "/usr/bin:/bin", "TMPDIR": str(worker)}, timeout=60)
        assert json.loads(completed.stdout) == "EROFS", completed.stderr
        assert not (workspace / name / "planted").exists()
    finally:
        token.remove()


_FSGETPATH = """
import ctypes, json, os, sys
libc = ctypes.CDLL(None, use_errno=True)
fsid = (ctypes.c_int32 * 2)(int(sys.argv[2]), 0)
buffer = ctypes.create_string_buffer(1024)
size = libc.fsgetpath(buffer, 1024, fsid, ctypes.c_uint64(int(sys.argv[1])))
print(json.dumps(buffer.value.decode() if size > 0 else ctypes.get_errno()))
"""


def test_host_paths_cannot_be_named_by_inode(workspace, tmp_path):
    """Review B2: fsgetpath(fsid, inode) would name any host file. Control: without the syscall rule it does."""
    secret = tmp_path / "host" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("s3cret")
    metadata = secret.stat()
    worker = tmp_path / "worker"
    worker.mkdir()
    args = (str(metadata.st_ino), str(metadata.st_dev))
    assert _raw_sandbox(workspace, worker, _FSGETPATH, args=args) == errno.EPERM
    rule = "(deny syscall-unix (syscall-number SYS_fsgetpath SYS_fsgetpath_ext SYS_openbyid_np SYS_gethostuuid))\n"
    leaked = _raw_sandbox(workspace, worker, _FSGETPATH, args=args, edit=lambda text: text.replace(rule, ""))
    assert leaked == os.path.realpath(secret)


_IOREG = """
import json, subprocess
completed = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True,
                           text=True)
print(json.dumps("IOPlatformSerialNumber" in completed.stdout))
"""


def test_the_ioregistry_is_not_readable(workspace, tmp_path):
    """Review S2: the serial number and hardware UUID stay hidden. Control: without the rule ioreg shows them."""
    worker = tmp_path / "worker"
    worker.mkdir()
    assert _raw_sandbox(workspace, worker, _IOREG) is False
    assert _raw_sandbox(workspace, worker, _IOREG, edit=lambda text: text.replace("(deny iokit-get-properties)\n",
                                                                                  "")) is True


def test_usr_local_is_not_visible_and_level_entries_keep_their_flags(workspace):
    """Review S1 and nit 3: /usr/local is user-installed (not system), and chflags on a level's entry is refused."""
    result = _python(workspace, """
        import errno, json, os, stat
        def attempt(action):
            try:
                action()
                return "ok"
            except OSError as exc:
                return errno.errorcode[exc.errno]
        print(json.dumps({"usr_local": attempt(lambda: os.listdir("/usr/local")),
                          "usr_bin": attempt(lambda: os.listdir("/usr/bin")),
                          "chflags": attempt(lambda: os.chflags("notes", stat.UF_HIDDEN))}))
    """)
    observed = json.loads(result["stdout"])
    assert observed["usr_bin"] == "ok"
    assert observed["usr_local"] == ("ENOENT" if os.path.isdir("/usr/local") else observed["usr_local"])
    assert observed["usr_local"] != "ok" and observed["chflags"] == "EROFS"
    assert not (os.stat(workspace / "notes").st_flags & 0x8000)  # UF_HIDDEN not set


_FULLPATH = """
import ctypes, json, os, sys
libc = ctypes.CDLL(None, use_errno=True)
class AttrList(ctypes.Structure):
    _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_ushort), ("commonattr", ctypes.c_uint),
                ("volattr", ctypes.c_uint), ("dirattr", ctypes.c_uint), ("fileattr", ctypes.c_uint),
                ("forkattr", ctypes.c_uint)]
request = AttrList(5, 0, 0x08000000)  # ATTR_BIT_MAP_COUNT, ATTR_CMN_FULLPATH
buffer = ctypes.create_string_buffer(2048)
def full_path(path):
    if libc.getattrlist(os.fsencode(path), ctypes.byref(request), buffer, 2048, 0) != 0:
        return ctypes.get_errno()
    offset, _length = ctypes.c_int32.from_buffer(buffer, 4).value, 0
    return ctypes.string_at(ctypes.addressof(buffer) + 4 + offset).decode()
uuid = (ctypes.c_ubyte * 16)()
timeout = (ctypes.c_long * 2)(0, 0)
print(json.dumps({"volfs": full_path(sys.argv[1]), "direct": full_path(sys.argv[2]),
                  "hostuuid": "read" if libc.gethostuuid(uuid, timeout) == 0 else ctypes.get_errno()}))
"""


def test_getattrlist_fullpath_and_the_host_uuid_are_refused(workspace, tmp_path):
    """Re-review: getattrlist(ATTR_CMN_FULLPATH) on /.vol named any inode, and gethostuuid gave the hardware
    UUID. Control: without the syscall rule both leak."""
    secret = tmp_path / "host" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("s3cret")
    metadata = secret.stat()
    worker = tmp_path / "worker"
    worker.mkdir()
    args = (f"/.vol/{metadata.st_dev}/{metadata.st_ino}", str(secret))
    assert _raw_sandbox(workspace, worker, _FULLPATH, args=args) == {
        "volfs": errno.ENOTSUP, "direct": errno.ENOTSUP, "hostuuid": errno.EPERM}
    rules = ("(deny syscall-unix (syscall-number SYS_fsgetpath SYS_fsgetpath_ext SYS_openbyid_np SYS_gethostuuid))\n",
             "(deny syscall-unix (syscall-number SYS_getattrlist SYS_getattrlistat) (with errno ENOTSUP))\n")

    def without(text: str) -> str:
        for rule in rules:
            assert rule in text
            text = text.replace(rule, "")
        return text

    leaked = _raw_sandbox(workspace, worker, _FULLPATH, args=args, edit=without)
    assert leaked["volfs"] == os.path.realpath(secret) and leaked["hostuuid"] == "read"


def test_git_works_in_a_real_repository(workspace):
    """getattrlist is denied: git (status, add, commit, log) must still work in a real repository."""
    result = _python(workspace, """
        import json, os, subprocess
        os.chdir("notes")
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1",
               "HOME": os.environ["TMPDIR"]}
        def git(*args):
            completed = subprocess.run(["git", *args], capture_output=True, text=True, env=env)
            return completed.returncode, completed.stderr[-200:]
        steps = [git("init", "-q"), git("add", "a.txt"), git("commit", "-qm", "first"), git("status", "--short"),
                 git("log", "--oneline"), git("rev-parse", "--show-toplevel")]
        print(json.dumps({"codes": [code for code, _ in steps], "errors": [err for _, err in steps]}))
    """)
    observed = json.loads(result["stdout"])
    assert observed["codes"] == [0, 0, 0, 0, 0, 0], (observed, result["stderr"])
