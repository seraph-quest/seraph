"""#1210: the managed Node entry, its scrubbed environment, signals, and the profile-scoped Cordis child."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys

import pytest

import managed_entry
from src.runtime_plugins import managed_serving, trust
from src.runtime_plugins.composition import (DROPPABLE_BUNDLES, KNOWN_PLUGINS, reviewed_composition, scoped_composition)
from src.runtime_plugins.managed_serving import LaunchRecord, LaunchRecordInvalid, decode_record, encode_record
from src.runtime_plugins.profiles import PROFILES, ComposedProfile
from src.runtime_plugins.worker_entry import EXIT_CODES, LAUNCH_FD_ENV, WORKER_BOOTSTRAP, WORKER_ENV, _env_problem
from src.workspace.production import runtime_workspace_owner
from tests.support import managed_entry_1210 as support
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

BACKEND = support.BACKEND
SOURCE = support.PACKAGE / "src"
needs_runtime = pytest.mark.skipif(not support.AVAILABLE, reason="the reviewed Cordis package is not built here")


def _gone(pid: int) -> bool:
    return pid not in support.processes()


# ------------------------------------------------------------------ the real backend

@needs_runtime
def test_the_managed_backend_starts_serves_alone_and_stops_in_order(tmp_path, spawned):  # noqa: F811
    base = tmp_path.resolve()
    backend = support.start(spawned, base)
    ready = backend.wait_ready()
    worker = ready["worker"]
    assert ready == {"supervisor": backend.process.pid, "worker": worker, "state": "ready"}
    assert backend.ready_file.stat().st_mode & 0o777 == 0o600
    assert backend.health() == 200

    # One supervisor (the pid the launcher started), one worker that leads its own group, and the plugin tree
    # (#1211), launched closed in a group of its own.
    table = support.processes()
    assert "dist/src/managed.js" in table[backend.process.pid][2]
    assert table[worker][0] == backend.process.pid and table[worker][1] == worker
    child, tree = support.managed_children(backend.process.pid)
    assert child == worker
    support.check_tree_closed(backend.process.pid, tree)
    # No value of the backend's environment is an argument of any of them.
    for pid in (backend.process.pid, worker, tree):
        assert support.SECRET not in table[pid][2] and str(base / "workspace") not in table[pid][2]
    if sys.platform == "linux":
        names = {item.split(b"=", 1)[0] for item in
                 Path(f"/proc/{backend.process.pid}/environ").read_bytes().split(b"\0") if item}
        assert names == {b"LANG", b"TZ"}
        # The launch record's pipe is the worker's alone and is closed once read; its memory and environment are private.
        assert "3" not in os.listdir(f"/proc/{backend.process.pid}/fd") or not os.readlink(
            f"/proc/{backend.process.pid}/fd/3").startswith("pipe:")
        with pytest.raises(PermissionError):
            Path(f"/proc/{worker}/environ").read_bytes()

    # A second start on the same workspace is refused by the owner lease; the first one keeps serving.
    second = support.start(spawned, base, name="second")
    assert second.wait_exit() == EXIT_CODES["workspace_owner_busy"], second.text()[-4000:]
    assert not second.ready_file.exists() and backend.health() == 200
    # A busy port is refused before the other workspace is touched.
    other = tmp_path.resolve() / "other"
    third = support.start(spawned, other_base(other), port=backend.port)
    assert third.wait_exit() == EXIT_CODES["listener_unavailable"], third.text()[-4000:]
    assert third.exit_record("seraph_worker_exit")["workspace_lock"] == "never_held"
    assert not (other / "workspace" / "seraph.db").exists()

    backend.process.send_signal(signal.SIGTERM)
    assert backend.wait_exit() == 0, backend.text()[-4000:]
    record = backend.exit_record("seraph_worker_exit")
    assert (record["exit"], record["reason_code"], record["workspace_lock"]) == (
        "stopped", "worker_shutdown_requested", "released")
    assert not backend.ready_file.exists() and support.group_members(worker) == [] and _gone(tree)
    with runtime_workspace_owner(base / "workspace"):
        pass
    assert support.SECRET not in backend.text() + second.text() + third.text()


def other_base(path: Path) -> Path:
    path.mkdir()
    return path


@needs_runtime
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_stop_during_startup_is_neither_lost_nor_cuts_the_activation(tmp_path, spawned, signum):  # noqa: F811
    backend = support.start(spawned, tmp_path.resolve())
    worker = backend.worker()
    backend.process.send_signal(signum)
    assert backend.wait_exit() == 0, backend.text()[-4000:]
    record = backend.exit_record("seraph_worker_exit")
    assert (record["exit"], record["workspace_lock"]) == ("stopped", "released")
    assert support.group_members(worker) == [] and not backend.ready_file.exists()


@needs_runtime
@pytest.mark.skipif(sys.platform != "linux", reason="descriptor flags are read from /proc")
def test_the_plugin_tree_keeps_no_descriptor_the_supervisor_inherited(tmp_path, spawned):  # noqa: F811
    """`host run` (systemd) leaves its start lock open in the supervisor. The tree closes that and anything else it
    inherited before a plugin loads (#1211)."""
    read, write = os.pipe()
    try:
        backend = support.start(spawned, tmp_path.resolve(), pass_fds=(write,))
    finally:
        os.close(write)
    try:
        backend.wait_ready()
        supervisor = backend.process.pid
        assert str(write) in os.listdir(f"/proc/{supervisor}/fd")  # the supervisor did inherit it
        _worker, tree = support.managed_children(supervisor)
        assert support.tree_inherited_descriptors(tree) == []
        backend.process.send_signal(signal.SIGTERM)
        assert backend.wait_exit() == 0, backend.text()[-4000:]
        assert _gone(tree)
    finally:
        os.close(read)


@needs_runtime
def test_a_killed_worker_takes_its_group_along_and_is_not_restarted(tmp_path, spawned):  # noqa: F811
    base = tmp_path.resolve()
    backend = support.start(spawned, base)
    worker = backend.wait_ready()["worker"]
    # #1211: the supervisor starts the plugin tree; the worker starts no Cordis child of its own.
    assert not any("dist/src/bootstrap.js" in command or "dist/src/tree_process.js" in command
                   for command in support.group_members(worker))
    tree = support.managed_children(backend.process.pid)[1]
    os.kill(worker, signal.SIGKILL)
    assert backend.wait_exit() == 128 + signal.SIGKILL
    assert _gone(tree)  # killed and reaped before the supervisor exited
    assert backend.exit_record("seraph_managed_exit")["reason"] == "worker_killed"
    wait_until_blocking(lambda: support.group_members(worker) == [], what="the worker's group to be empty")
    assert not backend.ready_file.exists()
    with runtime_workspace_owner(base / "workspace"):
        pass


@needs_runtime
def test_an_idle_worker_notices_at_once_that_its_tree_died(tmp_path, spawned):  # noqa: F811
    """#1211: the worker reads its channel at all times. With no call in flight, a killed tree (one that had
    answered its hello) is noticed straight away: the worker stops in order with plugin_tree_lost (77), and the
    supervisor then exits 76 with why the tree ended. Nothing waits for a next call to find out."""
    base = tmp_path.resolve()
    backend = support.start(spawned, base)
    worker = backend.wait_ready()["worker"]
    # The tree served: the boot (which ends before the backend is ready) did not end blocked.
    assert "Cordis blocked at boot" not in backend.text(), backend.text()[-4000:]
    tree = support.managed_children(backend.process.pid)[1]
    os.kill(tree, signal.SIGKILL)
    assert backend.wait_exit() == 76
    assert backend.exit_record("seraph_managed_exit")["reason"] == "plugin_tree_crashed"
    assert backend.exit_record("seraph_worker_exit")["exit"] == "plugin_tree_lost"
    wait_until_blocking(lambda: support.group_members(worker) == [], what="the worker's group to be empty")
    with runtime_workspace_owner(base / "workspace"):
        pass


@needs_runtime
def test_a_killed_supervisor_leaves_no_worker_and_no_lease(tmp_path, spawned):  # noqa: F811
    """A supervisor killed outright cannot stop anything (#1211): the worker sees parent loss and stops in order,
    and the plugin tree, which shares only the channel with it, then sees its channel end and exits too."""
    base = tmp_path.resolve()
    backend = support.start(spawned, base)
    worker = backend.wait_ready()["worker"]
    tree = support.managed_children(backend.process.pid)[1]
    backend.process.kill()
    backend.wait_exit()
    wait_until_blocking(lambda: support.group_members(worker) == [] and _gone(tree),
                        what="the orphaned worker and tree to stop by themselves",
                        state=lambda: backend.text()[-2000:], bound=120.0)
    record = backend.exit_record("seraph_worker_exit")
    # The worker learns of its parent's loss on its stdin and may first see its session end; both are its
    # orderly stop, with the lease released last.
    assert record["exit"] in {"parent_lost", "plugin_tree_lost"} and record["workspace_lock"] == "released"
    # The stale ready file belongs to the dead supervisor; the next start replaces it.
    again = support.start(spawned, base)
    assert again.worker() != worker and again.wait_ready()["supervisor"] == again.process.pid
    again.process.send_signal(signal.SIGTERM)
    assert again.wait_exit() == 0


@needs_runtime
def test_a_second_interrupt_kills_a_worker_that_does_not_stop(tmp_path, spawned):  # noqa: F811
    backend = support.start(spawned, tmp_path.resolve())
    worker = backend.wait_ready()["worker"]
    os.kill(worker, signal.SIGSTOP)  # it can no longer answer

    def interrupted() -> bool:
        backend.process.send_signal(signal.SIGINT)  # pending equal signals merge, so it may take more than two
        return backend.process.poll() is not None
    wait_until_blocking(interrupted, what="the supervisor to kill its worker")
    assert backend.process.returncode == 128 + signal.SIGKILL
    assert backend.exit_record("seraph_managed_exit")["reason"] == "worker_force_killed"
    wait_until_blocking(lambda: support.group_members(worker) == [], what="the worker's group to be empty")


# ------------------------------------------------------------------ the supervisor alone, with a stand-in worker

def _supervise(tmp_path: Path, program: str, *, env=None, arguments=None, prefix=()) -> subprocess.CompletedProcess:
    """managed.js with a stand-in interpreter and an empty launch pipe."""
    worker = tmp_path / "worker"
    worker.write_text(f"#!{sys.executable}\n{program}")
    worker.chmod(0o755)
    reader, writer = os.pipe()
    os.close(writer)
    try:
        # bash moves the pipe to fd 3 and passes nothing else on.
        command = [*prefix, support.NODE, str(support.PACKAGE / "dist/src/managed.js"),
                   *(arguments or [str(worker), str(tmp_path), "-", "stop"])]
        return subprocess.run(["bash", "-c", f"exec env -i \"$@\" 3<&{reader}", "bash",
                               *(f"{name}={value}" for name, value in (env or managed_entry.SUPERVISOR_ENV).items()),
                               *command], pass_fds=(reader,), text=True, capture_output=True, timeout=120, check=False)
    finally:
        os.close(reader)


def _exit_report(result: subprocess.CompletedProcess) -> dict:
    return json.loads(result.stderr.strip().splitlines()[-1])


@needs_runtime
@pytest.mark.parametrize(("env", "arguments", "reason"), [
    ({**managed_entry.SUPERVISOR_ENV, "OPERATOR_AUTH_SECRET": support.SECRET}, None, "managed_env_not_closed"),
    ({**managed_entry.SUPERVISOR_ENV, "WORKSPACE_DIR": "/somewhere"}, None, "managed_env_not_closed"),
    (None, ["python", "/tmp", "-", "stop"], "managed_arguments_invalid"),
    (None, [sys.executable, "/tmp", "-", "stop", "more"], "managed_arguments_invalid"),
    (None, [sys.executable, "/tmp", "-", "maybe"], "managed_arguments_invalid"),
])
def test_the_supervisor_refuses_an_open_environment_or_other_arguments(tmp_path, env, arguments, reason):
    result = _supervise(tmp_path, f"open({str(tmp_path / 'ran')!r}, 'w')", env=env, arguments=arguments)
    assert result.returncode == 64 and _exit_report(result)["reason"] == reason
    assert support.SECRET not in result.stderr and not (tmp_path / "ran").exists()


@needs_runtime
@pytest.mark.skipif(sys.platform != "linux" or shutil.which("bwrap") is None, reason="needs a PID namespace")
def test_the_supervisor_refuses_to_be_pid_1(tmp_path):
    namespace = ("bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid")
    if subprocess.run([*namespace, "true"], capture_output=True, check=False).returncode != 0:
        pytest.skip("this host allows no PID namespace")
    result = _supervise(tmp_path, "", prefix=(*namespace, "--as-pid-1", "env", "-u", "PWD"))  # bwrap sets PWD
    assert result.returncode == 64 and _exit_report(result)["reason"] == "managed_init_required", result


@needs_runtime
@pytest.mark.parametrize(("program", "code", "reason"), [
    # A worker that answers nonsense is told to stop through the end of its stdin.
    ("import os, sys\nos.write(1, b'\\0\\0\\0\\2{}')\nsys.stdin.buffer.read()\n"
     "open(os.path.join(sys.argv[-1], 'stopped'), 'w')", 65, "worker_frame_invalid"),
    ("import os\nos.write(1, b'\\xff\\xff\\xff\\xff')\nimport sys\nsys.stdin.buffer.read()\n"
     "open(os.path.join(sys.argv[-1], 'stopped'), 'w')", 65, "worker_frame_invalid"),
    # #1211: a frame the plugin tree rejects fences the tree, which exits at once. The worker sees its channel end
    # and stops with plugin_tree_lost (77); the supervisor ends with treeLost and why the tree ended.
    ("import os, sys\nos.write(5, b'\\0\\0\\0\\2{}')\nassert os.read(4, 1) == b''\n"
     "open(os.path.join(sys.argv[-1], 'stopped'), 'w')\nsys.exit(77)", 76, "plugin_tree_lost"),
    # Exit 0 without being asked is a lost worker, so systemd restarts it.
    ("import os, sys\nopen(os.path.join(sys.argv[-1], 'stopped'), 'w')", 71, "worker_stopped_unasked"),
    ("import os, sys\nopen(os.path.join(sys.argv[-1], 'stopped'), 'w')\nsys.exit(78)", 78, "worker_failed"),
])
def test_the_supervisors_exit_tells_what_happened_to_its_worker(tmp_path, program, code, reason):
    result = _supervise(tmp_path, program)
    assert (result.returncode, _exit_report(result)["reason"]) == (code, reason), result
    assert (tmp_path / "stopped").exists()


_READY_WORKER = """import json, os, struct, sys
def read():
    size = struct.unpack(">I", sys.stdin.buffer.read(4))[0]
    return json.loads(sys.stdin.buffer.read(size))
frame = read()
answer = {**frame, "kind": "response", "payload": {"state": "ready", "pid": os.getpid(), "workspace_lock": "held",
                                                   "mandatory_ready": False}}
data = json.dumps(answer).encode()
os.write(1, struct.pack(">I", len(data)) + data)
"""


@needs_runtime
def test_a_failed_provider_does_not_take_the_backend_down(tmp_path):
    """The application serves and says which provider failed; only the lease and the listener make it ready."""
    ready = tmp_path / "backend.ready"
    program = _READY_WORKER + ("import time\nwhile not os.path.exists(os.path.join(sys.argv[-1], 'backend.ready')): "
                               "time.sleep(0.01)\nsys.exit(78)")
    result = _supervise(tmp_path, program, arguments=[str(tmp_path / "worker"), str(tmp_path), str(ready), "stop"])
    assert (result.returncode, _exit_report(result)["reason"]) == (78, "worker_failed"), result
    assert '"seraph_managed_ready"' in result.stderr and not ready.exists()


@needs_runtime
def test_a_ready_file_that_cannot_be_written_is_named_and_stops_the_worker(tmp_path):
    program = _READY_WORKER + "sys.stdin.buffer.read()\nopen(os.path.join(sys.argv[-1], 'stopped'), 'w')"
    arguments = [str(tmp_path / "worker"), str(tmp_path), str(tmp_path / "missing" / "backend.ready"), "stop"]
    result = _supervise(tmp_path, program, arguments=arguments)
    assert (result.returncode, _exit_report(result)["reason"]) == (70, "ready_not_recorded"), result
    assert (tmp_path / "stopped").exists()


@needs_runtime
def test_what_a_worker_leaves_in_its_group_is_killed(tmp_path):
    program = ("import os, signal, sys\n"
               "child = os.fork()\n"
               "if child == 0:\n"
               "    signal.signal(signal.SIGTERM, signal.SIG_IGN); signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
               "    os.close(1); os.close(2)\n"
               "    while True: signal.pause()\n"
               "open(os.path.join(sys.argv[-1], 'child'), 'w').write(str(child))\n"
               "os._exit(70)")
    assert _supervise(tmp_path, program).returncode == 70
    child = int((tmp_path / "child").read_text())
    wait_until_blocking(lambda: _gone(child), what="the left-over child to be gone")


# ------------------------------------------------------------------ the launcher step

def _launch(tmp_path: Path, *arguments: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", "-B", str(BACKEND / "managed_entry.py"), *arguments], text=True,
                          capture_output=True, check=False, cwd=tmp_path,
                          env={"PATH": "/nonexistent", "LANG": "C.UTF-8", "CORDIS_NODE_PATH": str(tmp_path / "no-node"), **env})


def test_a_missing_node_starts_the_direct_server_management_only(tmp_path):
    reason_file, ready = tmp_path / "management-only", tmp_path / "backend.ready"
    ready.write_text("stale")
    program = "import json, os; print(json.dumps(dict(os.environ)))"
    result = _launch(tmp_path, "--host", "127.0.0.1", "--port", "8003", "--ready-file", str(ready),
                     "--management-only-file", str(reason_file), "--otherwise", sys.executable, "-c", program,
                     OPERATOR_AUTH_SECRET=support.SECRET, LD_LIBRARY_PATH="/x", PYTHONWARNINGS="default", NODE_OPTIONS="")
    assert result.returncode == 0, result.stderr
    assert "management-only" in result.stderr and "node_missing" in result.stderr
    assert reason_file.read_text() == "node_missing\n" and not ready.exists()
    environment = json.loads(result.stdout)
    environment.pop("__CF_USER_TEXT_ENCODING", None)
    environment.pop("LC_CTYPE", None)
    assert environment == {"PATH": "/nonexistent", "LANG": "C.UTF-8", "CORDIS_NODE_PATH": str(tmp_path / "no-node"),
                           "OPERATOR_AUTH_SECRET": support.SECRET, "SERAPH_MANAGEMENT_ONLY": "node_missing"}


def test_a_slow_node_never_decides_how_seraph_starts(monkeypatch, capsys):
    from src.runtime_plugins import composition
    limits = []

    def probe(_command, *, timeout, **_options):
        limits.append(timeout)
        raise OSError("not startable")

    monkeypatch.setattr(composition.subprocess, "run", probe)
    monkeypatch.setenv("CORDIS_NODE_PATH", sys.executable)
    assert managed_entry.main(["--host", "127.0.0.1", "--port", "8003"]) == 69
    assert limits == [None] and "node_unavailable" in capsys.readouterr().err


def test_without_a_direct_server_a_missing_runtime_is_refused(tmp_path):
    result = _launch(tmp_path, "--host", "0.0.0.0", "--port", "8003")
    assert result.returncode == 69 and "node_missing" in result.stderr and "docker compose build" in result.stderr


def test_the_launch_record_fits_its_pipe_or_the_start_is_refused():
    record = LaunchRecord({"NAME": "v" * 60_000}, "127.0.0.1", 8003)
    reader = managed_entry.launch_pipe(encode_record(record))
    assert managed_serving.read_record(reader) == record
    with pytest.raises(OSError):
        os.fstat(reader)  # read once, then closed
    with pytest.raises(OverflowError):
        managed_entry.launch_pipe(b"x" * 64_000_000)


def test_managed_entry_pins_cordis_legacy_in_the_supervisor_launch_record(monkeypatch, tmp_path):
    """ADR-026 D3 (#1622): launching the Node Cordis supervisor pins its worker to cordis_legacy."""
    from types import SimpleNamespace
    from src.runtime_plugins import composition

    captured: dict = {}

    monkeypatch.setattr(
        composition,
        "reviewed_composition",
        lambda **_kwargs: SimpleNamespace(node=Path("/opt/node"), managed_entrypoint=Path("/opt/managed.js")),
    )

    def fake_become(command, env):
        captured["command"] = command
        captured["env"] = env
        return 0

    opened: list[int] = []

    def fake_launch_pipe(data):
        captured["record"] = decode_record(data)
        reader, writer = os.pipe()
        opened.append(reader)
        os.close(writer)
        return reader

    monkeypatch.setattr(managed_entry, "_become", fake_become)
    monkeypatch.setattr(managed_entry, "launch_pipe", fake_launch_pipe)
    monkeypatch.setattr(managed_entry.os, "dup2", lambda src, _dst: src)
    monkeypatch.setattr(managed_entry.os, "set_inheritable", lambda *_args: None)
    for key in (
        "SERAPH_RUNTIME_COMPOSITION_MODE",
        "RUNTIME_COMPOSITION_MODE",
        "seraph_runtime_composition_mode",
        "runtime_composition_mode",
    ):
        monkeypatch.delenv(key, raising=False)
    try:
        assert managed_entry.main(["--host", "127.0.0.1", "--port", "8003", "--ready-file", str(tmp_path / "r")]) == 0
    finally:
        for fd in opened:
            try:
                os.close(fd)
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
    assert captured["record"].env["SERAPH_RUNTIME_COMPOSITION_MODE"] == "cordis_legacy"
    assert captured["command"][:2] == ["/opt/node", "/opt/managed.js"]
    assert captured["env"] == managed_entry.SUPERVISOR_ENV


@pytest.mark.parametrize("env_key", ["SERAPH_RUNTIME_COMPOSITION_MODE", "RUNTIME_COMPOSITION_MODE"])
def test_managed_entry_refuses_explicit_native_mode_before_touching_ready_file(monkeypatch, tmp_path, capsys, env_key):
    """Explicit non-cordis_legacy mode fails closed before unlinking ready_file or spawning Node."""
    from src.runtime_plugins import composition

    ready_file = tmp_path / "backend.ready"
    ready_file.write_text("existing", encoding="utf-8")
    for key in (
        "SERAPH_RUNTIME_COMPOSITION_MODE",
        "RUNTIME_COMPOSITION_MODE",
        "seraph_runtime_composition_mode",
        "runtime_composition_mode",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(env_key, "  NATIVE ")

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("should not be called when explicit mode is native")

    monkeypatch.setattr(composition, "reviewed_composition", fail_if_called)
    monkeypatch.setattr(managed_entry, "launch_pipe", fail_if_called)
    monkeypatch.setattr(managed_entry, "_become", fail_if_called)
    assert managed_entry.main(["--host", "127.0.0.1", "--port", "8003", "--ready-file", str(ready_file)]) == managed_entry.EXIT_USAGE
    assert "native" in capsys.readouterr().err
    assert ready_file.read_text(encoding="utf-8") == "existing"


@pytest.mark.parametrize("data", [
    b"", b"{", b"[]", b'{"schema":"seraph.managed-launch.v1"}',
    b'{"schema":"other","env":{},"host":"127.0.0.1","port":1}',
    b'{"schema":"seraph.managed-launch.v1","env":{"A":1},"host":"127.0.0.1","port":1}',
    b'{"schema":"seraph.managed-launch.v1","env":{"LD_PRELOAD":"x"},"host":"127.0.0.1","port":1}',
    b'{"schema":"seraph.managed-launch.v1","env":{"A":"x\\u0000y"},"host":"127.0.0.1","port":1}',
    b'{"schema":"seraph.managed-launch.v1","env":{"A=B":"x"},"host":"127.0.0.1","port":1}',
    b'{"schema":"seraph.managed-launch.v1","env":{},"host":"127.0.0.1","port":true}',
    b'{"schema":"seraph.managed-launch.v1","env":{},"host":"127.0.0.1","port":0}',
])
def test_a_malformed_launch_record_is_refused(data):
    with pytest.raises(LaunchRecordInvalid, match="^launch_record_[a-z_]+$"):
        decode_record(data)


def test_a_launch_record_comes_only_through_a_pipe(tmp_path):
    (tmp_path / "record").write_bytes(encode_record(LaunchRecord({}, "127.0.0.1", 8003)))
    descriptor = os.open(tmp_path / "record", os.O_RDONLY)
    try:
        with pytest.raises(LaunchRecordInvalid, match="launch_record_not_a_pipe"):
            managed_serving.read_record(descriptor)
    finally:
        os.close(descriptor)


# ------------------------------------------------------------------ mirrors between the two languages

def test_the_supervisors_worker_launch_matches_the_worker_entry():
    text = (SOURCE / "worker_host.ts").read_text()
    program = re.search(r'export const WORKER_BOOTSTRAP = (".*");', text)[1]
    assert json.loads(program) == WORKER_BOOTSTRAP
    assert f"LAUNCH_FD = {managed_serving.LAUNCH_FD};" in text
    block = text[text.index("env: { "):text.index("};\n", text.index("env: { "))]
    names = set(re.findall(r"\b([A-Z][A-Z_]+): ", block))
    assert names == {"SERAPH_WORKER_PARENT_PID", "SERAPH_SETTINGS_ENV_FILE", LAUNCH_FD_ENV, "PATH", "LANG", "TZ"}
    assert names <= set(WORKER_ENV)
    sent = {"SERAPH_WORKER_PARENT_PID": "42", "SERAPH_SETTINGS_ENV_FILE": "", LAUNCH_FD_ENV: "3",
            "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC"}
    assert _env_problem(sent, platform=None) is None
    assert _env_problem({**sent, LAUNCH_FD_ENV: "4"}, platform=None) == ("worker_env_invalid", [LAUNCH_FD_ENV])
    allowed = re.search(r"ALLOWED_ENV.*Object\.freeze\(\[('LANG', 'TZ'),", (SOURCE / "managed.ts").read_text())
    assert allowed and set(re.findall(r"'(\w+)'", allowed[1])) == set(managed_entry.SUPERVISOR_ENV)


def test_droppable_bundles_agree_with_the_trust_table_and_the_child():
    apps = {name for name in trust.DOMAIN_BUNDLES.values() if name in DROPPABLE_BUNDLES}
    assert apps == set(DROPPABLE_BUNDLES)
    for bundle, plugins in DROPPABLE_BUNDLES.items():
        assert set(plugins) == {domain for domain, name in trust.DOMAIN_BUNDLES.items() if name == bundle}
    text = (SOURCE / "composition.ts").read_text()
    table = text[text.index("export const DROPPABLE_BUNDLES"):]
    rows = re.findall(r"^  '([a-z-]+)': \[([^\]]*)\],$", table[:table.index("});")], re.M)
    assert {name: tuple(re.findall(r"'([^']+)'", value)) for name, value in rows} == DROPPABLE_BUNDLES
    assert [name for name, _ in rows] == list(DROPPABLE_BUNDLES)


# ------------------------------------------------------------------ the profile-scoped child

@needs_runtime
def test_only_a_profile_that_drops_a_bundle_changes_the_composition():
    reviewed = reviewed_composition(node_path=Path(support.NODE))
    default = scoped_composition(reviewed, None)
    assert default.dropped == ("seraph-coach",)
    for name in ("local", "prod"):
        assert scoped_composition(reviewed, PROFILES[name].bundles) == default
    headless = scoped_composition(reviewed, PROFILES["headless"].bundles)
    dropped = {"seraph.settings.v1", "seraph.http.v1", "seraph.websocket.v1", "seraph.observer.v1", "seraph.coach.v1"}
    assert headless.dropped == ("seraph-cockpit", "seraph-edge", "seraph-coach")
    assert [spec["id"] for spec in headless.profile["plugins"]] == [
        spec["id"] for spec in reviewed.profile["plugins"] if spec["id"] not in dropped]
    assert set(headless.plugin_digests) == set(reviewed.plugin_digests) - dropped
    assert headless.composition_digest != reviewed.composition_digest
    assert headless.package_digest == reviewed.package_digest
    assert headless.child_argv[-1] == "--drop=seraph-cockpit,seraph-edge,seraph-coach" and len(reviewed.child_argv) == 2


@needs_runtime
async def test_the_headless_child_composes_no_cockpit_or_edge_plugin(monkeypatch):
    from src.runtime_plugins import profiles
    from src.runtime_plugins.bridge import CordisHost
    monkeypatch.setattr(profiles, "_booted", ComposedProfile(PROFILES["headless"], "explicit", (), False))
    host = CordisHost(node_path=Path(support.NODE))
    try:
        assert await host.start() is True, host.reason
        composed = {plugin["id"] for plugin in host._plugins}
        assert "seraph.channels.v1" in composed and "seraph.state.v1" in composed
        assert composed == set(KNOWN_PLUGINS) & {spec["id"] for spec in host.reviewed.profile["plugins"]}
        assert composed.isdisjoint({"seraph.settings.v1", "seraph.http.v1", "seraph.websocket.v1", "seraph.observer.v1"})
    finally:
        await host.stop()


@needs_runtime
@pytest.mark.parametrize("scope", ["--drop=", "--drop=seraph-core", "--drop=seraph-edge,seraph-cockpit",
                                   "--drop=seraph-edge,seraph-edge", "seraph-edge"])
def test_the_child_refuses_any_other_scope(scope):
    reviewed = reviewed_composition(node_path=Path(support.NODE))
    reader, writer = os.pipe()  # stays open: an accepted scope would wait for its first frame
    try:
        result = subprocess.run([*reviewed.child_argv, scope], cwd=reviewed.root, env=managed_entry.SUPERVISOR_ENV,
                                stdin=reader, capture_output=True, text=True, timeout=120, check=False)
    finally:
        os.close(reader)
        os.close(writer)
    assert result.returncode == 1 and "fenced" in result.stderr and result.stdout == ""


# ------------------------------------------------------------------ how a failed start or stop is named

def test_a_workspace_that_cannot_be_owned_is_named_as_such():
    from src.workspace.production import ProductionWorkspaceError
    from src.workspace.state_registry import UnsupportedWorkspaceEntryError
    for error in (ProductionWorkspaceError("x"), UnsupportedWorkspaceEntryError("a symlinked root")):
        assert managed_serving._startup_failure(error).name == "workspace_lock_unavailable"


@pytest.mark.parametrize(("held", "lease"), [(False, "released"), (True, "held")])
async def test_a_failed_shutdown_is_reported_with_the_state_of_the_lease(monkeypatch, caplog, held, lease):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from fastapi import FastAPI
    from src.runtime_plugins.worker_entry import WorkerExit

    @asynccontextmanager
    async def composition(app):
        app.state.provider_worker = None
        yield
        raise RuntimeError("the last step failed")

    async def nothing(*_args):
        return SimpleNamespace(ack=None)

    monkeypatch.setattr("src.app.create_app", FastAPI)
    monkeypatch.setattr("src.runtime_plugins.application.compose_application", composition)
    monkeypatch.setattr("src.workspace.production.runtime_workspace_owner_held", lambda: held)
    session = SimpleNamespace(serve=nothing, drain=nothing)
    report: dict = {}
    with pytest.raises(WorkerExit) as failed:
        await managed_serving.serve_application(
            LaunchRecord({}, "127.0.0.1", support.free_port()), open_session=lambda _worker: session, stop=asyncio.Event(),
            stop_reason=[], request_stop=lambda *_reason: None, outbox=SimpleNamespace(flush=nothing), report=report)
    assert failed.value.reason_code == "worker_application_stop_failed" and report["workspace_lock"] == lease
    assert "the last step failed" in caplog.text and managed_serving.managed_listener() is None


# ------------------------------------------------------------------ manage.sh

def _manage(tmp_path: Path, body: str, **ambient: str) -> subprocess.CompletedProcess:
    (tmp_path / "pids").mkdir(exist_ok=True)
    lines = ["set -u", "export SERAPH_MANAGE_SOURCE_ONLY=true", f"source {shlex.quote(str(BACKEND.parent / 'manage.sh'))}",
             "PROG_NAME=./manage.sh", "ENV=dev", f"LOCAL_BACKEND_PID_FILE={shlex.quote(str(tmp_path / 'pids/local.pid'))}",
             f"HOST_VENV_PYTHON={shlex.quote(sys.executable)}", "LOCAL_BACKEND_PORT=8004 LOCAL_FRONTEND_PORT=3001",
             f"LOCAL_WORKSPACE_DIR={shlex.quote(str(tmp_path / 'ws'))} LOCAL_LLM_LOG_DIR=/logs LOCAL_UV_CACHE_DIR=/uv",
             "LOCAL_DEFAULT_MODEL=model", body]
    return subprocess.run(["bash", "-c", "\n".join(lines)], text=True, capture_output=True, check=False,
                          env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LANG": "C.UTF-8",
                               **ambient})


def test_the_local_backend_gets_the_env_file_and_nothing_else_of_the_shell(tmp_path):
    env_file = tmp_path / ".env.dev"
    env_file.write_text(f"OPERATOR_AUTH_SECRET={support.SECRET}\nLD_PRELOAD=/no\nPYTHONPATH=/no\nWORKSPACE_DIR=/other\n")
    body = (f"ENV_FILE={shlex.quote(str(env_file))}\nset -a; source \"$ENV_FILE\"; unset LD_PRELOAD PYTHONPATH; set +a\n"
            "local_backend_env\n"
            f"host_exec {shlex.quote(sys.executable)} -c 'import json, os; print(json.dumps(dict(os.environ)))'")
    # What the launcher itself checked or reads stays the same for the backend, also from the shell.
    used = {"CORDIS_NODE_PATH": "/opt/node", "COMPOSITION_PROFILE": "headless", "DEPLOYMENT_ENVIRONMENT": "development"}
    result = _manage(tmp_path, body, UNRELATED_TOKEN="leak", AWS_SECRET_ACCESS_KEY="leak", TMPDIR=str(tmp_path), **used)
    assert result.returncode == 0, result.stderr
    environment = json.loads(result.stdout)
    assert "leak" not in environment.values() and not {"LD_PRELOAD", "PYTHONPATH"} & environment.keys()
    assert environment["OPERATOR_AUTH_SECRET"] == support.SECRET and used.items() <= environment.items()
    assert environment["WORKSPACE_DIR"] == str(tmp_path / "ws") and environment["SERAPH_LAUNCHER_ENV_FILE"] == ".env.dev"
    assert environment["BACKEND_BIND_HOST"] == "127.0.0.1" and environment["SERAPH_MANAGEMENT_ONLY"] == ""
    assert environment["PATH"].startswith(str(BACKEND / ".venv/bin:")) and environment["TMPDIR"] == str(tmp_path)


@needs_runtime
def test_local_up_and_down_run_the_managed_backend(tmp_path):
    """The real ``./manage.sh -e dev local up|status|down`` in a copy of the checkout, with a stand-in dev server."""
    local = support.LocalInstall(tmp_path.resolve())
    try:
        up = local.run("up")
        assert up.returncode == 0 and "Local stack is running" in up.stdout, (up, local.log())
        supervisor = int(local.pid_file.read_text())
        ready = json.loads(local.pid_file.with_suffix(".ready").read_text())
        assert ready["supervisor"] == supervisor
        worker, table = ready["worker"], support.processes()
        assert "dist/src/managed.js" in table[supervisor][2] and table[worker][:2] == (supervisor, worker)
        tree = support.managed_children(supervisor)[1]
        assert local.health() == 200
        assert f"running (PID {supervisor})" in local.run("status").stdout
        assert "already running" in local.run("up").stdout and int(local.pid_file.read_text()) == supervisor
    finally:
        down = local.run("down")
    assert down.returncode == 0 and "SIGKILL" not in down.stdout, (down, local.log())
    assert _gone(supervisor) and support.group_members(worker) == [] and _gone(tree)
    # `down` signals every process of the stack; the tree ignores the stop signals, so it is not a crashed tree.
    assert "plugin_tree_crashed" not in local.log(), local.log()
    assert not local.pid_file.exists() and not local.pid_file.with_suffix(".ready").exists()
    with runtime_workspace_owner(local.workspace):
        pass
    assert support.SECRET not in up.stdout + up.stderr + local.log()


@pytest.mark.parametrize("function", ["local_backend_argv", "host_backend_argv"])
def test_both_launchers_start_the_managed_entry_unless_the_runtime_is_missing(tmp_path, function):
    show = f"{function}\nprintf '%s\\n' \"${{HOST_BACKEND_ARGV[@]}}\""
    native = _manage(tmp_path, show).stdout.splitlines()
    managed = _manage(tmp_path, f"SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy\n{show}").stdout.splitlines()
    direct = _manage(tmp_path, f"MANAGEMENT_ONLY_REASON=node_missing\n{show}").stdout.splitlines()
    assert native[1:4] == ["-B", "-m", "src.runtime_plugins.managed_serving"]
    assert managed[1:4] == ["-I", "-B", str(BACKEND / "managed_entry.py")]
    assert managed[4:8][:2] == ["--host", "127.0.0.1"]
    assert direct[1:4] == ["-B", "-m", "src.runtime_plugins.management_serving"] and managed[managed.index("--otherwise") + 1:] == direct


@pytest.mark.parametrize(("supervisor", "ready"), [("$$", "ready"), ("1", "pid_only"), ("", "pid_only")])
def test_the_ready_file_counts_only_for_the_process_in_the_pid_file(tmp_path, supervisor, ready):
    """lsof cannot see the worker's listener on Linux, so the supervisor's own answer decides."""
    body = ("pids_listening_on_port() { :; }\necho $$ >\"$LOCAL_BACKEND_PID_FILE\"\n"
            + (f"echo '{{\"supervisor\":'{supervisor}',\"worker\":5,\"state\":\"ready\"}}' "
               ">\"${LOCAL_BACKEND_PID_FILE%.pid}.ready\"\n" if supervisor else "")
            + "service_readiness \"$LOCAL_BACKEND_PID_FILE\" 1 backend")
    assert _manage(tmp_path, body).stdout.strip() == ready


def test_a_port_is_busy_even_when_lsof_cannot_name_its_owner(tmp_path):
    import socket
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        busy = _manage(tmp_path, f"lsof() {{ return 1; }}\nrequire_free_port {port} Backend")
    free = _manage(tmp_path, f"lsof() {{ return 1; }}\nrequire_free_port {port} Backend; echo free")
    assert busy.returncode == 1 and "already in use" in busy.stderr
    assert free.stdout.strip() == "free"


# ------------------------------------------------------------------ containers

@pytest.mark.parametrize("name", ["dev", "prod"])
def test_both_compose_backends_run_the_managed_entry_under_an_init(name):
    import yaml
    service = yaml.safe_load((BACKEND.parent / f"docker-compose.{name}.yaml").read_text())["services"][f"backend-{name}"]
    assert service["init"] is True and service["stop_grace_period"] == "90s"
    # `exec`: the supervisor takes the shell's place, so the init's signal reaches it.
    assert service["command"][-1].strip().endswith(
        "&& exec .venv/bin/python -I -B managed_entry.py --host 0.0.0.0 --port 8003")


def test_the_lease_is_locked_on_a_file_that_already_exists(tmp_path, monkeypatch):
    """Docker Desktop: a lock on the descriptor that created the file is not seen by other processes."""
    from src.workspace import production
    lock = tmp_path.resolve() / ".seraph-workspace-maintenance.lock"
    created, locked, real_open, real_flock = set(), [], os.open, production.fcntl.flock

    def opened(path, flags, *rest, **options):
        descriptor = real_open(path, flags, *rest, **options)
        if Path(path) == lock:
            (created.add if flags & os.O_CREAT else created.discard)(descriptor)
        return descriptor

    def flocked(descriptor, operation):
        locked.append(descriptor in created)
        return real_flock(descriptor, operation)

    monkeypatch.setattr(production.os, "open", opened)
    monkeypatch.setattr(production.fcntl, "flock", flocked)
    with runtime_workspace_owner(tmp_path.resolve()):
        assert lock.exists()
    assert locked and not any(locked)


# ------------------------------------------------------------------ the local no-login bind check

@pytest.mark.parametrize(("host", "environ", "accepted"), [
    ("127.0.0.1", {}, True), ("::1", {"FORWARDED_ALLOW_IPS": "127.0.0.1,::1"}, True), ("0.0.0.0", {}, False),
    ("127.0.0.1", {"FORWARDED_ALLOW_IPS": "*"}, False)])
def test_local_no_login_judges_the_managed_listener_itself(monkeypatch, host, environ, accepted):
    from config.settings import settings
    from src.auth.service import local_bind_error
    monkeypatch.setattr(settings, "backend_bind_host", "127.0.0.1")
    monkeypatch.setattr("sys.argv", ["worker.py", str(BACKEND)])
    assert "uvicorn command line" in local_bind_error(None, environ)  # not managed
    monkeypatch.setattr(managed_serving, "_listener", (host, 8003))
    assert (local_bind_error(None, environ) is None) is accepted
