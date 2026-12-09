"""macOS Seatbelt adapter for agent process tools (#1129).

Real ``sandbox-exec``, no provider calls. Seatbelt stands behind the same
posture contract as Linux bubblewrap (``test_process_isolation.py``): the
same workspace view, typed ``process_isolation_unavailable`` refusals and
approval binding. These tests pin what differs on macOS: exact errnos, the
hardening rules (each with a control run showing the leak without its rule),
the session's loopback port block, and teardown by the launch's sandbox
token. Linux CI skips this module.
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
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.test_process_isolation import (
    ABSENT_PROTECTED,
    DENIED_FILES,
    READ_ONLY_FILES,
    SEED,
    _daemon_alive,
    _daemon_script,
    _host_listeners,
    _liveness,
    _pending,
    _python,
    _run_connect,
    _script,
    _session,
    _snapshot,
    _start_connect,
    _wait_for,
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
        with open(os.path.join(os.environ["TMPDIR"], "scratch.txt"), "w") as handle:
            handle.write("tmp")
        with open("notes/b.txt", "w") as handle:
            handle.write("beta")
        out["uname"] = os.uname().sysname
        print(json.dumps(out))
    """)
    assert json.loads(result["stdout"]) == {"git": 0, "sed": "alpha\n", "uname": "Darwin"}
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
                                        tokens=[token], ports=())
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


# ------------------------------------------------------- loopback port block

def test_neither_tool_reaches_host_loopback_services(workspace):
    """#1129 port of the #1130 test: a live host listener (standing in for Seraph's API) outside the
    session's port block is refused with EPERM from both tools, and nothing reaches it."""
    listeners = _host_listeners(2)
    targets = [("inet", list(listener.getsockname()), False) for listener in listeners]
    try:
        with _session("session-loopback"):
            assert _start_connect(workspace, "loopback_bg.py", targets) == ["EPERM", "EPERM"]
            assert _run_connect(workspace, "loopback_fg.py", targets) == ["EPERM", "EPERM"]
        assert not any(_pending(listener) for listener in listeners)
    finally:
        for listener in listeners:
            listener.close()


def test_external_connects_are_refused_with_eperm(workspace, tmp_path):
    targets = [("inet", ["192.0.2.1", 9], False), ("inet", ["1.1.1.1", 443], False)]
    assert _run_connect(workspace, "external.py", targets) == ["EPERM", "EPERM"]
    # Control: one rule naming both local and remote ports lets an outbound connect through.
    worker = tmp_path / "worker"
    worker.mkdir()
    block = process_runtime_manager.seatbelt_port_block(None)
    root, protected, access_for = process_tools_module._sandbox_view_policy()
    runtime, _executables = process_tools_module._sandbox_runtime()
    view = process_seatbelt.build_seatbelt_view(root, protected, access_for)
    text = process_seatbelt.profile(view=view, runtime=runtime.read_only_paths, worker_root=worker,
                                    tokens=[block.token], ports=block.ports)
    local = " ".join(f'(local ip "localhost:{port}")' for port in block.ports)
    remote = " ".join(f'(remote ip "localhost:{port}")' for port in block.ports)
    separate = f"(allow network-bind network-inbound {local})\n(allow network-outbound {remote})\n"
    assert separate in text
    combined = text.replace(separate, f"(allow network-bind network-inbound network-outbound {local} {remote})\n")
    # A socket bound to a block port, then connected out: the combined rule matches its local address.
    code = """
import errno, json, socket, sys
client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
client.setblocking(False)
try:
    client.bind(("127.0.0.1", int(sys.argv[1])))
    client.connect(("192.0.2.1", 9))
    print(json.dumps("connected"))
except OSError as exc:
    print(json.dumps(errno.errorcode.get(exc.errno, str(exc.errno))))
"""

    def attempt(profile_text: str) -> str:
        completed = subprocess.run([process_seatbelt.SANDBOX_EXEC, "-p", profile_text, str(runtime.interpreter), "-I",
                                    "-S", "-B", "-c", code, str(block.ports[1])], cwd=workspace, capture_output=True,
                                   text=True, timeout=60, env={"PATH": "/usr/bin:/bin", "TMPDIR": str(worker)})
        return json.loads(completed.stdout)

    assert attempt(text) == "EPERM"
    assert attempt(combined) != "EPERM"


