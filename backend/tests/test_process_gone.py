"""Kernel proofs that a repository producer is gone (#1063, ADR-043, slice 1).

The physical tests run real child processes and synchronise only on causes:
the child's ready pipe, its pidfd becoming readable, and ``process_reap``
collecting its exit status. No sleeps and no elapsed-time checks. The pure
tests (platform, signature, registration parsing) run everywhere.
"""
from __future__ import annotations

import ast
import asyncio
import fcntl
import inspect
import os
from pathlib import Path
import select
import signal
import subprocess
import sys

import pytest

from src.execution import process_gone
from src.execution import repo_supervisor
from src.execution.process_reap import kill_then_reap
from src.workflows.repair_capacity import RepoRepairCapacityLane
from tests.support.processes import spawned  # noqa: F401  (fixture)

def _pidfd_platform_ready() -> bool:
    """The same readiness check the supervisor uses (Linux x86_64 pidfd), as test_repo_node.py does."""
    try:
        repo_supervisor.platform_ready()
    except (ValueError, OSError):
        return False
    return True


LINUX_ONLY = pytest.mark.skipif(not _pidfd_platform_ready(),
    reason="needs the supervisor's Linux x86_64 pidfd, /proc start identity and pid namespaces")

# Inherits the lane descriptor, says it is ready, then blocks until killed.
_HOLDER = "import os, sys; os.write(int(sys.argv[1]), b'r'); sys.stdin.buffer.read()"

# Liveness watchdog for a killed child's pidfd; never the synchronisation itself.
_EXIT_WATCHDOG_SECONDS = 30.0


def _sender(process: subprocess.Popen):
    def send(signum: int) -> bool:
        try:
            process.send_signal(signum)
        except ProcessLookupError:
            return False
        return True
    return send


def _kill_and_reap(process: subprocess.Popen) -> None:
    outcome = kill_then_reap(process, send_signal=_sender(process))
    assert outcome.status == "killed_and_reaped", outcome


