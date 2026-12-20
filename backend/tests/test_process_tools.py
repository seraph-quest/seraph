from __future__ import annotations

import asyncio
import errno
import gc
import json
import os
import resource
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.settings import settings
from src.agent.session import session_manager
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.audit.repository import audit_repository
from src.tools.audit import wrap_tools_for_audit
from src.tools import process_tools as process_tools_module
from src.tools import process_limit_bootstrap as bootstrap_module
from src.tools.filesystem_tool import read_file
from src.tools.process_tools import (
    _ProcessDescendantIdentity,
    _ProcessLeaderIdentity,
    SessionProcessCleanupError,
    list_processes,
    process_runtime_manager,
    read_process_output,
    run_command,
    start_process,
    stop_process,
)
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

# Every test here reaches the database (#1222).
pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture(autouse=True)
def reset_process_runtime(tmp_path_factory, monkeypatch):
    # Commands run against an OS-enforced view of the whole workspace top
    # level (#1103), so one test's stray root-level entry (a link pointing
    # outside, a FIFO) must not leak into the next: every test gets a
    # private workspace.
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path_factory.mktemp("workspace").resolve()))
    process_runtime_manager.reset_for_tests()
    yield
    process_runtime_manager.reset_for_tests()


def _write_script(name: str, body: str) -> str:
    root = Path(settings.workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    script_path = root / name
    script_path.write_text(textwrap.dedent(body), encoding="utf-8")
    return script_path.name


def _write_workspace_file(name: str, body: str) -> str:
    root = Path(settings.workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    file_path = root / name
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(body, encoding="utf-8")
    return name


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("git", subcommand)
        for subcommand in (("fetch",), ("push",), ("pull",), ("clone",), ("remote",), ("submodule",))
    ]
    + [
        ("npm", subcommand)
        for subcommand in (("install",), ("ci",), ("update",), ("publish",), ("pack",), ("link",))
    ]
    + [
        ("uv", subcommand)
        for subcommand in (("sync",), ("add",), ("remove",), ("pip",), ("tool",), ("lock",))
    ]
    + [
        ("git", ("-c", "remote.origin.url=https://example.invalid/repo.git", "status")),
        ("git", ("--upload-pack", "ssh", "status")),
        ("npm", ("--registry=https://registry.example.invalid", "--version")),
        ("uv", ("--index-url", "https://pypi.example.invalid/simple", "--version")),
    ],
)
def test_process_runtime_rejects_network_capable_package_operations(command, args):
    with pytest.raises(ValueError, match="network|blocked"):
        process_runtime_manager.run_command(command=command, args_json=json.dumps(list(args)))