def test_session_ports_reach_each_other_and_nothing_else(workspace):
    """Commands get the session's block in $SERAPH_AGENT_PORTS; a server on one is reachable from the
    same session, another session's block and unlisted ports are not."""
    with _session("session-ports-a"):
        posture = process_tools_module._sandbox_posture()
        ports = list(posture.port_block)
        relative = _script(workspace, "serve.py", """
            import os, socket
            ports = [int(port) for port in os.environ["SERAPH_AGENT_PORTS"].split(",")]
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", ports[0]))
            server.listen(4)
            open("notes/serving", "w").close()
            while True:
                connection, _ = server.accept()
                connection.sendall(b"hello")
                connection.close()
        """)
        served = process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
        _wait_for(workspace / "notes" / "serving")
        same = _run_connect(workspace, "same_session.py", [("inet", ["127.0.0.1", ports[0]], True)])
        assert same == ["connected:hello"]
        unlisted = _python(workspace, """
            import errno, json, socket
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                server.bind(("127.0.0.1", 0))
                print(json.dumps("bound"))
            except OSError as exc:
                print(json.dumps(errno.errorcode[exc.errno]))
        """)
        assert json.loads(unlisted["stdout"]) == "EPERM"
        env = run_command_raw("python3", _script(workspace, "env.py", "import os; print(os.environ['SERAPH_AGENT_PORTS'])"))
        assert env["stdout"].strip() == ",".join(map(str, ports))
    with _session("session-ports-b"):
        other = process_tools_module._sandbox_posture().port_block
        assert other and not set(other) & set(ports)
        assert _run_connect(workspace, "other_session.py", [("inet", ["127.0.0.1", ports[0]], False)]) == ["EPERM"]
    process_runtime_manager.stop_process(served["process_id"])


def test_a_busy_block_port_refuses_the_launch_with_a_typed_reason(workspace, monkeypatch):
    block = process_runtime_manager.seatbelt_port_block(None)
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squatter.bind(("127.0.0.1", block.ports[3]))
    squatter.listen(1)
    try:
        monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
        with pytest.raises(ValueError, match=f"^process_isolation_unavailable:loopback_port_in_use:{block.ports[3]}"):
            run_command_raw("git", "--version")
        with pytest.raises(ValueError, match=f"^process_isolation_unavailable:loopback_port_in_use:{block.ports[3]}"):
            process_runtime_manager.start_process(command="git", args_json='["--version"]')
    finally:
        squatter.close()


def test_allocation_skips_taken_and_busy_ports():
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    start = process_seatbelt.PORT_RANGE_START
    busy.bind(("127.0.0.1", start + process_seatbelt.PORT_BLOCK_SIZE + 2))
    busy.listen(1)
    try:
        # Block 0 has taken ports, block 1 a busy one: block 2 is chosen.
        choices = iter([0, 1, 2])
        block = process_seatbelt.allocate_block(range(start, start + 2), choose=lambda _n: next(choices))
    finally:
        busy.close()
    try:
        assert block.ports[0] == start + 2 * process_seatbelt.PORT_BLOCK_SIZE
    finally:
        block.stop()
    with pytest.raises(process_isolation.ProcessIsolationBlocked, match="loopback_ports_unavailable"):
        process_seatbelt.allocate_block(range(start, process_seatbelt.PORT_RANGE_END + 1))


# ------------------------------------------------------------------ teardown

@pytest.mark.parametrize("ignore_term", [False, True], ids=["sigterm", "sigterm-then-sigkill"])
def test_stop_tears_down_a_double_forked_setsid_daemon(workspace, ignore_term):
    relative = _daemon_script(workspace, ignore_term=ignore_term)
    payload = process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    _wait_for(workspace / "notes" / "ready")
    reader = _liveness(workspace)
    try:
        assert _daemon_alive(reader)
        stopped = process_runtime_manager.stop_process(payload["process_id"])
        assert stopped["cleanup_status"] == "stopped" and stopped["registry_removed"] is True
        assert not _daemon_alive(reader), "the setsid daemon outlived the stop"
    finally:
        os.close(reader)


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