def _lane_file(tmp_path: Path) -> tuple[Path, Path, tuple[int, int]]:
    """Create the workspace lane file the way the service does; return its identity."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    lane = RepoRepairCapacityLane(workspace).acquire()
    try:
        identity = lane.lock_identity
        lock_path = lane.lock_path
    finally:
        lane.release()
    assert identity is not None
    return workspace, lock_path, identity


def _start_child(spawned, *, holding: Path | None = None) -> subprocess.Popen:  # noqa: F811
    """Start a child; with ``holding`` it inherits a locked descriptor on that file,
    as the producer inherits the lane descriptor, and this process drops its copy."""
    descriptor = None
    pass_fds: tuple[int, ...] = ()
    if holding is not None:
        descriptor = os.open(holding, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pass_fds = (descriptor,)
    ready = spawned.ready_pipe()
    try:
        process = spawned.popen([sys.executable, "-I", "-c", _HOLDER, str(ready.child_fd)],
            ready=ready, stdin=subprocess.PIPE, pass_fds=pass_fds)
    finally:
        if descriptor is not None:
            # Closing without LOCK_UN: the child's inherited description keeps the lock.
            os.close(descriptor)
    assert ready.wait() == b"r"
    return process


def _pid_namespace() -> tuple[int, int]:
    metadata = os.stat("/proc/self/ns/pid")
    return (metadata.st_dev, metadata.st_ino)


def _facts(process: subprocess.Popen, lock_path: Path, identity, **overrides) -> process_gone.ProducerFacts:
    values = {"pid": process.pid, "start_identity": repo_supervisor.start_identity(process.pid),
        "boot_id": process_gone.current_boot_id(), "pid_namespace": _pid_namespace(),
        "guard_path": str(lock_path), "guard_identity": identity}
    values.update(overrides)
    assert values["start_identity"] and values["boot_id"]
    return process_gone.ProducerFacts(**values)


def _lane_is_busy(workspace: Path) -> bool:
    contender = RepoRepairCapacityLane(workspace)
    if contender.try_acquire():
        contender.release()
        return False
    return True


def _close(result) -> None:
    if isinstance(result, process_gone.Alive):
        result.close()
    elif isinstance(result, process_gone.Gone) and result.lane is not None:
        result.lane.release()


# ── Physical proofs against real processes ─────────────────────────────


@LINUX_ONLY
def test_live_child_holding_the_lane_is_alive(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    result = process_gone.observe(_facts(holder, lock_path, identity))
    try:
        assert isinstance(result, process_gone.Alive)
        assert result.pid == holder.pid and result.pidfd >= 0
    finally:
        _close(result)
    # Observing took nothing: the child still holds the lane.
    assert _lane_is_busy(workspace)


@LINUX_ONLY
def test_killed_and_reaped_holder_gives_lane_released_and_the_lane_is_kept(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    facts = _facts(holder, lock_path, identity)
    _kill_and_reap(holder)
    result = process_gone.observe(facts)
    try:
        assert result == process_gone.Gone("lane_released")
        assert result.lane is not None and result.lane.acquired
        assert result.lane.lock_identity == identity
        # The proof keeps the lane: nobody else can take it now.
        assert _lane_is_busy(workspace)
    finally:
        _close(result)
    assert not _lane_is_busy(workspace)


@LINUX_ONLY
def test_a_running_recorded_process_wins_over_a_free_lane(tmp_path, spawned):  # noqa: F811
    # The producer keeps its guard until it exits, so this is not expected;
    # as a defence a free lane still never counts as gone while the recorded
    # process is provably running.
    workspace, lock_path, identity = _lane_file(tmp_path)
    child = _start_child(spawned)
    result = process_gone.observe(_facts(child, lock_path, identity))
    try:
        assert isinstance(result, process_gone.Alive)
        assert result.pid == child.pid
    finally:
        _close(result)
    # The lane taken for the check was given back.
    assert not _lane_is_busy(workspace)
    _kill_and_reap(child)
    gone = process_gone.observe(_facts_for_dead(child, lock_path, identity))
    try:
        assert gone == process_gone.Gone("lane_released")
        assert gone.lane is not None and gone.lane.acquired
    finally:
        _close(gone)


@LINUX_ONLY
def test_live_pid_with_a_wrong_recorded_start_is_gone_never_alive(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    real_start = repo_supervisor.start_identity(holder.pid)
    wrong_start = str(int(real_start) + 1)
    result = process_gone.observe(_facts(holder, lock_path, identity, start_identity=wrong_start))
    try:
        assert result == process_gone.Gone("pid_start_mismatch")
        assert result.lane is None
    finally:
        _close(result)
    assert holder.poll() is None
    assert _lane_is_busy(workspace)


@LINUX_ONLY
def test_a_different_boot_session_is_gone_even_with_a_live_holder(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    facts = _facts(holder, lock_path, identity)
    result = process_gone.observe(facts, boot_reader=lambda: "another-boot-session")
    try:
        assert result == process_gone.Gone("boot_changed")
        assert result.lane is None
    finally:
        _close(result)
    # The same facts on this boot are the live producer: the boot decided it.
    same_boot = process_gone.observe(facts)
    try:
        assert isinstance(same_boot, process_gone.Alive)
    finally:
        _close(same_boot)
    # An unreadable boot session is not a change.
    unreadable = process_gone.observe(facts, boot_reader=lambda: None)
    try:
        assert isinstance(unreadable, process_gone.Alive)
    finally:
        _close(unreadable)
    assert _lane_is_busy(workspace)


@LINUX_ONLY
def test_a_replaced_lock_inode_is_unproven_and_the_new_lane_is_not_kept(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    facts = _facts(holder, lock_path, identity)
    # The live holder keeps the old inode; the named lock file is now a new one.
    os.rename(lock_path, lock_path.with_name("replaced-lane.lock"))
    result = process_gone.observe(facts)
    try:
        assert result == process_gone.Unproven("guard_replaced")
    finally:
        _close(result)
    assert holder.poll() is None
    # The new inode was taken only to compare it, then given back.
    assert lock_path.exists() and (os.stat(lock_path).st_dev, os.stat(lock_path).st_ino) != identity
    assert not _lane_is_busy(workspace)


@LINUX_ONLY
def test_pid_absent_counts_only_in_the_recorded_pid_namespace(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    # Something else holds the lane, so the lane proof cannot decide.
    other = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = _start_child(spawned)
        facts = _facts(child, lock_path, identity)
        _kill_and_reap(child)
        same = process_gone.observe(facts)
        foreign = process_gone.observe(process_gone.ProducerFacts(
            pid=facts.pid, start_identity=facts.start_identity, boot_id=facts.boot_id,
            pid_namespace=(0, 0), guard_path=facts.guard_path, guard_identity=facts.guard_identity))
        try:
            assert same == process_gone.Gone("pid_absent")
            # A pid absent in another namespace is never evidence.
            assert foreign == process_gone.Unproven("lane_busy_unexplained")
        finally:
            _close(same)
            _close(foreign)
    finally:
        os.close(other)


@LINUX_ONLY
def test_an_exited_unreaped_producer_is_gone(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    other = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = _start_child(spawned)
        facts = _facts(child, lock_path, identity)
        pidfd = repo_supervisor.pidfd_open(child.pid)
        try:
            os.kill(child.pid, signal.SIGKILL)
            # Wait for the exit event itself; the child stays an unreaped zombie.
            readable, _, _ = select.select([pidfd], [], [], _EXIT_WATCHDOG_SECONDS)
            assert readable, "the killed child's pidfd never became readable"
        finally:
            os.close(pidfd)
        assert repo_supervisor.start_identity(child.pid) == facts.start_identity
        result = process_gone.observe(facts)
        try:
            assert result == process_gone.Gone("pid_exited")
        finally:
            _close(result)
        _reap_killed(child)
    finally:
        os.close(other)


def _reap_killed(process: subprocess.Popen) -> None:
    assert process.wait() == -signal.SIGKILL


@LINUX_ONLY
async def test_watch_exit_resolves_on_a_real_kill(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    result = process_gone.observe(_facts(holder, lock_path, identity))
    assert isinstance(result, process_gone.Alive)
    loop = asyncio.get_running_loop()
    try:
        exited = process_gone.watch_exit(result.pidfd, loop)
        assert not exited.done()
        repo_supervisor.pidfd_send(result.pidfd, signal.SIGKILL)
        # The exit event itself; no sleep or poll.
        assert await exited is None
        # The reader was removed when it fired.
        assert loop.remove_reader(result.pidfd) is False
    finally:
        result.close()
    assert holder.wait() == -signal.SIGKILL
    after = process_gone.observe(_facts_for_dead(holder, lock_path, identity))
    try:
        assert after == process_gone.Gone("lane_released")
    finally:
        _close(after)


def _facts_for_dead(process, lock_path, identity) -> process_gone.ProducerFacts:
    return process_gone.ProducerFacts(pid=process.pid, start_identity="0",
        boot_id=process_gone.current_boot_id(), pid_namespace=_pid_namespace(),
        guard_path=str(lock_path), guard_identity=identity)


@LINUX_ONLY
async def test_cancelling_watch_exit_removes_the_reader(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    result = process_gone.observe(_facts(holder, lock_path, identity))
    assert isinstance(result, process_gone.Alive)
    loop = asyncio.get_running_loop()
    try:
        exited = process_gone.watch_exit(result.pidfd, loop)
        exited.cancel()
        # One loop turn runs the done callback.
        await asyncio.sleep(0)
        assert exited.cancelled()
        assert loop.remove_reader(result.pidfd) is False
        # A future completed from outside (the child is still running) also drops its reader.
        outside = process_gone.watch_exit(result.pidfd, loop)
        outside.set_result(None)
        await asyncio.sleep(0)
        assert loop.remove_reader(result.pidfd) is False
    finally:
        result.close()
    assert holder.poll() is None


def _lock_bytes(lock_path: Path) -> tuple[bytes, int]:
    return lock_path.read_bytes(), os.stat(lock_path).st_mtime_ns


@LINUX_ONLY
def test_probe_mode_proves_without_keeping_or_writing_the_lane(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    facts = _facts(holder, lock_path, identity)
    before = _lock_bytes(lock_path)
    alive = process_gone.observe(facts, lane="probe")
    try:
        assert isinstance(alive, process_gone.Alive)
    finally:
        _close(alive)
    _kill_and_reap(holder)
    gone = process_gone.observe(facts, lane="probe")
    assert gone == process_gone.Gone("lane_released")
    # Probed, not kept: nothing to release, the lane is free, the file untouched.
    assert gone.lane is None
    assert _lock_bytes(lock_path) == before
    # (Checked before this contender: taking the lane rewrites its owner marker.)
    assert not _lane_is_busy(workspace)
    # Without a registration only the lane file is known; the probe still proves it.
    lane_only = process_gone.ProducerFacts.lane_only(workspace)
    assert process_gone.observe(lane_only, lane="probe") == process_gone.Gone("lane_released")
    assert not _lane_is_busy(workspace)


@LINUX_ONLY
def test_skip_mode_never_touches_the_lane(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    child = _start_child(spawned)
    other = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        facts = _facts(child, lock_path, identity)
        # A running recorded pid is alive on the pid proof alone; the busy
        # lane held by someone else is not even looked at.
        alive = process_gone.observe(facts, lane="skip")
        try:
            assert isinstance(alive, process_gone.Alive)
        finally:
            _close(alive)
        _kill_and_reap(child)
        assert process_gone.observe(facts, lane="skip") == process_gone.Gone("pid_absent")
        # With no pid to prove, skip is unproven rather than a guess.
        assert process_gone.observe(process_gone.ProducerFacts.lane_only(workspace),
            lane="skip") == process_gone.Unproven("lane_not_checked")
    finally:
        os.close(other)
    with pytest.raises(ValueError, match="process_gone_lane_mode"):
        process_gone.observe(facts, lane="keep")


@LINUX_ONLY
def test_pidfd_fdinfo_names_the_recorded_pid(tmp_path, spawned):  # noqa: F811
    child = _start_child(spawned)
    pidfd = repo_supervisor.pidfd_open(child.pid)
    try:
        assert process_gone._pidfd_target(pidfd) == child.pid
    finally:
        os.close(pidfd)
    _kill_and_reap(child)


@LINUX_ONLY
def test_a_start_mismatch_counts_only_when_fdinfo_confirms_the_pid(tmp_path, spawned, monkeypatch):  # noqa: F811
    workspace, lock_path, identity = _lane_file(tmp_path)
    holder = _start_child(spawned, holding=lock_path)
    wrong = _facts(holder, lock_path, identity, start_identity=str(int(repo_supervisor.start_identity(holder.pid)) + 1))
    # A /proc from another pid namespace shows another number for the pidfd:
    # then /proc identities describe someone else and prove nothing.
    monkeypatch.setattr(process_gone, "_pidfd_target", lambda pidfd: holder.pid + 1)
    assert process_gone.observe(wrong) == process_gone.Unproven("lane_busy_unexplained")
    right = process_gone.observe(_facts(holder, lock_path, identity))
    try:
        # Nor is a running process with the right identity then alive.
        assert right == process_gone.Unproven("lane_busy_unexplained")
    finally:
        _close(right)
    # Unreadable fdinfo (an old kernel) keeps a mismatch unproven too.
    monkeypatch.setattr(process_gone, "_pidfd_target", lambda pidfd: None)
    assert process_gone.observe(wrong) == process_gone.Unproven("lane_busy_unexplained")
    # The kernel reports -1 once the process behind the pidfd is gone.
    monkeypatch.setattr(process_gone, "_pidfd_target", lambda pidfd: -1)
    assert process_gone.observe(wrong) == process_gone.Gone("pid_exited")
    monkeypatch.undo()
    assert process_gone.observe(wrong) == process_gone.Gone("pid_start_mismatch")
    assert _lane_is_busy(workspace)


# ── Pure checks (every platform) ──────────────────────────────────────


def test_off_linux_everything_is_unproven_platform(monkeypatch):
    monkeypatch.setattr(process_gone, "_host_platform", lambda: "darwin")
    facts = process_gone.ProducerFacts(pid=1, start_identity="1", boot_id="boot",
        pid_namespace=(1, 1), guard_path="/nowhere/.repo-repair-execution.lock", guard_identity=(1, 1))
    assert process_gone.observe(facts, boot_reader=lambda: "another-boot") == process_gone.Unproven("platform")


def test_the_classifier_takes_no_clock_input():
    assert list(inspect.signature(process_gone.observe).parameters) == ["facts", "boot_reader", "lane"]
    assert list(inspect.signature(process_gone.watch_exit).parameters) == ["pidfd", "loop"]
    fields = set(process_gone.ProducerFacts.__dataclass_fields__)
    assert fields == {"pid", "start_identity", "boot_id", "pid_namespace", "guard_path", "guard_identity"}
    forbidden = ("time", "clock", "now", "deadline", "timeout", "elapsed", "expir", "lease", "ttl")
    names = [*inspect.signature(process_gone.observe).parameters, *fields]
    assert not [name for name in names if any(word in name for word in forbidden)]
    tree = ast.parse(Path(process_gone.__file__).read_text(encoding="utf-8"))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {(node.module or "") for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not imported & {"time", "datetime", "src.utils.clock"}


def test_the_module_is_held_to_the_clock_seam():
    import importlib.util
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("_determinism", root / "scripts/check_test_determinism.py")
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve annotations through sys.modules (Python 3.12).
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    assert "execution/process_gone.py" in module.CLOCK_SEAM_MODULES
    assert module.scan_clock_seam(root / "backend/src", root, modules=("execution/process_gone.py",)) == []


def test_facts_from_a_registration_and_malformed_input():
    registration = {"guard_path": "/w/.repo-repair-execution.lock",
        "ready": {"pid": 42, "start_identity": "123", "boot_id": "b", "guard_identity": [7, 8]},
        "native_host_binding": {"pid_namespace": [3, 4]}}
    facts = process_gone.ProducerFacts.from_registration(registration)
    assert facts == process_gone.ProducerFacts(pid=42, start_identity="123", boot_id="b",
        pid_namespace=(3, 4), guard_path="/w/.repo-repair-execution.lock", guard_identity=(7, 8))
    with pytest.raises(ValueError, match="process_gone_registration_malformed"):
        process_gone.ProducerFacts.from_registration({"ready": {}})
    with pytest.raises(ValueError, match="process_gone_pid_malformed"):
        process_gone.ProducerFacts.from_registration({**registration, "ready": {**registration["ready"], "pid": 0}})
    with pytest.raises(ValueError, match="process_gone_identity_malformed"):
        process_gone.ProducerFacts.from_registration({**registration, "native_host_binding": {"pid_namespace": [1]}})
    with pytest.raises(TypeError, match="process_gone_facts_required"):
        process_gone.observe(registration)