def test_process_runtime_allows_local_git_status(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    result = process_runtime_manager.run_command(command="git", args_json=json.dumps(["status", "--short"]))
    assert result["exit_code"] == 128  # no repository; the command was admitted locally


def test_process_runtime_allows_git_identity_config_but_not_arbitrary_config(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    result = process_runtime_manager.run_command(
        command="git",
        args_json=json.dumps(["-c", "user.name=Seraph", "-c", "user.email=seraph@example.invalid", "status"]),
    )
    assert result["exit_code"] == 128
    with pytest.raises(ValueError, match="network-capable config"):
        process_runtime_manager.run_command(
            command="git",
            args_json=json.dumps(["-c", "alias.sync=!curl https://example.invalid", "status"]),
        )


@pytest.mark.parametrize(
    "args",
    [
        ["diff", "--no-index", "/etc/hostname", "/etc/hosts"],
        ["diff", "--no-index", "../outside", "inside"],
        ["diff", "--no-index", "--", "/etc/hosts", "inside"],
        ["-C/", "status"],
    ],
)
def test_process_runtime_rejects_git_external_path_operands_before_child(
    tmp_path,
    monkeypatch,
    args,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(
        process_tools_module.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("external Git path reached child process"),
    )

    with pytest.raises(ValueError, match="git path argument"):
        process_runtime_manager.run_command(command="git", args_json=json.dumps(args))


def test_process_runtime_allows_git_relative_no_index_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "left.txt").write_text("left\n", encoding="utf-8")
    (repository / "right.txt").write_text("right\n", encoding="utf-8")

    result = process_runtime_manager.run_command(
        command="git",
        args_json=json.dumps(["diff", "--no-index", "left.txt", "right.txt"]),
        cwd="repository",
    )

    assert result["exit_code"] == 1
    assert "left.txt" in result["stdout"]
    assert "right.txt" in result["stdout"]


@pytest.mark.parametrize(
    ("contents", "nul_mode"),
    [(b"safe.txt\n", False), (b"safe.txt\x00", True)],
)
def test_process_runtime_validates_git_pathspec_file_entries_and_preserves_safe_paths(
    tmp_path,
    monkeypatch,
    contents,
    nul_mode,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "safe.txt").write_text("safe\n", encoding="utf-8")
    (repository / "pathspecs").write_bytes(contents)
    process_tools_module.subprocess.run(
        ["git", "init", "--initial-branch", "main"],
        cwd=repository,
        check=True,
        capture_output=True,
    )

    args = ["add", "--pathspec-from-file", "pathspecs"]
    if nul_mode:
        args.append("--pathspec-file-nul")
    result = process_runtime_manager.run_command(
        command="git",
        args_json=json.dumps(args),
        cwd="repository",
    )

    assert result["exit_code"] == 0
    assert (repository / ".git" / "index").is_file()


@pytest.mark.parametrize(
    "entry",
    ["../../outside.txt", "/etc/hosts", ".env"],
)
def test_process_runtime_rejects_git_pathspec_file_traversal_absolute_and_secret_entries(
    tmp_path,
    monkeypatch,
    entry,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "pathspecs").write_text(entry + "\n", encoding="utf-8")
    if entry == ".env":
        (repository / entry).write_text("SERAPH_SECRET=blocked\n", encoding="utf-8")

    monkeypatch.setattr(
        process_tools_module.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("pathspec file policy reached child process"),
    )
    with pytest.raises(ValueError, match="pathspec"):
        process_runtime_manager.run_command(
            command="git",
            args_json=json.dumps(["add", "--pathspec-from-file", "pathspecs"]),
            cwd="repository",
        )


def test_read_file_bounds_bytes_before_decoding(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    path = tmp_path / "large-output.txt"
    path.write_bytes(b"x" * (process_tools_module._PROCESS_OUTPUT_BYTES * 2))

    result = read_file(path.name)

    assert len(result.encode("utf-8")) <= 1 * 1024 * 1024
    assert "...[truncated]..." in result


def test_foreground_process_pipe_capture_is_bounded_before_return(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    script = tmp_path / "large-pipe-output.py"
    script.write_text("import sys\nsys.stdout.write('x' * (2 * 1024 * 1024))\n", encoding="utf-8")

    result = process_runtime_manager.run_command(
        command="python3",
        args_json=json.dumps([script.name]),
        timeout_seconds=5,
    )

    assert result["exit_code"] == 0
    assert len(result["stdout"].encode("utf-8")) <= process_tools_module._PROCESS_OUTPUT_BYTES


def test_bounded_pipe_capture_finish_does_not_wait_for_a_held_write_end():
    """#1234: finish() returns while another holder keeps the pipe open.

    This pins the capture contract directly. The regression guards for the
    original defect are the two descendant-held-pipe ``run_command`` tests:
    the old drain's buffered ``read(64 KiB)`` never surfaced this partial
    chunk before EOF, so against the old code this test fails earlier.
    """
    read_fd, write_fd = os.pipe()
    # The same ``BufferedReader`` type that ``Popen`` hands the capture.
    stream = os.fdopen(read_fd, "rb")
    capture = process_tools_module._BoundedPipeCapture(stream, limit=4)
    finished = threading.Event()
    try:
        os.write(write_fd, b"prefix-beyond-limit")
        wait_until_blocking(lambda: capture.truncated, what="the drain reading the first chunk")
        # ``write_fd`` stays open, so the pipe never reaches EOF here.
        finisher = threading.Thread(target=lambda: (capture.finish(timeout=0), finished.set()), daemon=True)
        finisher.start()
        wait_until_blocking(finished.is_set, what="finish() returning while the write end is held")
        wait_until_blocking(lambda: capture.done, what="the stopped drain ending")
        assert stream.closed
        assert capture.text() == "pref"
    finally:
        os.close(write_fd)


def test_run_command_success():
    script_name = _write_script(
        "wave1_process_echo.py",
        """
        print("guardian process ready")
        """,
    )

    result = run_command(
        command="python3",
        args_json=f'["{script_name}"]',
    )

    assert "guardian process ready" in result


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _release_parked_reader(fifo: Path, pid_file: Path) -> None:
    """Open and close the write end once the descendant is parked reading.

    Gives up without error when the descendant is already gone (its own
    liveness alarm fired), so a failing assertion is not masked by a hang.
    """

    def descendant_gone() -> bool:
        return pid_file.exists() and pid_file.read_text() != "" and not _pid_alive(int(pid_file.read_text()))

    def open_writer() -> int | bool | None:
        try:
            return os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            if error.errno == errno.ENXIO:  # no reader: not parked yet, or gone
                return True if descendant_gone() else None
            raise

    opened = wait_until_blocking(open_writer, what=f"descendant parked reading {fifo.name}")
    if opened is not True:
        os.close(opened)


# A descendant that holds the inherited stdout/stderr pipes until the test
# releases it. ``alarm`` is only its liveness bound: if the test never
# releases it (a regression that waits for the pipes), it dies after 10 s
# instead of hanging the run.
_PARKED_DESCENDANT = (
    "import os,pathlib,signal,sys; {setsid}"
    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); signal.alarm(10); "
    "open(sys.argv[2]).read(); signal.alarm(0); pathlib.Path(sys.argv[3]).write_text('survived')"
)


# A descendant that holds the inherited stdout/stderr pipes and a reader of
# ``state/held.fifo`` (opened non-blocking) for as long as it lives, then
# reports ready on a pipe its parent passed it. The host proves it gone when
# opening the FIFO for writing finds no reader (ENXIO): read, never timed.
_HELD_DESCENDANT = (
    "import os,signal,sys; {setsid}"
    "os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK); os.write(int(sys.argv[2]), b'r'); signal.pause()"
)


def _held_descendant_leader(name: str, *, setsid: bool, then: str) -> str:
    """A leader that starts the held descendant, waits until it is ready, publishes that, then ``then``."""
    descendant = _HELD_DESCENDANT.format(setsid="os.setsid(); " if setsid else "")
    return _write_script(
        name,
        f"""
        import os
        import signal
        import subprocess
        import sys

        ready_read, ready_write = os.pipe()
        subprocess.Popen(
            [sys.executable, "-c", {descendant!r}, "state/held.fifo", str(ready_write)],
            stdout=sys.stdout,
            stderr=sys.stderr,
            pass_fds=(ready_write,),
        )
        os.close(ready_write)
        assert os.read(ready_read, 1) == b"r"
        open("state/leader-ready.tmp", "w").close()
        os.replace("state/leader-ready.tmp", "state/leader-ready")
        {then}
        """,
    )


def _fifo_has_reader(fifo: Path) -> bool:
    try:
        descriptor = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ENXIO:
            return False
        raise
    os.close(descriptor)
    return True


def _sandbox_here() -> None:
    """Skip (or fail under the CI flag) on the test thread when this host has no OS sandbox (#1103).

    Tests that launch from a worker thread call this first: a skip raised in
    that thread would only lose the result.
    """
    process_tools_module._require_sandbox_posture()


def _held_state() -> Path:
    # Commands cannot create entries at the read-only workspace top level
    # (#1103), so the shared files live in a subfolder the host made.
    state = Path(settings.workspace_dir) / "state"
    state.mkdir()
    os.mkfifo(state / "held.fifo")
    return state


def test_run_command_timeout_does_not_wait_for_descendant_held_pipes(monkeypatch):
    """A timeout returns although a setsid descendant still holds the pipes, and the sandbox kills it.

    Before the OS sandbox (#1103) the detached descendant escaped the group
    and cleanup was ``unknown``; its pid namespace now ends with the
    command, so cleanup is ``stopped`` and the worker root is reclaimed.
    """
    _sandbox_here()
    state = _held_state()
    script_name = _held_descendant_leader("wave_process_orphaned_pipe.py", setsid=True, then="signal.pause()")
    # The run's deadline passes exactly when the test says so: once the
    # descendant is ready, the manager's clock jumps past it.
    expired = threading.Event()
    real_clock = process_tools_module.time
    monkeypatch.setattr(process_tools_module, "time", SimpleNamespace(
        monotonic=lambda: real_clock.monotonic() + (10_000.0 if expired.is_set() else 0.0),
        sleep=real_clock.sleep,
    ))
    outcome = {}
    runner = threading.Thread(target=lambda: outcome.update(result=process_runtime_manager.run_command(
        command="python3", args_json=f'["{script_name}"]', timeout_seconds=300)))
    runner.start()
    try:
        wait_until_blocking((state / "leader-ready").exists, what="the leader seeing its descendant ready")
        assert _fifo_has_reader(state / "held.fifo"), "the descendant is not holding its reader"
    finally:
        expired.set()
        runner.join()
    result = outcome["result"]
    assert result["timed_out"] is True
    assert result["cleanup_status"] == "stopped"
    assert result["worker_root"] is None
    assert not _fifo_has_reader(state / "held.fifo"), "the setsid descendant outlived the timeout"


def test_run_command_descendant_dies_when_the_parent_exits():
    """The pid namespace ends with its command: no same-group descendant outlives the leader (#1103).

    Before the OS sandbox the descendant kept the pipes and the run timed out
    with ``unknown`` cleanup; now the leader's exit tears the namespace down,
    the pipes close and the command simply finishes.
    """
    state = _held_state()
    script_name = _held_descendant_leader(
        "wave_process_parent_exits_same_group.py", setsid=False,
        then='open("state/parent-exited.marker", "w").write("parent-exited")')
    result = process_runtime_manager.run_command(
        command="python3",
        args_json=f'["{script_name}"]',
        timeout_seconds=300,
    )
    assert result["timed_out"] is False and result["exit_code"] == 0, result
    assert (state / "leader-ready").is_file() and (state / "parent-exited.marker").is_file()
    # Pipe EOF came from the descendant's exit; its FIFO descriptor closes in
    # the same exit, possibly a moment later: wait on that cause.
    wait_until_blocking(lambda: not _fifo_has_reader(state / "held.fifo"),
                        what="the same-group descendant ending with its leader")


def test_run_command_cancel_event_kills_in_flight_process_within_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    script_name = _write_script(
        "wave_process_cancellation.py",
        """
        import pathlib
        import time
        pathlib.Path("state/cancel-child-ready").write_text("ready")
        time.sleep(30)
        """,
    )
    # The workspace top level is read-only for commands (#1103).
    (Path(settings.workspace_dir) / "state").mkdir()
    _sandbox_here()
    cancel_event = threading.Event()
    result_holder = {}

    def run():
        result_holder["result"] = process_runtime_manager.run_command(
            command="python3",
            args_json=f'["{script_name}"]',
            timeout_seconds=30,
            cancel_event=cancel_event,
        )

    worker = threading.Thread(target=run)
    worker.start()
    try:
        marker = Path(settings.workspace_dir) / "state" / "cancel-child-ready"
        wait_until_blocking(marker.is_file, what="the genuine child starting")
        cancel_event.set()
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert result_holder["result"]["cancelled"] is True
        assert result_holder["result"]["ok"] is False
        assert result_holder["result"]["timed_out"] is False
    finally:
        cancel_event.set()
        worker.join(timeout=3)


def _is_agent_network_anchor(argv) -> bool:
    """The session's agent network infrastructure (#1130), forked before the command itself.

    The anchor (bwrap ``--info-fd``) and, when the host gives agent commands
    internet (slice 2), pasta (``--dns-forward``) and the setup helper
    (``--network-setup``); each goes through the bootstrap's
    ``--parent-death-signal``, which an agent command launch never uses.
    """
    return "--parent-death-signal" in argv and any(
        marker in argv for marker in ("--info-fd", "--dns-forward", "--network-setup"))


@pytest.mark.parametrize("background", [False, True], ids=["run", "start"])
def test_process_bootstrap_preserves_limits_arguments_environment_and_identity(tmp_path, monkeypatch, background):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setenv("SERAPH_BOOTSTRAP_SECRET", "must-not-be-forwarded")
    script = _write_script("profile_readback.py", """
        import json
        import os
        import resource
        import sys
        import time
        payload = {"pid": os.getpid(), "pgid": os.getpgrp(), "cwd": os.getcwd(),
                   "arguments": sys.argv[1:], "secret_absent": "SERAPH_BOOTSTRAP_SECRET" not in os.environ,
                   "sandbox_env": os.environ.get("SERAPH_SANDBOX_ENV"),
                   "limits": {name: resource.getrlimit(getattr(resource, name))
                              for name in ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_NPROC", "RLIMIT_FSIZE")}}
        print(json.dumps(payload), flush=True)
        time.sleep(30 if sys.argv[2] == "background" else 0.2)
    """)
    ceilings = {"RLIMIT_CPU": process_tools_module._PROCESS_CPU_SECONDS,
                "RLIMIT_AS": process_tools_module._PROCESS_MEMORY_BYTES,
                "RLIMIT_NPROC": process_tools_module._PROCESS_PID_LIMIT,
                "RLIMIT_FSIZE": process_tools_module._PROCESS_OUTPUT_BYTES}
    expected = {}
    for name, requested in ceilings.items():
        soft, hard = resource.getrlimit(getattr(resource, name))
        if name == "RLIMIT_NPROC":
            requested = max(requested, soft) if soft != resource.RLIM_INFINITY else 1024
        hard = hard if hard != resource.RLIM_INFINITY else requested
        expected[name] = [min(requested, hard), hard]
    launched = []
    original_popen = process_tools_module.subprocess.Popen

    def observe_launch(argv, **kwargs):
        if _is_agent_network_anchor(argv):
            return original_popen(argv, **kwargs)
        assert "preexec_fn" not in kwargs
        assert argv[:4] == [process_tools_module.sys.executable, "-I", "-S", "-B"]
        assert Path(argv[4]).is_absolute()
        # The bootstrap joins the session's agent network (#1130) through two held fds.
        assert argv[5] == "--sandbox-monitor" and argv[6] == "--join-netns" and argv[13] == "--"
        assert set(map(int, argv[7:9])) <= set(kwargs["pass_fds"])
        # The bootstrap execs bubblewrap, which runs the guard and the target (#1103).
        assert Path(argv[14]).name == "bwrap" and argv[15] == "--args"
        process = original_popen(argv, **kwargs)
        launched.append((process, process_tools_module._read_process_identity(process.pid)))
        return process

    monkeypatch.setattr(process_tools_module.subprocess, "Popen", observe_launch)
    args = [script, "argument with spaces", "background" if background else "foreground"]
    if background:
        result = process_runtime_manager.start_process(command="python3", args_json=json.dumps(args))
        process_id = result["process_id"]
        output = wait_until_blocking(
            lambda: (lambda text: text if text.endswith("\n") else "")(
                process_runtime_manager.read_process_output(process_id)["output"]),
            what="the genuine background target reporting a full line",
        )
        payload = json.loads(output)
        process, identity = launched[0]
        assert process_tools_module._read_process_identity(process.pid) == identity
        # Host-side, every sandbox process stays in the leader's process group.
        descendants = process_tools_module._snapshot_process_descendants(process, identity)
        assert descendants and all(item.process_group_id == process.pid for item in descendants)
        stopped = process_runtime_manager.stop_process(process_id, force=True)
        assert stopped["cleanup_status"] == "stopped"
    else:
        result = process_runtime_manager.run_command(command="python3", args_json=json.dumps(args))
        assert result["ok"] is True
        payload = json.loads(result["stdout"])
        process, identity = launched[0]
    assert len(launched) == 1 and identity is not None
    # The leader is the bwrap monitor (the bootstrap's PID, session and
    # group); the target runs in a fresh pid namespace whose group leader is
    # outside it, so it sees its own small pid and a hidden group (0).
    assert process.pid == identity.pid == identity.process_group_id
    assert payload["pid"] != process.pid and payload["pgid"] == 0
    assert payload["cwd"] == str(tmp_path)
    assert payload["arguments"] == args[1:]
    assert payload["secret_absent"] is True and payload["sandbox_env"] == "allowlisted"
    assert payload["limits"] == expected
    assert process.poll() is not None
    assert process_tools_module._read_process_identity(process.pid) is None


@pytest.mark.parametrize("inherited", [(10, 20), (-1, -1), (128, 256)])
def test_process_bootstrap_retains_inherited_limit_policy(monkeypatch, inherited):
    names = ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_NPROC", "RLIMIT_FSIZE")
    applied = {}
    fake = SimpleNamespace(**{name: name for name in names}, RLIM_INFINITY=-1,
                           getrlimit=lambda limit: inherited,
                           setrlimit=lambda limit, values: applied.__setitem__(limit, values))
    monkeypatch.setitem(process_tools_module.sys.modules, "resource", fake)
    ceilings = (300, 512 * 1024 * 1024, 64, 1024 * 1024)
    bootstrap_module.apply_process_limits(ceilings)
    for name, requested in zip(names, ceilings):
        soft, hard = inherited
        if name == "RLIMIT_NPROC":
            requested = max(requested, soft) if soft != -1 else 1024
        hard = hard if hard != -1 else requested
        assert applied[name] == (min(requested, hard), hard)


@pytest.mark.parametrize("error", [AttributeError, OSError, ValueError])
def test_process_bootstrap_limit_failure_keeps_sibling_enforcement(monkeypatch, capsys, error):
    names = ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_NPROC", "RLIMIT_FSIZE")
    applied = []

    def read(limit):
        if limit == "RLIMIT_CPU":
            raise error("private error text must not escape")
        return (-1, -1)

    fake = SimpleNamespace(**{name: name for name in names}, RLIM_INFINITY=-1,
                           getrlimit=read, setrlimit=lambda limit, values: applied.append(limit))
    monkeypatch.setitem(process_tools_module.sys.modules, "resource", fake)
    bootstrap_module.apply_process_limits((300, 512 * 1024 * 1024, 64, 1024 * 1024))
    assert applied == list(names[1:])
    assert capsys.readouterr().err == "process_resource_limit_unavailable:RLIMIT_CPU\n"


@pytest.mark.parametrize("argv", [[], ["300", "1", "64", "1", "--"],
                                  ["300", "1", "64", "1", "wrong", "/target"],
                                  ["300", "0", "64", "1", "--", "/target"]])
def test_process_bootstrap_invalid_framing_never_executes(monkeypatch, capsys, argv):
    monkeypatch.setattr(bootstrap_module.os, "execvpe", lambda *args: pytest.fail("invalid framing executed target"))
    assert bootstrap_module.main(argv) == 125
    assert capsys.readouterr().err == "process_limit_bootstrap_invalid\n"


def test_process_bootstrap_restores_target_signals_and_reports_exec_failure(monkeypatch, capsys):
    restored = []
    monkeypatch.setattr(bootstrap_module, "apply_process_limits", lambda ceilings: None)
    monkeypatch.setattr(bootstrap_module.signal, "signal", lambda number, handler: restored.append((number, handler)))

    def unavailable(executable, argv, env):
        assert executable == "/missing-target" and argv == ["/missing-target", "argument"]
        assert env is os.environ
        raise OSError("private target path and error must not escape")

    monkeypatch.setattr(bootstrap_module.os, "execvpe", unavailable)
    assert bootstrap_module.main(["300", "512", "64", "1024", "--", "/missing-target", "argument"]) == 127
    assert restored == [(getattr(signal, name), signal.SIG_DFL)
                        for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ") if hasattr(signal, name)]
    assert capsys.readouterr().err == "process_target_exec_unavailable\n"


def test_process_bootstrap_preserves_native_sigpipe_default(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    (tmp_path / "finite-input.txt").write_bytes(b"x" * (2 * 1024 * 1024))
    launched = []
    original_popen = process_tools_module.subprocess.Popen

    def close_parent_reader(argv, **kwargs):
        if _is_agent_network_anchor(argv):
            return original_popen(argv, **kwargs)
        process = original_popen(argv, **kwargs)
        launched.append(process)
        # The finite input exceeds the pipe capacity, so cat must encounter
        # the missing reader even if its first write wins this observation.
        process.stdout.close()
        return process

    monkeypatch.setattr(process_tools_module.subprocess, "Popen", close_parent_reader)
    result = process_runtime_manager.run_command(command="cat", args_json='["finite-input.txt"]', timeout_seconds=3)
    assert result["ok"] is False and result["timed_out"] is False
    # The sandbox monitor (#1103) reports a signal death as 128 + signal number.
    assert result["exit_code"] == 128 + signal.SIGPIPE
    assert len(launched) == 1 and launched[0].poll() == 128 + signal.SIGPIPE
    assert process_tools_module._read_process_identity(launched[0].pid) is None


def test_process_launch_preserves_non_posix_argv(monkeypatch):
    monkeypatch.setattr(process_tools_module, "os", SimpleNamespace(name="nt"))
    assert process_tools_module._process_launch_argv("target", ["argument with spaces"]) == ["target", "argument with spaces"]


@pytest.mark.parametrize("background", [False, True], ids=["run", "start"])
def test_process_bootstrap_exec_failure_is_visible_without_retry(tmp_path, monkeypatch, background):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(process_tools_module, "_normalize_command_invocation",
                        lambda **kwargs: (str(tmp_path / "missing-target"), ["private-argument"], tmp_path))
    launches = []
    original_popen = process_tools_module.subprocess.Popen

    def observe_launch(argv, **kwargs):
        if _is_agent_network_anchor(argv):
            return original_popen(argv, **kwargs)
        process = original_popen(argv, **kwargs)
        launches.append(process)
        return process

    monkeypatch.setattr(process_tools_module.subprocess, "Popen", observe_launch)
    if background:
        result = process_runtime_manager.start_process(command="python3")
        process_id = result["process_id"]
        result = wait_until_blocking(
            lambda: (lambda read: read if read["status"] == "exited" else None)(
                process_runtime_manager.read_process_output(process_id)),
            what="the failed bootstrap target being observed as exited",
        )
        assert result["status"] == "exited" and result["exit_code"] == 127
        assert result["output"] == "process_target_exec_unavailable\n"
    else:
        result = process_runtime_manager.run_command(command="python3")
        assert result["ok"] is False and result["exit_code"] == 127
        assert result["stdout"] == "" and result["stderr"] == "process_target_exec_unavailable\n"
    assert len(launches) == 1
    assert launches[0].poll() is not None
    assert process_tools_module._read_process_identity(launches[0].pid) is None


def test_stop_process_reports_unknown_for_live_detached_descendant(monkeypatch):
    script_name = _write_script(
        "wave_process_live_detached_snapshot.py",
        """
        import time
        time.sleep(30)
        """,
    )

    started = start_process(command="python3", args_json=f'["{script_name}"]')
    process_id = started.split("process=")[1].split(",")[0]
    managed_payload = next(
        process
        for process in process_runtime_manager.list_processes()
        if process["process_id"] == process_id
    )
    output_path = Path(managed_payload["output_path"])
    worker_root = Path(managed_payload["worker_root"])

    current_identity = process_tools_module._read_process_identity(os.getpid())
    assert current_identity is not None
    monkeypatch.setattr(
        process_tools_module,
        "_snapshot_process_descendants",
        lambda _process, _leader: (
            _ProcessDescendantIdentity(
                pid=current_identity.pid,
                process_group_id=current_identity.process_group_id,
                start_time=current_identity.start_time,
            ),
        ),
    )

    stopped = process_runtime_manager.stop_process(process_id=process_id, force=True)

    assert stopped is not None
    assert stopped["cleanup_status"] == "unknown"
    assert stopped["stopped"] is False
    assert stopped["remaining_descendants"] is not None
    assert stopped["remaining_descendants"] >= 1
    assert stopped["registry_removed"] is False
    assert stopped["artifacts_removed"] is False
    assert any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_processes()
    )
    assert output_path.exists()
    assert worker_root.exists()


def test_run_command_uses_disposable_worker_home_and_cleans_up():
    script_name = _write_script(
        "wave1_process_worker_env.py",
        """
        import os
        print(os.environ["HOME"])
        print(os.environ["TMPDIR"])
        """,
    )

    result = run_command(
        command="python3",
        args_json=f'["{script_name}"]',
    )

    lines = [line.strip() for line in result.splitlines() if line.strip()]
    assert len(lines) == 2
    assert not lines[0].startswith(str(Path(settings.workspace_dir).resolve()))
    assert lines[0] == lines[1]
    assert not Path(lines[0]).exists()


def test_run_command_scrubs_ambient_secret_environment(monkeypatch):
    monkeypatch.setenv("SERAPH_SHOULD_NOT_LEAK", "ambient-secret")
    script_name = _write_script(
        "wave3_process_env_scrub.py",
        """
        import os
        print(os.environ.get("SERAPH_SHOULD_NOT_LEAK", "missing"))
        print(os.environ.get("SERAPH_SANDBOX_ENV", "missing"))
        """,
    )

    result = run_command(command="python3", args_json=f'["{script_name}"]')

    assert "ambient-secret" not in result
    assert "missing" in result
    assert "allowlisted" in result


def test_run_command_rejects_inline_python():
    result = run_command(command="python3", args_json='["-c","print(1)"]')
    assert result == "Error: Inline Python execution belongs in execute_code, not the process runtime."


def test_run_command_rejects_python_network_client_imports():
    script_name = _write_script(
        "wave_db_process_network_escape.py",
        """
        import socket
        print(socket.gethostname())
        """,
    )

    result = run_command(command="python3", args_json=f'["{script_name}"]')

    assert result == "Error: script network clients are blocked in the process runtime."


def test_run_command_rejects_workspace_escape():
    result = run_command(command="python3", args_json='["missing.py"]', cwd="../")
    assert result == "Error: cwd must stay within the workspace."


def test_run_command_rejects_arbitrary_workspace_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    executable = tmp_path / "workspace-executable"
    executable.write_text("#!/bin/sh\npython3 -c 'print(1)'\n", encoding="utf-8")
    executable.chmod(0o700)

    result = run_command(command="./workspace-executable", args_json="[]")

    assert result == (
        "Error: workspace executable paths are not adopted; use an allowlisted command name."
    )


def test_run_command_rejects_workspace_escape_via_git_path_flag():
    result = run_command(command="git", args_json='["-C","/","status"]')
    assert result == "Error: -C path must stay within the workspace."


def test_run_command_rejects_absolute_file_argument_outside_workspace():
    result = run_command(command="cat", args_json='["/etc/passwd"]')
    assert result == "Error: path argument must stay within the workspace."


def test_run_command_rejects_grep_file_argument_outside_workspace():
    result = run_command(command="grep", args_json='["localhost","/etc/hosts"]')
    assert result == "Error: path argument must stay within the workspace."


def test_run_command_rejects_cat_secret_like_workspace_file():
    _write_workspace_file(".env", "SERAPH_TEST_SECRET=do-not-read\n")

    result = run_command(command="cat", args_json='[".env"]')

    assert result == "Error: path argument cannot target secret-like workspace files."


def test_run_command_rejects_cat_filesystem_secret_name():
    _write_workspace_file("id_rsa", "PRIVATE KEY\n")

    result = run_command(command="cat", args_json='["id_rsa"]')

    assert result == "Error: path argument cannot target secret-like workspace files."


@pytest.mark.parametrize("command", ["grep", "rg"])
def test_run_command_rejects_search_of_secret_like_workspace_file(command):
    _write_workspace_file(".env.local", "SERAPH_TEST_SECRET=do-not-search\n")

    result = run_command(command=command, args_json='["SERAPH_TEST_SECRET",".env.local"]')

    assert result == "Error: path argument cannot target secret-like workspace files."


@pytest.fixture
def isolated_workspace(tmp_path, monkeypatch):
    """Keep registry-owned fixtures out of the shared test workspace."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    return workspace


@pytest.mark.parametrize(
    "file_name",
    [".vault-key", "google_calendar_token.json", "seraph.db", "seraph.db-wal", "mcp-servers.json", "SERAPH.DB"],
)
@pytest.mark.parametrize("command", ["cat", "head", "grep"])
def test_run_command_rejects_registry_owned_secret_and_database_files(command, file_name, isolated_workspace):
    _write_workspace_file(file_name, "SERAPH_TEST_SECRET=do-not-read\n")
    args = ["SERAPH_TEST_SECRET", file_name] if command == "grep" else [file_name]

    result = run_command(command=command, args_json=json.dumps(args))

    assert result == "Error: path argument cannot target secret-like workspace files."


def test_run_command_rejects_traversal_to_registry_owned_file(isolated_workspace):
    _write_workspace_file("notes/today.md", "ok\n")
    _write_workspace_file("seraph.db", "SERAPH_TEST_SECRET=do-not-read\n")

    result = run_command(command="cat", args_json='["notes/../seraph.db"]')

    assert result == "Error: path argument cannot target secret-like workspace files."


def test_run_command_rejects_hard_link_alias_of_registry_owned_file(isolated_workspace):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-read\n")
    (isolated_workspace / "notes").mkdir()
    (isolated_workspace / "notes" / "vault-alias.md").hardlink_to(isolated_workspace / ".vault-key")

    result = run_command(command="cat", args_json='["notes/vault-alias.md"]')

    assert result == "Error: path argument cannot target secret-like workspace files."


@pytest.mark.parametrize(
    "script",
    ["r .vault-key", "1R .vault-key", "w copied.txt", "W copied.txt", "e id", "s/a/b/w copied.txt", "s/a/id/e"],
)
def test_run_command_sandboxes_sed_file_and_exec_commands(isolated_workspace, script):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("notes/a.md", "a\n")

    result = run_command(command="sed", args_json=json.dumps([script, "notes/a.md"]))

    assert "SERAPH_TEST_SECRET" not in result
    assert "disabled in sandbox mode" in result
    assert not (isolated_workspace / "copied.txt").exists()


@pytest.mark.parametrize(
    "args",
    [["-i", "s/a/b/", "notes/a.md"], ["-ni", "s/a/b/p", "notes/a.md"], ["-i.bak", "s/a/b/", "notes/a.md"],
     ["--in-place", "s/a/b/", "notes/a.md"], ["--in-place=.bak", "s/a/b/", "notes/a.md"]],
)
def test_run_command_blocks_sed_in_place_editing(isolated_workspace, args):
    _write_workspace_file("notes/a.md", "a\n")

    result = run_command(command="sed", args_json=json.dumps(args))

    assert result == (
        "Error: sed in-place editing is blocked in the process runtime; use apply_workspace_patch for workspace edits."
    )
    assert (isolated_workspace / "notes" / "a.md").read_text(encoding="utf-8") == "a\n"


@pytest.mark.parametrize(
    "args",
    [
        ["-n", "-e", "p", "-e", "w notes/out2", "--", "notes/a.md", "--sandbox"],
        ["--sandbox", "w notes/out2", "notes/a.md"],
        ["-n", "--sandbox", "--sandbox", "1e echo EXEC", "notes/a.md"],
    ],
)
def test_run_command_rejects_user_supplied_sed_sandbox_flag(isolated_workspace, args):
    _write_workspace_file("notes/a.md", "a\n")

    result = run_command(command="sed", args_json=json.dumps(args))

    assert result == "Error: sed --sandbox is applied by the process runtime; do not pass it."
    assert not (isolated_workspace / "notes" / "out2").exists()


@pytest.mark.parametrize(
    "args",
    [
        ["-n", "-e", "p", "-e", "w notes/out2", "--", "notes/a.md"],
        ["-e", "r .vault-key", "--", "notes/a.md"],
        ["-n", "-e", "1e echo EXEC", "--", "notes/a.md"],
    ],
)
def test_sed_sandbox_is_always_the_first_option(isolated_workspace, args):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("notes/a.md", "a\n")

    _executable, launched, _cwd = process_tools_module._normalize_command_invocation(
        command="sed", args_json=json.dumps(args)
    )
    result = run_command(command="sed", args_json=json.dumps(args))

    assert launched == ["--sandbox", *args]
    assert "disabled in sandbox mode" in result
    assert "SERAPH_TEST_SECRET" not in result and "EXEC" not in result
    assert not (isolated_workspace / "notes" / "out2").exists()


@pytest.mark.parametrize(
    "args",
    [
        ["--in", "s/a/CHANGED/", "notes/a.md"],
        ["--in-pla", "s/a/CHANGED/", "notes/a.md"],
        ["--i", "s/a/CHANGED/", "notes/a.md"],
        ["--in=.bak", "s/a/CHANGED/", "notes/a.md"],
        ["-e", "--", "--in-place", "notes/a.md"],
        ["--expression", "--", "--in", "notes/a.md"],
        ["--exp", "--", "--in", "notes/a.md"],
        ["-ne", "--", "-i", "notes/a.md"],
    ],
)
def test_run_command_blocks_sed_in_place_abbreviations(isolated_workspace, args):
    _write_workspace_file("notes/a.md", "a\n")

    result = run_command(command="sed", args_json=json.dumps(args))

    assert result.startswith("Error: sed in-place editing is blocked")
    assert (isolated_workspace / "notes" / "a.md").read_text(encoding="utf-8") == "a\n"


@pytest.mark.parametrize("command", ["SED", "Sed", "sEd"])
def test_command_case_variants_get_the_canonical_validators(isolated_workspace, command):
    _write_workspace_file("notes/a.md", "a\n")

    assert process_tools_module._normalize_command(command) == "sed"
    result = run_command(command=command, args_json='["w copied.txt","notes/a.md"]')

    assert "disabled in sandbox mode" in result
    assert not (isolated_workspace / "copied.txt").exists()
    assert run_command(command=command, args_json='["-i","s/a/b/","notes/a.md"]').startswith(
        "Error: sed in-place editing is blocked"
    )


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("grep", ["-R", "SERAPH_TEST_SECRET", "notes"]),
        ("grep", ["-d", "recurse", "SERAPH_TEST_SECRET", "notes"]),
        ("rg", ["-L", "SERAPH_TEST_SECRET", "notes"]),
        ("find", ["-L", "notes", "-name", "*"]),
    ],
)
def test_recursive_scans_follow_directory_symlinks_to_protected_state(isolated_workspace, command, args):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("notes/a.md", "a\n")
    (isolated_workspace / "notes" / "up").symlink_to("..", target_is_directory=True)

    result = run_command(command=command, args_json=json.dumps(args))

    assert "SERAPH_TEST_SECRET" not in result
    assert "cannot recursively search" in result


def test_recursive_scan_survives_symlink_cycles(isolated_workspace):
    _write_workspace_file("notes/a.md", "ordinary\n")
    (isolated_workspace / "notes" / "loop").symlink_to(".", target_is_directory=True)

    assert process_tools_module._directory_contains_secret_like_workspace_path(isolated_workspace / "notes") is False


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("sed", ["--expression=p", ".vault-key"]),
        ("sed", ["-ep", ".vault-key"]),
        ("sed", ["-nep", ".vault-key"]),
        ("sed", ["-s", "-ep", ".vault-key"]),
        ("sed", ["--e=p", ".vault-key"]),
        ("sed", ["--expr=p", ".vault-key"]),
        ("sed", ["-nf", ".vault-key", "notes/a.md"]),
        ("sed", ["-nf.vault-key", "notes/a.md"]),
        ("sed", ["--fil=.vault-key", "notes/a.md"]),
        ("sed", ["--file=seraph.db", "notes/a.md"]),
        ("grep", ["--regexp=SERAPH", ".vault-key"]),
        ("grep", ["-e", "SERAPH", ".vault-key"]),
        ("grep", ["-eSERAPH", ".vault-key"]),
        ("grep", ["-f", ".vault-key", "notes/a.md"]),
        ("grep", ["-f.vault-key", "notes/a.md"]),
        ("grep", ["--file=.vault-key", "notes/a.md"]),
        ("grep", ["--file", "mcp-servers.json", "notes/a.md"]),
        ("rg", ["-e", "SERAPH", ".vault-key"]),
        ("rg", ["--regexp=SERAPH", ".vault-key"]),
        ("rg", ["-f", ".vault-key", "notes"]),
        ("rg", ["--file=.vault-key", "notes"]),
        ("rg", ["-g", ".vault-key", "SERAPH", "."]),
        ("rg", ["--glob=seraph.db", "SERAPH", "."]),
        ("cat", ["--", ".vault-key"]),
        ("wc", ["--files0-from=.vault-key"]),
        ("head", ["-n1", "SERAPH.DB"]),
    ],
)
def test_every_argv_token_and_option_value_is_path_screened(isolated_workspace, command, args):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("seraph.db", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("mcp-servers.json", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("notes/a.md", "a\n")

    result = run_command(command=command, args_json=json.dumps(args))

    assert "SERAPH_TEST_SECRET" not in result
    assert result.startswith("Error: ") and "secret-like" in result


def test_a_pattern_spelled_like_a_protected_file_is_refused_but_ordinary_patterns_work(isolated_workspace):
    _write_workspace_file("notes/a.md", "token .vault-key mention\n")

    # Documented false positive: write the pattern differently instead.
    assert run_command(command="grep", args_json='[".vault-key","notes/a.md"]') == (
        "Error: path argument cannot target secret-like workspace files."
    )
    assert "mention" in run_command(command="grep", args_json='["[.]vault-key","notes/a.md"]')
    assert "mention" in run_command(command="grep", args_json='["token","notes/a.md"]')
    assert "mention" in run_command(command="grep", args_json='["-E","-e","secret|token","notes/a.md"]')


def test_run_command_still_runs_ordinary_sed_scripts(isolated_workspace):
    _write_workspace_file("notes/a.md", "alpha\nbeta\n")

    assert "beta" in run_command(command="sed", args_json='["-n","2p","notes/a.md"]')
    assert "gamma" in run_command(command="sed", args_json='["-e","s/beta/gamma/","notes/a.md"]')


def test_run_command_rejects_recursive_search_over_registry_owned_files(isolated_workspace):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-search\n")

    result = run_command(command="grep", args_json='["-R","SERAPH_TEST_SECRET","."]')

    assert result == "Error: path argument cannot recursively search workspace paths containing secret-like files; search a subdirectory such as notes/ instead."


def test_grep_directories_recurse_cannot_read_a_hard_link_to_the_vault_key(isolated_workspace):
    _write_workspace_file(".vault-key", "SERAPH_TEST_SECRET=do-not-read\n")
    _write_workspace_file("notes/a.md", "a\n")
    os.link(isolated_workspace / ".vault-key", isolated_workspace / "notes" / "copy")

    result = run_command(command="grep", args_json='["-d","recurse","SERAPH_TEST_SECRET","notes"]')

    assert "SERAPH_TEST_SECRET" not in result
    assert result.startswith("Error:")


def test_grep_directory_read_without_recursion_still_searches_ordinary_files(isolated_workspace):
    _write_workspace_file("notes/a.md", "needle\n")

    assert "needle" in run_command(command="grep", args_json='["-d","recurse","needle","notes"]')
    assert "needle" in run_command(command="grep", args_json='["needle","notes/a.md"]')


@pytest.mark.parametrize("args_json", ['["--pre","cat","x","notes"]', '["--pre=cat","x","notes"]', '["--pre-glob","*","x","notes"]', '["--hostname-bin=./prog","--hyperlink-format=default","x","notes"]', '["--hostname-bin","./prog","x","notes"]'])
def test_rg_pre_preprocessor_is_blocked(isolated_workspace, args_json):
    _write_workspace_file("notes/a.md", "x\n")

    assert run_command(command="rg", args_json=args_json) == "Error: rg --pre and --hostname-bin are blocked in the process runtime."


def test_run_command_still_reads_ordinary_and_read_only_runtime_files(isolated_workspace):
    _write_workspace_file("notes/today.md", "ordinary note\n")
    _write_workspace_file("model-fabric-settings.json", "{}\n")

    assert "ordinary note" in run_command(command="cat", args_json='["notes/today.md"]')
    assert "{}" in run_command(command="cat", args_json='["model-fabric-settings.json"]')


@pytest.mark.parametrize(
    ("command", "args_json", "label"),
    [
        ("grep", '["-R","SERAPH_TEST_SECRET","."]', "path argument"),
        ("grep", '["-R","SERAPH_TEST_SECRET"]', "path argument"),
        ("rg", '["SERAPH_TEST_SECRET","."]', "path argument"),
        ("rg", '["SERAPH_TEST_SECRET"]', "path argument"),
        # grep's -d/--directories recurse is recursion in every spelling.
        ("grep", '["-d","recurse","SERAPH_TEST_SECRET","."]', "path argument"),
        ("grep", '["--directories=recurse","SERAPH_TEST_SECRET","."]', "path argument"),
        ("grep", '["--directories","recurse","SERAPH_TEST_SECRET","."]', "path argument"),
        ("grep", '["--dir=rec","SERAPH_TEST_SECRET","."]', "path argument"),
        ("grep", '["-nd","recurse","SERAPH_TEST_SECRET","."]', "path argument"),
        ("grep", '["-d","recurse","-e","SERAPH_TEST_SECRET"]', "path argument"),
        # GNU unique-prefix abbreviations of the recursion flags, no operand.
        ("grep", '["--rec","SERAPH_TEST_SECRET"]', "path argument"),
        ("grep", '["--recursiv","SERAPH_TEST_SECRET"]', "path argument"),
        ("grep", '["--deref","SERAPH_TEST_SECRET"]', "path argument"),
        ("grep", '["--dereference-rec","SERAPH_TEST_SECRET"]', "path argument"),
        # A directory operand is scanned even without a recursion flag.
        ("grep", '["SERAPH_TEST_SECRET","."]', "path argument"),
        ("find", '[".","-name",".env","-print"]', "search path"),
        ("find", '[]', "search path"),
    ],
)
def test_run_command_rejects_recursive_search_paths_containing_secret_like_files(command, args_json, label):
    _write_workspace_file(".env", "SERAPH_TEST_SECRET=do-not-search\n")

    result = run_command(command=command, args_json=args_json)

    assert result == f"Error: {label} cannot recursively search workspace paths containing secret-like files; search a subdirectory such as notes/ instead."


def test_run_command_rejects_grep_exclude_from_outside_workspace():
    result = run_command(command="grep", args_json='["--exclude-from","/etc/hosts","localhost","hosts.txt"]')
    assert result == "Error: --exclude-from path must stay within the workspace."


def test_run_command_rejects_rg_ignore_file_outside_workspace():
    result = run_command(command="rg", args_json='["--ignore-file","/etc/hosts","localhost","hosts.txt"]')
    assert result == "Error: --ignore-file path must stay within the workspace."


def test_run_command_rejects_grep_attached_file_flag_outside_workspace():
    result = run_command(command="grep", args_json='["-f/etc/hosts","localhost","hosts.txt"]')
    assert result == "Error: -f path must stay within the workspace."


def test_run_command_rejects_rg_attached_file_flag_outside_workspace():
    result = run_command(command="rg", args_json='["-f/etc/hosts","localhost","hosts.txt"]')
    assert result == "Error: -f path must stay within the workspace."


def test_run_command_rejects_sed_attached_file_flag_outside_workspace():
    result = run_command(command="sed", args_json='["-f/etc/hosts","hosts.txt"]')
    assert result == "Error: -f path must stay within the workspace."


def test_run_command_rejects_grep_clustered_file_flag_outside_workspace():
    result = run_command(command="grep", args_json='["-rf/etc/hosts","localhost","hosts.txt"]')
    assert result == "Error: -f path must stay within the workspace."


def test_run_command_rejects_sed_clustered_file_flag_outside_workspace():
    result = run_command(command="sed", args_json='["-nf/etc/hosts","hosts.txt"]')
    assert result == "Error: -f path must stay within the workspace."


@pytest.mark.parametrize("find_action", ["-exec", "-ok"])
def test_run_command_rejects_dangerous_find_exec_and_ok_actions(find_action):
    result = run_command(command="find", args_json=f'[".","-name","*.py","{find_action}","cat","{{}}",";"]')

    assert result == f"Error: find action {find_action} is blocked in the process runtime."


@pytest.mark.parametrize(
    ("command", "args_json"),
    [
        ("cat", '["outside-link.txt"]'),
        ("grep", '["needle","outside-link.txt"]'),
    ],
)
def test_run_command_rejects_symlink_to_outside_workspace_path_arguments(tmp_path, command, args_json):
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("needle\n", encoding="utf-8")
    workspace_link = Path(settings.workspace_dir) / "outside-link.txt"
    workspace_link.unlink(missing_ok=True)
    workspace_link.symlink_to(outside_file)

    result = run_command(command=command, args_json=args_json)

    assert result == "Error: path argument must stay within the workspace."


def test_start_process_rejects_absolute_script_path_outside_workspace():
    result = start_process(command="python3", args_json='["/tmp/outside.py"]')
    assert result == "Error: script path must stay within the workspace."


@pytest.mark.asyncio
async def test_run_command_audit_redacts_command_output(async_db):
    await session_manager.get_or_create("s1")
    script_name = _write_script(
        "wave1_process_secret.py",
        """
        print("top-secret process output")
        """,
    )
    audited = wrap_tools_for_audit([run_command])[0]

    tokens = set_runtime_context("s1", "off")
    try:
        await asyncio.to_thread(
            audited,
            command="python3",
            args_json=f'["{script_name}"]',
        )
    finally:
        reset_runtime_context(tokens)

    events = await audit_repository.list_events(limit=10)
    process_events = [
        event
        for event in events
        if event["tool_name"] == "run_command"
        and event["event_type"] in {"tool_call", "tool_result"}
    ]
    assert len(process_events) == 2
    for event in process_events:
        assert "top-secret process output" not in event["summary"]
        assert "top-secret process output" not in str(event["details"])


def test_start_list_read_and_stop_process():
    script_name = _write_script(
        "wave1_process_long.py",
        """
        import time
        print("started", flush=True)
        time.sleep(30)
        """,
    )

    started = start_process(command="python3", args_json=f'["{script_name}"]')
    assert "process=" in started, started
    process_id = started.split("process=")[1].split(",")[0]

    wait_until_blocking(lambda: process_id in list_processes(), what="process appearing in list_processes output")

    managed_payload = next(
        process
        for process in process_runtime_manager.list_processes()
        if process["process_id"] == process_id
    )
    output_path = Path(managed_payload["output_path"])
    worker_root = Path(managed_payload["worker_root"])

    output = wait_until_blocking(
        lambda: (lambda text: text if "started" in text else "")(read_process_output(process_id=process_id)),
        what="the started line in the process output",
    )
    assert "started" in output

    stopped = stop_process(process_id=process_id)
    assert f"Stopped process '{process_id}'" in stopped
    assert "remaining_descendants=0" in stopped
    stop_receipt = stop_process.get_audit_result_payload({}, stopped)
    assert stop_receipt is not None
    assert stop_receipt[1]["stopped"] is True
    assert stop_receipt[1]["remaining_descendants"] == 0
    assert stop_receipt[1]["registry_removed"] is True
    assert stop_receipt[1]["artifacts_removed"] is True
    assert not any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_processes()
    )
    assert not output_path.exists()
    assert not worker_root.exists()


def test_stop_process_after_parent_exit_finds_the_sandbox_torn_down():
    """A leader that exits takes its pid namespace with it (#1103).

    Before the OS sandbox a same-group descendant could outlive the leader
    and leave cleanup ``unknown``; inside the sandbox the namespace's init
    exits with the command and the kernel kills every remaining process, so
    the stop reconciles to ``stopped`` and removes the registry entry and
    artifacts.
    """
    state = _held_state()
    script_name = _held_descendant_leader(
        "wave_process_stop_parent_exit.py", setsid=False,
        then='open("state/parent.marker", "w").write("parent-exited")')
    started = start_process(command="python3", args_json=f'["{script_name}"]')
    assert "process=" in started, started
    process_id = started.split("process=")[1].split(",")[0]

    def parent_exited_listing():
        listed = process_runtime_manager.list_processes()
        if (state / "parent.marker").is_file() and any(
            process["process_id"] == process_id and process["status"] == "exited"
            for process in listed
        ):
            return listed
        return None

    listed = wait_until_blocking(parent_exited_listing, what="the leader exiting after its descendant was ready")
    assert (state / "leader-ready").is_file()
    # The leader's exit tears the namespace down; the kernel then retires the
    # descendant, whose exit releases the FIFO. Wait on that cause (a
    # surviving descendant fails at the liveness watchdog).
    wait_until_blocking(lambda: not _fifo_has_reader(state / "held.fifo"),
                        what="the same-group descendant ending with its leader's namespace")

    managed_payload = next(process for process in listed if process["process_id"] == process_id)
    output_path = Path(managed_payload["output_path"])
    worker_root = Path(managed_payload["worker_root"])
    stopped = process_runtime_manager.stop_process(process_id=process_id)

    assert stopped is not None
    assert stopped["cleanup_status"] == "stopped" and stopped["stopped"] is True
    assert stopped["remaining_descendants"] == 0
    assert stopped["registry_removed"] is True and stopped["artifacts_removed"] is True
    assert not any(process["process_id"] == process_id for process in process_runtime_manager.list_processes())
    assert not output_path.exists() and not worker_root.exists()


def test_stop_process_rejects_stale_leader_identity_without_signaling(monkeypatch, request):
    script_name = _write_script(
        "wave_process_stale_identity.py",
        """
        import time
        time.sleep(30)
        """,
    )
    started = start_process(command="python3", args_json=f'["{script_name}"]')
    process_id = started.split("process=")[1].split(",")[0]
    managed = process_runtime_manager._processes[process_id]

    def reap_refused_child() -> None:
        # The refused stop deliberately leaves the child running; reap it so
        # no live Popen outlives the test (#1218). Popen.kill uses os.kill,
        # not the patched killpg.
        managed.popen.kill()
        managed.popen.wait()

    request.addfinalizer(reap_refused_child)
    assert managed.leader_identity is not None
    stale_identity = _ProcessLeaderIdentity(
        pid=managed.leader_identity.pid,
        process_group_id=managed.leader_identity.process_group_id,
        start_time=managed.leader_identity.start_time + 1,
    )
    signal_calls = []
    monkeypatch.setattr(process_tools_module, "_read_process_identity", lambda _pid: stale_identity)
    monkeypatch.setattr(process_tools_module.os, "killpg", lambda *args: signal_calls.append(args))

    stopped = process_runtime_manager.stop_process(process_id=process_id, force=True)

    assert stopped is not None
    assert stopped["cleanup_status"] == "unknown"
    assert stopped["stopped"] is False
    assert stopped["remaining_descendants"] is None or stopped["remaining_descendants"] >= 1
    assert stopped["registry_removed"] is False
    assert stopped["artifacts_removed"] is False
    assert signal_calls == []
    assert managed.popen.poll() is None
    assert any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_processes()
    )


def test_stop_process_reports_failed_artifact_cleanup_and_retains_handle(monkeypatch):
    script_name = _write_script(
        "wave_process_failed_artifact_cleanup.py",
        """
        import time
        time.sleep(30)
        """,
    )
    started = start_process(command="python3", args_json=f'["{script_name}"]')
    process_id = started.split("process=")[1].split(",")[0]
    monkeypatch.setattr(process_runtime_manager, "_delete_process_artifacts", lambda _process: False)

    stopped = process_runtime_manager.stop_process(process_id=process_id, force=True)

    assert stopped is not None
    assert stopped["cleanup_status"] == "failed"
    assert stopped["stopped"] is False
    assert stopped["registry_removed"] is False
    assert stopped["artifacts_removed"] is False
    assert any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_processes()
    )


def test_concurrent_stop_returns_conflict_without_racing_signals(monkeypatch):
    script_name = _write_script(
        "wave_process_concurrent_stop.py",
        """
        import time
        time.sleep(30)
        """,
    )
    started = start_process(command="python3", args_json=f'["{script_name}"]')
    process_id = started.split("process=")[1].split(",")[0]
    entered = threading.Event()
    release = threading.Event()
    original_stop = process_runtime_manager._stop_managed_process

    def blocked_stop(process, *, force):
        entered.set()
        assert release.wait(timeout=3)
        return original_stop(process, force=force)

    monkeypatch.setattr(process_runtime_manager, "_stop_managed_process", blocked_stop)
    first_result = {}
    worker = threading.Thread(
        target=lambda: first_result.setdefault(
            "payload", process_runtime_manager.stop_process(process_id=process_id, force=True)
        )
    )
    worker.start()
    assert entered.wait(timeout=3)

    conflict = process_runtime_manager.stop_process(process_id=process_id, force=True)

    assert conflict is not None
    assert conflict["cleanup_status"] == "conflict"
    assert conflict["stopped"] is False
    assert conflict["registry_removed"] is False
    release.set()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert first_result["payload"]["cleanup_status"] == "stopped"


def test_session_cleanup_fences_new_process_and_records_receipt(monkeypatch):
    script_name = _write_script(
        "wave_process_session_fence.py",
        """
        import time
        time.sleep(30)
        """,
    )
    tokens = set_runtime_context("session-fence", "high_risk")
    try:
        started = start_process(command="python3", args_json=f'["{script_name}"]')
        process_id = started.split("process=")[1].split(",")[0]
    finally:
        reset_runtime_context(tokens)

    entered = threading.Event()
    release = threading.Event()
    original_stop = process_runtime_manager._stop_managed_process

    def blocked_stop(process, *, force):
        entered.set()
        assert release.wait(timeout=3)
        return original_stop(process, force=force)

    monkeypatch.setattr(process_runtime_manager, "_stop_managed_process", blocked_stop)
    cleanup_result = {}
    worker = threading.Thread(
        target=lambda: cleanup_result.setdefault(
            "count", process_runtime_manager.stop_processes_for_session("session-fence")
        )
    )
    worker.start()
    assert entered.wait(timeout=3)

    tokens = set_runtime_context("session-fence", "high_risk")
    try:
        with pytest.raises(ValueError, match="session cleanup is in progress"):
            process_runtime_manager.start_process(command="python3", args_json=f'["{script_name}"]')
        with pytest.raises(RuntimeError, match="session cleanup is in progress"):
            process_runtime_manager.stop_process(process_id=process_id, force=True)
    finally:
        reset_runtime_context(tokens)

    release.set()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert cleanup_result["count"] == 1
    receipt = process_runtime_manager.last_session_cleanup_receipt
    assert receipt == {
        "session_id": "session-fence",
        "requested": 1,
        "stopped": 1,
        "unknown": 0,
        "failed": 0,
        "conflict": 0,
        "agent_network": "stopped",
    }
    assert not any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_all_processes()
    )


def test_session_cleanup_fails_closed_when_fence_is_already_owned():
    session_id = "session-cleanup-conflict"
    assert process_runtime_manager.begin_session_cleanup(session_id) is True
    try:
        with pytest.raises(RuntimeError, match="session cleanup is already in progress"):
            process_runtime_manager.stop_processes_for_session(session_id)
        assert process_runtime_manager.last_session_cleanup_receipt == {
            "session_id": session_id,
            "requested": 0,
            "stopped": 0,
            "unknown": 0,
            "failed": 0,
            "conflict": 1,
        }
    finally:
        process_runtime_manager.end_session_cleanup(session_id)


def test_session_cleanup_removes_process_registry_and_artifacts():
    script_name = _write_script(
        "wave_process_session_cleanup.py",
        """
        import time
        print("session-cleanup", flush=True)
        time.sleep(30)
        """,
    )
    tokens = set_runtime_context("session-cleanup", "high_risk")
    try:
        started = start_process(command="python3", args_json=f'["{script_name}"]')
        process_id = started.split("process=")[1].split(",")[0]
        managed_payload = next(
            process
            for process in process_runtime_manager.list_processes()
            if process["process_id"] == process_id
        )
    finally:
        reset_runtime_context(tokens)

    output_path = Path(managed_payload["output_path"])
    worker_root = Path(managed_payload["worker_root"])
    assert process_runtime_manager.stop_processes_for_session("session-cleanup") == 1
    assert process_runtime_manager.last_session_cleanup_receipt == {
        "session_id": "session-cleanup",
        "requested": 1,
        "stopped": 1,
        "unknown": 0,
        "failed": 0,
        "conflict": 0,
        "agent_network": "stopped",
    }
    assert not any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_all_processes()
    )
    assert not output_path.exists()
    assert not worker_root.exists()


def test_session_cleanup_fail_closed_retains_unknown_process(monkeypatch):
    script_name = _write_script(
        "wave_process_session_unknown.py",
        """
        import time
        time.sleep(30)
        """,
    )
    tokens = set_runtime_context("session-cleanup-unknown", "high_risk")
    try:
        started = start_process(command="python3", args_json=f'["{script_name}"]')
        process_id = started.split("process=")[1].split(",")[0]
    finally:
        reset_runtime_context(tokens)

    current_identity = process_tools_module._read_process_identity(os.getpid())
    assert current_identity is not None
    monkeypatch.setattr(
        process_tools_module,
        "_snapshot_process_descendants",
        lambda _process, _leader: (
            _ProcessDescendantIdentity(
                pid=current_identity.pid,
                process_group_id=current_identity.process_group_id,
                start_time=current_identity.start_time,
            ),
        ),
    )

    with pytest.raises(SessionProcessCleanupError) as exc_info:
        process_runtime_manager.stop_processes_for_session(
            "session-cleanup-unknown",
            fail_closed=True,
        )

    assert exc_info.value.receipt["unknown"] == 1
    assert any(
        process["process_id"] == process_id
        for process in process_runtime_manager.list_all_processes()
    )


def test_stop_process_reconciles_exited_leader_without_signal(monkeypatch):
    script_name = _write_script(
        "wave_process_exited_leader_reconcile.py",
        """
        import time
        time.sleep(0.05)
        """,
    )
    started = start_process(command="python3", args_json=f'["{script_name}"]')
    process_id = started.split("process=")[1].split(",")[0]
    managed = process_runtime_manager._processes[process_id]
    managed.popen.wait(timeout=2)

    monkeypatch.setattr(
        process_tools_module,
        "_snapshot_process_descendants",
        lambda _process, _leader: (),
    )

    stopped = process_runtime_manager.stop_process(process_id=process_id, force=True)

    assert stopped is not None
    assert stopped["cleanup_status"] == "stopped"
    assert stopped["stopped"] is True
    assert stopped["registry_removed"] is True
    assert stopped["artifacts_removed"] is True


def test_reset_for_tests_clears_session_cleanup_state():
    assert process_runtime_manager.stop_processes_for_session("reset-state") == 0
    assert process_runtime_manager.last_session_cleanup_receipt is not None
    assert process_runtime_manager.begin_session_cleanup("reset-state") is True

    process_runtime_manager.reset_for_tests()

    assert process_runtime_manager.last_session_cleanup_receipt is None
    assert "reset-state" not in process_runtime_manager._stopping_sessions


def test_start_process_scrubs_ambient_secret_environment(monkeypatch):
    monkeypatch.setenv("SERAPH_BACKGROUND_SHOULD_NOT_LEAK", "background-secret")
    script_name = _write_script(
        "wave3_process_background_env_scrub.py",
        """
        import os
        print(os.environ.get("SERAPH_BACKGROUND_SHOULD_NOT_LEAK", "missing"), flush=True)
        print(os.environ.get("SERAPH_SANDBOX_ENV", "missing"), flush=True)
        """,
    )

    started = start_process(command="python3", args_json=f'["{script_name}"]')
    process_id = started.split("process=")[1].split(",")[0]
    # Both lines are printed before the check: the sandbox marker comes after
    # the (scrubbed) secret line.
    output = wait_until_blocking(
        lambda: (lambda text: text if "allowlisted" in text else "")(read_process_output(process_id=process_id)),
        what="both environment lines in the background output",
    )

    assert "background-secret" not in output
    assert "missing" in output
    assert "allowlisted" in output
    stop_process(process_id=process_id)


def test_stop_process_missing_returns_error():
    assert stop_process(process_id="missing-process") == "Error: Process 'missing-process' was not found."


def test_process_recovery_is_scoped_to_the_starting_session():
    script_name = _write_script(
        "wave2_process_scoped.py",
        """
        import time
        print("scoped", flush=True)
        time.sleep(30)
        """,
    )

    owner_tokens = set_runtime_context("owner-session", "high_risk")
    try:
        started = start_process(command="python3", args_json=f'["{script_name}"]')
        process_id = started.split("process=")[1].split(",")[0]
    finally:
        reset_runtime_context(owner_tokens)

    other_tokens = set_runtime_context("other-session", "high_risk")
    try:
        assert process_id not in list_processes()
        assert read_process_output(process_id=process_id) == f"Error: Process '{process_id}' was not found."
        assert stop_process(process_id=process_id) == f"Error: Process '{process_id}' was not found."
    finally:
        reset_runtime_context(other_tokens)

    owner_tokens = set_runtime_context("owner-session", "high_risk")
    try:
        wait_until_blocking(lambda: process_id in list_processes(),
                            what="process appearing in owner session list_processes output")

        output = wait_until_blocking(
            lambda: (lambda text: text if "scoped" in text else "")(read_process_output(process_id=process_id)),
            what="the scoped line in the owner session output",
        )
        assert "scoped" in output

        stopped = stop_process(process_id=process_id)
        assert f"Stopped process '{process_id}'" in stopped
    finally:
        reset_runtime_context(owner_tokens)


def test_list_all_processes_ignores_runtime_session_visibility_for_operator_surfaces():
    script_name = _write_script(
        "wave3_process_operator_visibility.py",
        """
        import time
        print("operator-visible", flush=True)
        time.sleep(30)
        """,
    )

    owner_tokens = set_runtime_context("owner-session", "high_risk")
    try:
        started = start_process(command="python3", args_json=f'["{script_name}"]')
        process_id = started.split("process=")[1].split(",")[0]
    finally:
        reset_runtime_context(owner_tokens)

    other_tokens = set_runtime_context("other-session", "high_risk")
    try:
        assert process_id not in list_processes()
        payload = next(
            process
            for process in process_runtime_manager.list_all_processes()
            if process["process_id"] == process_id
        )
        assert payload["session_id"] == "owner-session"
        assert payload["session_scoped"] is True
        assert payload["status"] == "running"
    finally:
        reset_runtime_context(other_tokens)


def test_process_output_logs_live_outside_the_workspace():
    script_name = _write_script(
        "wave2_process_log_location.py",
        """
        import time
        print("outside-workspace", flush=True)
        time.sleep(30)
        """,
    )

    owner_tokens = set_runtime_context("owner-session", "high_risk")
    try:
        started = start_process(command="python3", args_json=f'["{script_name}"]')
        process_id = started.split("process=")[1].split(",")[0]
        payload = next(
            process
            for process in process_runtime_manager.list_processes()
            if process["process_id"] == process_id
        )
    finally:
        reset_runtime_context(owner_tokens)

    assert not str(payload["output_path"]).startswith(str(Path(settings.workspace_dir).resolve()))
    assert stat.S_IMODE(os.stat(payload["output_path"]).st_mode) == 0o600
    assert payload["worker_disposable"] is True
    assert payload["trust_partition"] == "session_disposable_worker"
    assert not str(payload["worker_root"]).startswith(str(Path(settings.workspace_dir).resolve()))


def test_bounded_pipe_capture_closes_its_pipe_after_draining_to_eof():
    """The drain owns the pipe: once it reads EOF the file object is closed (#1218)."""
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb")
    capture = process_tools_module._BoundedPipeCapture(stream)
    os.write(write_fd, b"drained output")
    os.close(write_fd)
    capture.finish(timeout=5.0)
    assert capture.done
    assert stream.closed
    assert capture.text() == "drained output"


def _run_command_with_failing_capture(monkeypatch, tmp_path, *, fail_on_call: int, worker_roots: list | None = None):
    """Run a never-ending command whose ``fail_on_call``-th capture fails to build (#1255)."""
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    real_worker_root = process_tools_module._worker_runtime_root

    def record_worker_root(worker_id):
        root = real_worker_root(worker_id)
        if worker_roots is not None:
            worker_roots.append(root)
        return root

    monkeypatch.setattr(process_tools_module, "_worker_runtime_root", record_worker_root)
    # The child waits for a signal, so only the stop path can end it.
    (tmp_path / "wait-for-signal.py").write_text("import signal\nsignal.pause()\n", encoding="utf-8")
    launched: list = []
    real_identity = process_tools_module._capture_process_identity

    def record_process(process):
        launched.append(process)
        return real_identity(process)

    built: list = []
    real_capture = process_tools_module._BoundedPipeCapture

    class FailingCapture(real_capture):
        def __init__(self, stream, **kwargs):
            if stream is not None:
                if len(built) + 1 == fail_on_call:
                    raise OSError(errno.EMFILE, "injected capture setup failure")
                built.append(self)
            super().__init__(stream, **kwargs)

    monkeypatch.setattr(process_tools_module, "_capture_process_identity", record_process)
    monkeypatch.setattr(process_tools_module, "_BoundedPipeCapture", FailingCapture)

    unraisable: list = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(OSError, match="injected capture setup failure") as raised:
            process_runtime_manager.run_command(
                command="python3",
                args_json=json.dumps(["wait-for-signal.py"]),
                timeout_seconds=30,
            )
        assert raised.value.errno == errno.EMFILE
        (process,) = launched
        # The child was stopped and reaped, and no pipe outlives the call.
        assert process.returncode is not None
        assert process.stdout.closed
        assert process.stderr.closed
        assert all(capture.done for capture in built)
        # Dropping the last references must not report an unclosed file or a
        # still-running subprocess.
        del process, raised
        launched.clear()
        gc.collect()
    assert [warning for warning in caught if issubclass(warning.category, ResourceWarning)] == []
    assert unraisable == []
    return built


def test_run_command_stops_and_reaps_child_when_second_capture_setup_fails(monkeypatch, tmp_path):
    worker_roots: list = []
    built = _run_command_with_failing_capture(monkeypatch, tmp_path, fail_on_call=2, worker_roots=worker_roots)
    # The stdout drain had started before the stderr capture failed.
    assert len(built) == 1
    # A stopped child leaves nothing to inspect, so the worker root is removed.
    (worker_root,) = worker_roots
    assert not worker_root.exists()


def test_run_command_keeps_worker_root_when_capture_setup_cleanup_raises(monkeypatch, tmp_path):
    """A cleanup that raises keeps the worker root and still surfaces the setup failure (#1255)."""
    real_kill = process_tools_module._kill_process_group

    def kill_then_raise(process, **kwargs):
        # The child is stopped and reaped, then the cleanup fails after it.
        real_kill(process, **kwargs)
        raise RuntimeError("injected cleanup failure")

    monkeypatch.setattr(process_tools_module, "_kill_process_group", kill_then_raise)
    worker_roots: list = []
    built = _run_command_with_failing_capture(monkeypatch, tmp_path, fail_on_call=2, worker_roots=worker_roots)
    assert len(built) == 1
    (worker_root,) = worker_roots
    assert worker_root.exists()
    shutil.rmtree(worker_root)


def test_run_command_stops_and_reaps_child_when_first_capture_setup_fails(monkeypatch, tmp_path):
    built = _run_command_with_failing_capture(monkeypatch, tmp_path, fail_on_call=1)
    assert built == []


def test_the_launch_fence_waits_for_launches_past_it_and_refuses_new_ones():
    """Workspace swaps and shutdown (#1103): no launch slips between the fence and the stop-all.

    A launch already past the fence holds it until its leader is registered
    (a window with no wait on the child, so the fence has no deadline); a
    launch that arrives while the fence is held is refused.
    """
    manager = process_tools_module.ProcessRuntimeManager()
    in_flight = manager._enter_launch()
    fenced = threading.Event()
    release = threading.Event()

    def fence():
        with manager.launches_blocked():
            fenced.set()
            release.wait()

    holder = threading.Thread(target=fence)
    holder.start()
    try:
        wait_until_blocking(lambda: manager._launches_blocked == 1, what="the fence refusing new launches")
        assert not fenced.is_set(), "the fence did not wait for the launch already past it"
        with pytest.raises(ValueError, match="workspace maintenance is in progress"):
            manager._enter_launch()
        manager._finish_launch(in_flight)
        wait_until_blocking(fenced.is_set, what="the fence holding once the launch registered")
    finally:
        release.set()
        holder.join()
    # Launches resume when the fence is released.
    manager._finish_launch(manager._enter_launch())
    assert manager._launching == 0 and manager._launches_blocked == 0


@pytest.mark.asyncio
async def test_shutdown_stops_agent_commands_before_the_owner_lease_is_released(db, monkeypatch):
    """#1103 (and the #1138 native mode): the provider-worker teardown stops every sandboxed
    command under the launch fence first, long before the workspace owner lease is released."""
    from contextlib import asynccontextmanager

    import src.runtime_plugins.application as app_module
    from src.runtime_plugins import worker as worker_module

    order: list[str] = []

    def stop_all():
        # The fence is held while the stop runs: no launch can slip in.
        assert process_runtime_manager._launches_blocked == 1
        order.append("agent_commands_stopped")
        return {"requested": 0, "stopped": 0, "unknown": 0, "failed": 0, "conflict": 0}

    @asynccontextmanager
    async def services(_app):
        yield

    original_release = worker_module.ProviderWorker.release_workspace

    def release(self):
        order.append("lease_released")
        return original_release(self)

    monkeypatch.setattr(process_runtime_manager, "stop_all_processes", stop_all)
    monkeypatch.setattr(app_module, "_full_services", services)
    monkeypatch.setattr(worker_module.ProviderWorker, "release_workspace", release)
    async with app_module._provider_worker(SimpleNamespace(state=SimpleNamespace())):
        assert order == []
    assert order == ["agent_commands_stopped", "lease_released"]
    assert process_runtime_manager._launches_blocked == 0


def test_start_process_stops_a_child_it_could_not_register(monkeypatch, spawned):
    """#1399 review S3: an exception after the fork (here the startup wait) never leaks an
    unregistered child; it is stopped and reaped, and its log and worker root reclaimed."""
    from src.execution import process_isolation

    posture = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap")
    monkeypatch.setattr(process_tools_module, "_require_sandbox_posture", lambda *_tool: posture)
    monkeypatch.setattr(process_tools_module, "_prepare_sandbox", lambda *a, **k: process_tools_module._PreparedSandbox(
        launch=SimpleNamespace(argv=["bwrap"], network=None, pass_fds=[], status_read_fd=-1, close=lambda: None,
                               close_child_fds=lambda: None), env={}, view_summary={}))
    children = []

    def fork(argv, **kwargs):
        child = spawned.popen([process_tools_module.sys.executable, "-c", "import signal; signal.pause()"],
                              start_new_session=True, stdout=kwargs["stdout"], stderr=kwargs["stderr"])
        children.append(child)
        return child

    def startup_raises(*args, **kwargs):
        raise RuntimeError("startup wait failed")

    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", fork)
    monkeypatch.setattr(process_tools_module.process_sandbox, "await_startup", startup_raises)
    with pytest.raises(RuntimeError, match="startup wait failed"):
        process_runtime_manager.start_process(
            command="python3", args_json=f'["{_write_script("anything.py", "print(1)")}"]')
    assert len(children) == 1 and children[0].poll() is not None, "the unregistered child was left running"
    assert process_runtime_manager.list_all_processes() == [] and process_runtime_manager._inflight == {}
    assert not any(process_tools_module._process_runtime_root().glob("*.log"))
    workers = process_tools_module._runtime_root() / "workers"
    assert not workers.exists() or not any(workers.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="stopping a group needs the leader's /proc identity")
def test_session_teardown_ends_a_start_process_still_waiting_for_its_guard(monkeypatch, spawned):
    """#1399 review S1: a start_process launch has no startup deadline; a launch that never
    reports (here a stand-in holding the status pipe) ends through session teardown, the call
    reports that stop, nothing is left behind and the cached host probe is kept."""
    from src.execution import process_isolation

    posture = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap")
    monkeypatch.setattr(process_tools_module, "_require_sandbox_posture", lambda *_tool: posture)
    status_read, status_write = os.pipe()
    closed = []

    def close_child_fds():
        if not closed:
            closed.append(True)
            os.close(status_write)

    monkeypatch.setattr(process_tools_module, "_prepare_sandbox", lambda *a, **k: process_tools_module._PreparedSandbox(
        launch=SimpleNamespace(argv=["bwrap"], network=None, pass_fds=[status_write], status_read_fd=status_read,
                               close=lambda: os.close(status_read), close_child_fds=close_child_fds),
        env={}, view_summary={}))
    children = []

    def fork(argv, **kwargs):
        # Holds the status pipe's write end and never reports, like a stuck launch.
        child = spawned.popen([sys.executable, "-c", "import signal; signal.pause()"], start_new_session=True,
                              pass_fds=(status_write,), stdout=kwargs["stdout"], stderr=kwargs["stderr"])
        children.append(child)
        return child

    probe_cleared = []
    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", fork)
    monkeypatch.setattr(process_tools_module.process_sandbox, "clear_probe_cache", lambda: probe_cleared.append(1))
    outcome = {}
    script = _write_script("stuck.py", "print(1)")

    def launch():
        tokens = set_runtime_context("session-stuck", "high_risk")
        try:
            process_runtime_manager.start_process(command="python3", args_json=f'["{script}"]')
        except Exception as exc:  # the expected refusal, asserted below
            outcome["error"] = exc
        finally:
            reset_runtime_context(tokens)

    worker = threading.Thread(target=launch, daemon=True)
    worker.start()
    wait_until_blocking(lambda: process_runtime_manager._inflight, what="the launch waiting for its guard")
    assert process_runtime_manager.stop_processes_for_session("session-stuck") == 1
    worker.join(timeout=60)  # liveness watchdog only; the teardown above ends the wait
    if worker.is_alive():
        for child in children:
            child.kill()
        pytest.fail("session teardown did not end a launch waiting for its guard")
    assert isinstance(outcome.get("error"), ValueError), outcome
    assert "session cleanup stopped this process before it started" in str(outcome["error"])
    assert process_runtime_manager.last_session_cleanup_receipt["stopped"] == 1
    assert len(children) == 1 and children[0].poll() is not None
    assert probe_cleared == [], "a stop by the manager is not a host failure"
    assert process_runtime_manager.list_all_processes() == [] and process_runtime_manager._inflight == {}
    assert not any(process_tools_module._process_runtime_root().glob("*.log"))


@pytest.mark.skipif(sys.platform != "linux", reason="stopping a group needs the leader's /proc identity")
def test_run_command_cancellation_ends_a_launch_still_waiting_for_its_guard(monkeypatch, tmp_path, spawned):
    """#1399 review S1: run_command's startup wait honours its cancel_event (and deadline);
    the launch is stopped and reaped and the call reports the cancellation."""
    status_read, status_write = os.pipe()
    children = []

    def fork(argv, *, network, seatbelt_token=None, network_mode="joined", **kwargs):
        assert network is None  # this stand-in sandbox names no agent network
        assert network_mode == "joined"
        child = spawned.popen(argv, **kwargs)
        children.append(child)
        return child

    def close_child_fds():
        os.close(status_write)

    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", fork)
    cancel = threading.Event()
    cancel.set()
    try:
        result = process_tools_module.run_owned_argv(
            [sys.executable, "-c", "import signal; signal.pause()"], cwd=tmp_path, env={}, timeout_seconds=600,
            cancel_event=cancel,
            sandbox=SimpleNamespace(network=None, pass_fds=[status_write], status_read_fd=status_read,
                                    close_child_fds=close_child_fds))
    finally:
        os.close(status_read)
    assert result.cancelled is True and result.timed_out is False, result
    assert result.cleanup_status == "stopped", result
    assert len(children) == 1 and children[0].poll() is not None


def _unforked_launch_stand_ins(monkeypatch, spawned, *, prepare_gate=None, on_fork=None):
    """A sandbox stand-in whose child reports ``ok`` at once; returns the forked children."""
    from src.execution import process_isolation

    posture = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap")
    monkeypatch.setattr(process_tools_module, "_require_sandbox_posture", lambda *_tool: posture)
    status_read, status_write = os.pipe()
    closed = []

    def close_child_fds():
        if not closed:
            closed.append(True)
            os.close(status_write)

    def prepare(*a, **k):
        if prepare_gate is not None:
            prepare_gate()
        return process_tools_module._PreparedSandbox(
            launch=SimpleNamespace(argv=["bwrap"], network=None, pass_fds=[status_write], status_read_fd=status_read,
                                   close=lambda: os.close(status_read), close_child_fds=close_child_fds),
            env={}, view_summary={})

    children = []

    def fork(argv, **kwargs):
        child = spawned.popen([sys.executable, "-c",
                               f"import os, signal; os.write({status_write}, b'ok\\n'); signal.pause()"],
                              start_new_session=True, pass_fds=(status_write,),
                              stdout=kwargs["stdout"], stderr=kwargs["stderr"])
        children.append(child)
        if on_fork is not None:
            on_fork()
        return child

    monkeypatch.setattr(process_tools_module, "_prepare_sandbox", prepare)
    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", fork)
    return children


def test_session_teardown_reaches_a_start_process_that_has_not_forked_yet(monkeypatch, spawned):
    """#1399 re-review S1 (the reviewer's scenario): teardown runs while a start_process of the
    session is still building its sandbox; the launch must never fork afterwards."""
    in_prepare, release = threading.Event(), threading.Event()

    def gate():
        in_prepare.set()
        assert release.wait(60), "liveness watchdog: the test never released the launch"

    children = _unforked_launch_stand_ins(monkeypatch, spawned, prepare_gate=gate)
    outcome = {}
    script = _write_script("orphan.py", "print(1)")

    def launch():
        tokens = set_runtime_context("session-gone", "high_risk")
        try:
            outcome["result"] = process_runtime_manager.start_process(command="python3", args_json=f'["{script}"]')
        except Exception as exc:  # the expected refusal, asserted below
            outcome["error"] = exc
        finally:
            reset_runtime_context(tokens)

    worker = threading.Thread(target=launch, daemon=True)
    worker.start()
    assert in_prepare.wait(60), "liveness watchdog: the launch never reached its sandbox build"
    assert process_runtime_manager.stop_processes_for_session("session-gone") == 1
    release.set()
    worker.join(60)
    assert not worker.is_alive()
    assert "session cleanup stopped this process before it started" in str(outcome.get("error")), outcome
    assert children == [], "a launch of a torn-down session forked"
    assert process_runtime_manager.list_all_processes() == []
    assert not any(process_tools_module._process_runtime_root().glob("*.log"))


def test_run_owned_argv_stops_its_child_on_any_error_after_the_fork(tmp_path):
    """#1399 re-review S2: an exception past the fork (here ``on_spawn``) stops and reaps the
    child before it propagates, and the cleanup state says so."""
    forked = []

    def on_spawn(process, identity):
        forked.append(process)
        raise RuntimeError("registration failed")

    state = process_tools_module.OwnedRunCleanup()
    with pytest.raises(RuntimeError, match="registration failed"):
        process_tools_module.run_owned_argv(
            [sys.executable, "-c", "import signal; signal.pause()"], cwd=tmp_path, env={},
            timeout_seconds=600, on_spawn=on_spawn, cleanup=state)
    assert len(forked) == 1 and forked[0].poll() is not None, "the child outlived the failed run"
    assert state.status == "stopped"


def test_runtime_dir_cleanup_unlinks_symlinks_and_never_follows_them(tmp_path):
    """#1399 re-review S3: a symlink to a directory (or file) in a worker root is removed as a
    link; its target outside the worker root is untouched."""
    outside = tmp_path / "outside"
    (outside / "keep").mkdir(parents=True)
    (outside / "keep" / "file.txt").write_text("keep")
    worker = tmp_path / "worker"
    (worker / "nested").mkdir(parents=True)
    (worker / "nested" / "data.txt").write_text("x")
    (worker / "dir-link").symlink_to(outside / "keep", target_is_directory=True)
    (worker / "nested" / "file-link").symlink_to(outside / "keep" / "file.txt")
    (worker / "dangling").symlink_to(tmp_path / "missing")
    assert process_tools_module._delete_runtime_dir(worker) is True
    assert not os.path.lexists(worker)
    assert (outside / "keep" / "file.txt").read_text() == "keep"
    top_link = tmp_path / "top-link"
    top_link.symlink_to(outside / "keep", target_is_directory=True)
    assert process_tools_module._delete_runtime_dir(top_link) is True
    assert not os.path.lexists(top_link) and (outside / "keep" / "file.txt").is_file()


def test_worker_roots_must_be_private_directories_of_this_user(monkeypatch, tmp_path):
    """#1399 re-review S4: the worker root is bound read-write by path, so every component
    below the temp dir must be a real directory owned by this user; otherwise fail closed."""
    from src.execution import process_isolation

    runtime_root = process_tools_module._runtime_root()
    workers = runtime_root / "workers"
    workers.mkdir(exist_ok=True)
    workers.chmod(0o777)
    created = process_tools_module._worker_runtime_root("private")
    assert stat.S_IMODE(workers.stat().st_mode) == 0o700, "a loose component of ours is tightened"
    assert stat.S_IMODE(created.stat().st_mode) == 0o700
    process_tools_module._delete_runtime_dir(created)

    elsewhere = tmp_path / "redirect"
    elsewhere.mkdir()
    planted = workers / "planted"
    planted.symlink_to(elsewhere, target_is_directory=True)
    try:
        with pytest.raises(process_isolation.ProcessIsolationBlocked, match="worker_root_unsafe"):
            process_tools_module._worker_runtime_root("planted")
    finally:
        planted.unlink()
    assert list(elsewhere.iterdir()) == []

    real_uid = os.geteuid()
    monkeypatch.setattr(process_tools_module.os, "geteuid", lambda: real_uid + 1)
    with pytest.raises(process_isolation.ProcessIsolationBlocked, match="worker_root_unsafe"):
        process_tools_module._worker_runtime_root("not-ours")


class _WatchedEvent(threading.Event):
    """An Event that records when someone starts waiting on it."""

    def __init__(self) -> None:
        super().__init__()
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.waiting.set()
        return super().wait(timeout)


def _launch_in_thread(session_id, outcome):
    script = _write_script("window.py", "print(1)")

    def launch():
        tokens = set_runtime_context(session_id, "high_risk")
        try:
            outcome["result"] = process_runtime_manager.start_process(command="python3", args_json=f'["{script}"]')
        except Exception as exc:  # the expected refusal, asserted by the caller
            outcome["error"] = exc
        finally:
            reset_runtime_context(tokens)

    worker = threading.Thread(target=launch, daemon=True)
    worker.start()
    return worker


def test_teardown_landing_while_a_launch_forks_reports_the_real_outcome(monkeypatch, spawned):
    """#1399 re-review (reviewer's second scenario): teardown marks a launch that is forking
    but not registered. It must not report the launch stopped while its child is alive: it
    waits for the launch's own stop and counts that outcome."""
    in_fork, release_fork = threading.Event(), threading.Event()

    def hold_fork():
        in_fork.set()
        assert release_fork.wait(60), "liveness watchdog: the fork was never released"

    children = _unforked_launch_stand_ins(monkeypatch, spawned, on_fork=hold_fork)
    outcome, teardown = {}, {}
    worker = _launch_in_thread("session-forking", outcome)
    assert in_fork.wait(60), "liveness watchdog: the launch never forked"
    ticket = next(iter(process_runtime_manager._open_tickets.values()))
    ticket.stop_done = _WatchedEvent()
    done = threading.Event()

    def tear_down():
        teardown["count"] = process_runtime_manager.stop_processes_for_session("session-forking", fail_closed=True)
        teardown["child_alive_at_return"] = children[0].poll() is None
        done.set()

    tearer = threading.Thread(target=tear_down, daemon=True)
    tearer.start()
    wait_until_blocking(lambda: done.is_set() or ticket.stop_done.waiting.is_set(),
                        what="teardown returning or waiting for the forking launch")
    release_fork.set()
    tearer.join(60)
    worker.join(60)
    assert not tearer.is_alive() and not worker.is_alive()
    assert teardown["child_alive_at_return"] is False, "teardown reported success while the child was alive"
    assert teardown["count"] == 1
    assert process_runtime_manager.last_session_cleanup_receipt["stopped"] == 1
    assert "session cleanup stopped this process before it started" in str(outcome.get("error")), outcome
    assert process_runtime_manager.list_all_processes() == [] and process_runtime_manager._open_tickets == {}


def test_an_unknown_self_stop_fails_a_fail_closed_teardown(monkeypatch, spawned):
    """#1399 re-review: when the launch's own stop of a forking child ends unknown, the
    teardown that marked it counts unknown, so a fail-closed session delete refuses."""
    in_fork, release_fork = threading.Event(), threading.Event()

    def hold_fork():
        in_fork.set()
        assert release_fork.wait(60), "liveness watchdog: the fork was never released"

    children = _unforked_launch_stand_ins(monkeypatch, spawned, on_fork=hold_fork)
    monkeypatch.setattr(process_tools_module, "_stop_unregistered_child", lambda popen, identity: False)
    outcome, teardown = {}, {}
    worker = _launch_in_thread("session-unknown", outcome)
    assert in_fork.wait(60), "liveness watchdog: the launch never forked"
    ticket = next(iter(process_runtime_manager._open_tickets.values()))
    ticket.stop_done = _WatchedEvent()

    def tear_down():
        try:
            process_runtime_manager.stop_processes_for_session("session-unknown", fail_closed=True)
        except Exception as exc:  # the expected fail-closed refusal
            teardown["error"] = exc

    tearer = threading.Thread(target=tear_down, daemon=True)
    tearer.start()
    wait_until_blocking(lambda: not tearer.is_alive() or ticket.stop_done.waiting.is_set(),
                        what="teardown returning or waiting for the forking launch")
    release_fork.set()
    tearer.join(60)
    worker.join(60)
    for child in children:
        child.kill()
    assert isinstance(teardown.get("error"), process_tools_module.SessionProcessCleanupError), teardown
    assert process_runtime_manager.last_session_cleanup_receipt["unknown"] == 1


def test_a_workspace_fence_waits_for_a_marked_launch_to_stop_its_own_child(monkeypatch, spawned):
    """#1399 re-review: between a marked launch's registration refusal and the end of its
    self-stop, the ticket stays open, so a workspace fence cannot pass while the child lives."""
    in_fork, release_fork = threading.Event(), threading.Event()
    in_self_stop, release_self_stop = threading.Event(), threading.Event()

    def hold_fork():
        in_fork.set()
        assert release_fork.wait(60), "liveness watchdog: the fork was never released"

    children = _unforked_launch_stand_ins(monkeypatch, spawned, on_fork=hold_fork)
    real_self_stop = process_tools_module._stop_unregistered_child

    def held_self_stop(popen, identity):
        in_self_stop.set()
        assert release_self_stop.wait(60), "liveness watchdog: the self-stop was never released"
        return real_self_stop(popen, identity)

    monkeypatch.setattr(process_tools_module, "_stop_unregistered_child", held_self_stop)
    outcome = {}
    worker = _launch_in_thread("session-fence-window", outcome)
    assert in_fork.wait(60), "liveness watchdog: the launch never forked"
    tearer = threading.Thread(
        target=lambda: process_runtime_manager.stop_processes_for_session("session-fence-window"), daemon=True)
    tearer.start()
    wait_until_blocking(lambda: next(iter(process_runtime_manager._open_tickets.values())).session_stopped,
                        what="teardown marking the forking launch")
    release_fork.set()
    assert in_self_stop.wait(60), "liveness watchdog: the launch never began its self-stop"
    fence = {}
    entered = threading.Event()

    def fence_all():
        with process_runtime_manager.launches_blocked():
            fence["child_alive_at_entry"] = children[0].poll() is None
            entered.set()
            process_runtime_manager.stop_all_processes()

    fencer = threading.Thread(target=fence_all, daemon=True)
    fencer.start()
    wait_until_blocking(lambda: entered.is_set() or (process_runtime_manager._launches_blocked
                                                    and process_runtime_manager._launching),
                        what="the fence entering or waiting for the open launch")
    release_self_stop.set()
    for thread in (fencer, tearer, worker):
        thread.join(60)
        assert not thread.is_alive()
    assert fence["child_alive_at_entry"] is False, "the fence passed while the marked launch's child lived"
    assert process_runtime_manager.list_all_processes() == []