@pytest.mark.parametrize("leader_waits", [False, True], ids=["leader-exits", "timeout"])
def test_run_command_reaps_a_setsid_escapee(workspace, leader_waits):
    """The leader exits (or times out) while a double-forked setsid daemon lives on: the
    supervisor's token kill ends it before run_command returns."""
    relative = _escaping_command(workspace, leader_waits=leader_waits)
    result = run_command_raw("python3", relative, timeout=5 if leader_waits else 30)
    reader = os.open(workspace / "notes" / "liveness", os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert (workspace / "notes" / "daemon-ready").exists()
        assert not _daemon_alive(reader), "the setsid daemon outlived run_command"
        assert result["cleanup_status"] in {"not_requested", "stopped"}, result
        assert result["timed_out"] is leader_waits
    finally:
        os.close(reader)


_BACKEND_STAND_IN = """
import json, os, signal, sys
from config.settings import settings
settings.workspace_dir = sys.argv[1]
from src.tools.process_tools import process_runtime_manager
process_runtime_manager.start_process(command="python3", args_json=json.dumps([sys.argv[2]]))
os.write(int(sys.argv[3]), b"r")
signal.pause()
"""


def test_sandboxes_die_with_a_killed_backend(workspace, spawned):
    """A stand-in backend starts a setsid daemon and is killed with SIGKILL: the supervisor
    sees its parent exit (kqueue) and kills every process of the launch's token."""
    import select

    relative = _daemon_script(workspace, ignore_term=True)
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


def test_a_workspace_fence_reaps_setsid_children_and_ends_every_port_block(workspace):
    relative = _daemon_script(workspace, ignore_term=True)
    process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    reader = _liveness(workspace)
    from src.workspace import lifecycle

    block = process_runtime_manager._port_blocks[None]
    try:
        with lifecycle._agent_processes_fenced(strict=True):
            assert process_runtime_manager.list_all_processes() == []
            assert not _daemon_alive(reader)
            assert process_runtime_manager._port_blocks == {}
            assert not Path(block.token.path).exists()
            with pytest.raises(ValueError, match="workspace maintenance is in progress"):
                run_command_raw("git", "--version")
    finally:
        os.close(reader)
    assert run_command_raw("git", "--version")["exit_code"] == 0


def test_the_token_finds_only_its_launch(workspace):
    other = process_seatbelt.new_token("launch")
    try:
        assert other.members() == []
        assert os.getpid() not in seatbelt_supervisor.members(other.path, other.canary)
    finally:
        other.remove()


# ----------------------------------------------------------- posture, approval

def test_posture_names_seatbelt_and_binds_the_port_block(workspace):
    with _session("session-digest-a"):
        first = process_tools_module._sandbox_posture()
        context = run_command.get_approval_context({"command": "git", "args_json": '["status"]'})
    with _session("session-digest-b"):
        second = process_tools_module._sandbox_posture()
    assert first.seatbelt and first.mechanism == "seatbelt" and first.port_block
    assert first.port_block != second.port_block and first.digest != second.digest
    assert context["process_isolation_posture_sha256"] == first.digest
    assert context["process_isolation_claim"] == "seatbelt_workspace_view"
    assert context["network_loopback_ports"] == list(first.port_block)
    assert context["network_egress"] == "none"
    notes = context["approval_notes"]
    assert notes[0] == "Runs in an OS sandbox (macOS Seatbelt)."
    assert process_isolation.SEATBELT_MEMORY_NOTE in notes
    assert any(str(first.port_block[0]) in note for note in notes)
    start_notes = start_process.get_approval_context({"command": "python3"})["approval_notes"]
    assert process_isolation.SEATBELT_BROWSER_NOTE in start_notes


def test_a_changed_port_block_between_approval_and_launch_is_blocked(workspace, monkeypatch):
    with _session("session-change"):
        approved = process_tools_module._sandbox_posture()
        token = capability_execution._APPROVED_CONTEXT.set({"process_isolation_posture_sha256": approved.digest})
        try:
            process_runtime_manager._stop_agent_networks(["session-change"])
            monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
            with pytest.raises(ValueError, match="^process_isolation_posture_changed"):
                run_command_raw("git", "--version")
        finally:
            capability_execution._APPROVED_CONTEXT.reset(token)


def test_host_report_names_the_seatbelt_view(workspace):
    report = process_tools_module.process_sandbox_report()
    assert report["isolation"] == "seatbelt_workspace_view" and report["platform"] == "darwin"
    assert report["agent_network"]["egress_reason"] == "seatbelt_loopback_only"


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
    assert ctypes.sizeof(ctypes.c_int) == 4
