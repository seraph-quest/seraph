"""Read-only restart classifier (#1063, ADR-043, slice 3).

* One table row per crash point of the design (section 2) through the pure
  ``classify``. Publication rows 12 to 14 belong to the publication
  classifier of slice 7 and are not decided here.
* ``dispatch_marker_state``: absent only when it can be, never guessed.
* ``gather_facts`` against real producer directories on Linux: a real
  producer process for the not-dispatched and still-running cases, and the
  genuine signed fixture journey for a registered producer found by a cold
  service. Nothing is written: database rows, producer files and the lane
  file are compared before and after.
* Same-boot projections are unchanged: a Root that is not a boot orphan is
  projected exactly as before.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src.execution import process_gone
from src.execution import repo_original_producer as producer
from src.execution import repo_supervisor
from src.workflows import repo_restart_recovery as restart
from src.workflows import repo_repair_source_recovery as recovery
from src.workflows.repair_capacity import RepoRepairCapacityLane
from tests.repository_admission_lifecycle import repository_admission_signer  # noqa: F401  (fixture)
from tests.support.processes import spawned  # noqa: F401  (fixture)
from tests.test_general_task_planner import accounting_db, forbid_external_inference  # noqa: F401  (fixtures)


def _pidfd_platform_ready() -> bool:
    try:
        repo_supervisor.platform_ready()
    except (ValueError, OSError):
        return False
    return True


LINUX_ONLY = pytest.mark.skipif(not _pidfd_platform_ready(),
    reason="needs the supervisor's Linux x86_64 pidfd, /proc start identity and pid namespaces")

# The frontend's validateSourceRecovery reason pattern (RepoRepairInspector.tsx).
FRONTEND_REASON = re.compile(r"^[a-z][a-z0-9_]{0,127}$")


# ── The decision table, one row per crash point ───────────────────────


def _facts(**overrides) -> restart.RestartFacts:
    """An orphan whose registered producer is gone; each row changes what it needs."""
    values = dict(job_id="root", iteration_id="iteration", settled=False, model_call_open=False,
        intent=True, registered=True, result_recorded=False, stop_requested=False,
        producer_directory="present", marker="present", completion="absent", completion_error=None,
        completion_outcome=None, isolated=False, stage="present", producer="gone",
        producer_proof="lane_released")
    values.update(overrides)
    return restart.RestartFacts(**values)


ROWS = [
    # (design row, case, facts, action, reason, classification, effects)
    ("1", "model call interrupted",
        _facts(intent=False, registered=False, model_call_open=True, producer="not_observed",
            producer_proof=None, marker="unknown", producer_directory="absent"),
        "close_no_result", "restart_model_call_interrupted", "model_call_interrupted", "none"),
    ("2", "awaiting approval",
        _facts(intent=False, registered=False, producer="not_observed", producer_proof=None,
            marker="unknown", producer_directory="absent"),
        "no_action", "restart_no_open_execution", None, None),
    ("3", "approval transaction not committed (same state as 2)",
        _facts(intent=False, registered=False, producer="not_observed", producer_proof=None,
            marker="unknown", producer_directory="absent", stage="unknown"),
        "no_action", "restart_no_open_execution", None, None),
    ("4", "intent, producer never launched",
        _facts(registered=False, producer_directory="absent", marker="unknown", stage="unknown"),
        "close_no_result", "restart_not_dispatched", "not_dispatched", "none"),
    ("4", "intent, admission written, not registered, unisolated",
        _facts(registered=False, marker="absent"),
        "close_no_result", "restart_not_dispatched", "not_dispatched", "none"),
    ("5", "registered, no ACK, isolated",
        _facts(marker="absent", isolated=True, producer_proof="pid_exited"),
        "close_no_result", "restart_not_dispatched", "not_dispatched", "none"),
    ("5", "registered, no ACK, unisolated: an absent marker proves nothing",
        _facts(marker="absent"),
        "blocked", "restart_commands_unproven_outside_sandbox", None, None),
    ("5", "registered, no ACK, unisolated, after a reboot",
        _facts(marker="absent", producer_proof="boot_changed"),
        "close_no_result", "restart_lost_after_reboot", "lost_after_reboot", "unknown_outside_sandbox"),
    ("6", "command running, backend only died",
        _facts(producer="alive", producer_proof="alive"),
        "await_exit", "restart_producer_finishing", None, None),
    ("7a", "producer killed, commands isolated",
        _facts(isolated=True),
        "close_no_result", "restart_interrupted_confined", "interrupted_confined", "confined_to_stage"),
    ("7b", "producer killed, commands not isolated, same boot",
        _facts(producer_proof="pid_absent"),
        "blocked", "restart_commands_unproven_outside_sandbox", None, None),
    ("7c", "producer killed, not isolated, after a reboot",
        _facts(producer_proof="boot_changed"),
        "close_no_result", "restart_lost_after_reboot", "lost_after_reboot", "unknown_outside_sandbox"),
    ("7c", "producer killed, isolated, after a reboot",
        _facts(producer_proof="boot_changed", isolated=True),
        "close_no_result", "restart_interrupted_confined", "interrupted_confined", "confined_to_stage"),
    ("8", "completion valid, result not recorded",
        _facts(completion="valid", completion_outcome="completed_requested_checks"),
        "adopt", "restart_result_recoverable", None, None),
    ("8", "interrupted prefix completion is adopted too (held_partial later)",
        _facts(completion="valid", completion_outcome="interrupted_prefix", isolated=True),
        "adopt", "restart_result_recoverable", None, None),
    ("9", "result recorded, lane not handed back",
        _facts(result_recorded=True, producer="not_observed", producer_proof=None, completion="valid"),
        "resume", "restart_result_recorded", None, None),
    ("10", "Stop requested, no open execution",
        _facts(intent=False, stop_requested=True, producer="not_observed", producer_proof=None),
        "resume", "restart_stop_resumes", None, None),
    ("10", "Stop requested after the result was recorded",
        _facts(result_recorded=True, stop_requested=True, producer="not_observed", producer_proof=None),
        "resume", "restart_stop_resumes", None, None),
    ("11", "reconciler crashed after removing the stage (as 7a)",
        _facts(isolated=True, stage="absent"),
        "close_no_result", "restart_interrupted_confined", "interrupted_confined", "confined_to_stage"),
    ("11", "reconciler crashed after removing the stage (as 4)",
        _facts(registered=False, marker="absent", stage="absent"),
        "close_no_result", "restart_not_dispatched", "not_dispatched", "none"),
    ("15", "adoption artifact written, transaction not committed",
        _facts(completion="valid", completion_outcome="completed_requested_check_failure"),
        "adopt", "restart_result_recoverable", None, None),
    ("16", "lane held by a process nobody can explain",
        _facts(producer="unproven", producer_proof="lane_busy_unexplained"),
        "blocked", "restart_lane_busy_unexplained", None, None),
]

EXTRA_ROWS = [
    ("invalid completion, descendants gone",
        _facts(completion="invalid", completion_error="original_producer_signature_invalid", isolated=True),
        "close_no_result", "restart_evidence_invalid", "evidence_invalid", "confined_to_stage"),
    ("invalid completion after a reboot, unisolated",
        _facts(completion="invalid", completion_error="original_producer_output_changed",
            producer_proof="boot_changed"),
        "close_no_result", "restart_evidence_invalid", "evidence_invalid", "unknown_outside_sandbox"),
    ("invalid completion, descendants unproven",
        _facts(completion="invalid", completion_error="original_producer_signature_invalid"),
        "blocked", "restart_evidence_invalid_unproven", None, None),
    ("a database restored without the registration, marker present",
        _facts(registered=False, marker="present"),
        "blocked", "restart_commands_unproven_outside_sandbox", None, None),
    ("not registered, marker unreadable in an existing directory",
        _facts(registered=False, marker="unknown"),
        "blocked", "restart_commands_unproven_outside_sandbox", None, None),
    ("isolated but the marker is unknown (pre-marker admission)",
        _facts(isolated=True, marker="unknown", producer_proof="pid_absent"),
        "close_no_result", "restart_interrupted_confined", "interrupted_confined", "confined_to_stage"),
    ("producer unproven off Linux",
        _facts(producer="unproven", producer_proof="platform"),
        "blocked", "restart_platform", None, None),
    ("producer unproven with the lane not checked",
        _facts(producer="unproven", producer_proof="lane_not_checked"),
        "blocked", "restart_lane_not_checked", None, None),
    ("an alive producer wins over a valid completion",
        _facts(producer="alive", producer_proof="alive", completion="valid"),
        "await_exit", "restart_producer_finishing", None, None),
    ("a settled Root needs nothing",
        _facts(settled=True, model_call_open=True),
        "no_action", "restart_settled", None, None),
]


@pytest.mark.parametrize("row,case,facts,action,reason,classification,effects", ROWS,
                         ids=[row[0] + ": " + row[1] for row in ROWS])
def test_every_crash_point_of_the_design_classifies(row, case, facts, action, reason, classification, effects):
    decision = restart.classify(facts)
    assert (decision.action, decision.reason, decision.classification, decision.effects) == (
        action, reason, classification, effects)
    # Pure: the same facts give the same decision.
    assert restart.classify(dataclasses.replace(facts)) == decision


@pytest.mark.parametrize("case,facts,action,reason,classification,effects", EXTRA_ROWS,
                         ids=[row[0] for row in EXTRA_ROWS])
def test_evidence_and_proof_edges_classify(case, facts, action, reason, classification, effects):
    decision = restart.classify(facts)
    assert (decision.action, decision.reason, decision.classification, decision.effects) == (
        action, reason, classification, effects)


def test_the_table_covers_every_restart_row_of_the_design():
    covered = {row[0] for row in ROWS}
    assert covered == {"1", "2", "3", "4", "5", "6", "7a", "7b", "7c", "8", "9", "10", "11", "15", "16"}


def test_descendants_gone_needs_a_gone_producer_and_isolation_or_a_reboot():
    assert restart.descendants_gone(_facts(isolated=True)) == "isolated_producer_gone"
    assert restart.descendants_gone(_facts(producer_proof="boot_changed")) == "boot_changed"
    assert restart.descendants_gone(_facts()) is None
    assert restart.descendants_gone(_facts(isolated=True, producer="alive", producer_proof="alive")) is None
    assert restart.descendants_gone(_facts(isolated=True, producer="unproven",
        producer_proof="lane_busy_unexplained")) is None
    # A close always names its descendants proof when commands may have run.
    for _row, _case, facts, action, _reason, classification, _effects in ROWS:
        decision = restart.classify(facts)
        if classification in {"interrupted_confined", "lost_after_reboot", "evidence_invalid"}:
            assert decision.descendants_gone is not None


def test_every_reason_fits_the_existing_projection_and_frontend():
    reasons = {restart.classify(row[2]).reason for row in ROWS} | {restart.classify(row[1]).reason for row in EXTRA_ROWS}
    for reason_code in reasons:
        assert reason_code.startswith("restart_") and FRONTEND_REASON.fullmatch(reason_code)
        for state in ("held_unknown", "pending_original_producer"):
            recovery.RepositorySourceRecoveryProjection(state=state, reason=reason_code,
                physical_hold=True, original_result=None)


def test_classify_takes_only_facts():
    with pytest.raises(TypeError, match="restart_facts_required"):
        restart.classify({"intent": True})
    fields = set(restart.RestartFacts.__dataclass_fields__)
    forbidden = ("time", "clock", "now", "deadline", "timeout", "elapsed", "expir", "lease", "ttl", "age")
    # Whole name parts, so "settled" or "stage" do not count as "ttl" or "age".
    assert not [name for name in fields
        if any(part.startswith(word) for part in name.split("_") for word in forbidden)]


def test_the_module_is_held_to_the_clock_seam():
    import importlib.util
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("_determinism_restart", root / "scripts/check_test_determinism.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    for name in ("workflows/repo_restart_recovery.py", "execution/crashpoints.py"):
        assert name in module.CLOCK_SEAM_MODULES
        assert module.scan_clock_seam(root / "backend/src", root, modules=(name,)) == []


# ── The dispatch marker, three ways ───────────────────────────────────


def _producer_directory(tmp_path: Path) -> Path:
    directory = tmp_path / "producer"
    directory.mkdir(mode=0o700)
    return directory


MARKER_ERA = {"original_producer": {"dispatch_marker": producer.DISPATCH_FILE}}


def test_marker_absent_only_for_a_marker_era_admission_in_a_readable_directory(tmp_path):
    directory = _producer_directory(tmp_path)
    assert producer.dispatch_marker_state(directory, MARKER_ERA) == "absent"
    identity = os.stat(directory)
    assert producer.dispatch_marker_state(directory, MARKER_ERA,
        directory_identity=[identity.st_dev, identity.st_ino]) == "absent"
    # A pre-marker admission, a missing or malformed admission: never absent.
    assert producer.dispatch_marker_state(directory, {"original_producer": {}}) == "unknown"
    assert producer.dispatch_marker_state(directory, {"original_producer": {"dispatch_marker": "other.json"}}) == "unknown"
    assert producer.dispatch_marker_state(directory, None) == "unknown"
    assert producer.dispatch_marker_state(directory, {}) == "unknown"
    # Another directory under the recorded name, a missing one, a shared one.
    assert producer.dispatch_marker_state(directory, MARKER_ERA,
        directory_identity=[identity.st_dev, identity.st_ino + 1]) == "unknown"
    assert producer.dispatch_marker_state(tmp_path / "missing", MARKER_ERA) == "unknown"
    directory.chmod(0o750)
    try:
        assert producer.dispatch_marker_state(directory, MARKER_ERA) == "unknown"
    finally:
        directory.chmod(0o700)


def test_any_marker_entry_is_present(tmp_path):
    directory = _producer_directory(tmp_path)
    (directory / producer.DISPATCH_FILE).write_bytes(b"not even json")
    assert producer.dispatch_marker_state(directory, MARKER_ERA) == "present"
    (directory / producer.DISPATCH_FILE).unlink()
    (directory / producer.DISPATCH_FILE).mkdir()
    assert producer.dispatch_marker_state(directory, MARKER_ERA) == "present"
    # A pre-marker admission still cannot say absent, but nor does it hide nothing.
    assert producer.dispatch_marker_state(directory, {"original_producer": {}}) == "unknown"


# ── gather_facts against real producer directories (Linux) ────────────


def _workspace_lane(tmp_path: Path) -> tuple[Path, Path, tuple[int, int]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    lane = RepoRepairCapacityLane(workspace).acquire()
    try:
        return workspace, lane.lock_path, lane.lock_identity
    finally:
        lane.release()


def _start_real_producer(tmp_path, spawned, lock_path, *, isolation):  # noqa: F811
    """A real producer process on a minimal marker-era admission, holding the lane
    descriptor it inherits (this process drops its copy, as after a restart)."""
    directory = tmp_path / "artifacts" / "original-producers" / "iteration"
    directory.mkdir(parents=True, mode=0o700)
    for parent in (directory.parent, directory.parent.parent):
        parent.chmod(0o700)
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    guard = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    parent_socket, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    admission = {"deadline_at": 10 ** 9, "stage": str(stage),
        "original_producer": {"dispatch_marker": producer.DISPATCH_FILE, "directory": str(directory),
            "nonce": producer.secrets.token_hex(32), "sources": producer.original_producer_sources(),
            "max_output_bytes": 4096, "stage_identity": [os.stat(stage).st_dev, os.stat(stage).st_ino],
            "job": {"execution_deadline_at": "2999-01-01T00:00:00+00:00"}}}
    if isolation:
        # Never activated here: the producer reads it only after the ACK.
        admission["isolation"] = {"payload": {}}
    request = directory / "admission.json"
    request.write_bytes(producer.canonical(admission))
    request.chmod(0o600)
    try:
        process = spawned.popen([sys.executable, "-I", "-B", producer.__file__, str(request),
            str(child.fileno()), str(guard)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, pass_fds=(child.fileno(), guard), start_new_session=True)
    finally:
        child.close()
        os.close(guard)
    ready = producer.receive(parent_socket, 10 ** 9)
    assert ready["kind"] == "ready" and ready["pid"] == process.pid
    return directory, parent_socket, process, ready


def _registration(directory: Path, ready: dict, lock_path: Path) -> dict:
    """The registration fields ``gather_facts`` reads, as the parent would commit them."""
    projection = {key: value for key, value in ready.items() if key != "kind"}
    namespace = os.stat("/proc/self/ns/pid")
    admission = json.loads((directory / "admission.json").read_bytes())
    stage = os.stat(admission["stage"])
    return {"schema": producer.PROFILE_V2, "directory_path": str(directory),
        "admission_digest": projection["admission_digest"], "ready": projection,
        "ready_digest": producer.digest(producer.canonical(projection)),
        "guard_path": str(lock_path), "native_host_binding": {"pid_namespace": [namespace.st_dev, namespace.st_ino]},
        "stage_identity": [stage.st_dev, stage.st_ino], "monotonic_deadline": admission["deadline_at"],
        "execution_deadline_at": admission["original_producer"]["job"]["execution_deadline_at"],
        "original_deadline_at": admission["original_producer"]["job"]["execution_deadline_at"]}


def _journal(*, registered: bool) -> dict:
    return {"settled": False, "stop_requested": False, "iteration_id": "iteration", "iteration_index": 1,
        "model_call_open": False, "intent": True, "registered": registered, "result_recorded": False}


def _snapshot(directory: Path, lock_path: Path) -> dict:
    return {"files": sorted((path.name, path.read_bytes()) for path in directory.iterdir() if path.is_file()),
        "lock": (lock_path.read_bytes(), os.stat(lock_path).st_mtime_ns)}


def _service(workspace: Path, tmp_path: Path):
    return SimpleNamespace(_workspace=lambda: workspace, sandbox=SimpleNamespace(workspace_dir=str(tmp_path)))


def _kill(process) -> None:
    from src.execution.process_reap import kill_then_reap

    def send(signum):
        try:
            process.send_signal(signum)
        except ProcessLookupError:
            return False
        return True
    assert kill_then_reap(process, send_signal=send).status == "killed_and_reaped"


@LINUX_ONLY
@pytest.mark.parametrize("isolation", [False, True])
def test_real_producer_before_ack_alive_then_gone_without_dispatch(tmp_path, spawned, isolation):  # noqa: F811
    workspace, lock_path, _identity = _workspace_lane(tmp_path)
    directory, parent_socket, process, ready = _start_real_producer(tmp_path, spawned, lock_path,
        isolation=isolation)
    try:
        registration = _registration(directory, ready, lock_path)
        service = _service(workspace, tmp_path)
        before = _snapshot(directory, lock_path)
        running = restart._facts_from(service, "root", _journal(registered=True), registration,
            lane="probe", boot_reader=process_gone.current_boot_id)
        assert (running.producer, running.producer_proof) == ("alive", "alive")
        assert running.marker == "absent" and running.completion == "absent"
        assert running.isolated is isolation and running.stage == "present"
        assert restart.classify(running).action == "await_exit"
        # Read-only displays never touch the lane: the pid proof alone.
        shown = restart._facts_from(service, "root", _journal(registered=True), registration,
            lane="skip", boot_reader=process_gone.current_boot_id)
        assert shown.producer == "alive"
        assert _snapshot(directory, lock_path) == before
        # The restarted backend never ACKs; the producer dies with no marker.
        _kill(process)
        gone = restart._facts_from(service, "root", _journal(registered=True), registration,
            lane="probe", boot_reader=process_gone.current_boot_id)
        assert gone.producer == "gone" and gone.marker == "absent" and gone.completion == "absent"
        decision = restart.classify(gone)
        if isolation:
            assert (decision.action, decision.classification) == ("close_no_result", "not_dispatched")
        else:
            # Without isolation an absent marker proves nothing (a command could delete it).
            assert (decision.action, decision.reason) == ("blocked", "restart_commands_unproven_outside_sandbox")
        # Nothing was written, and the lane was only probed: it is free now.
        assert _snapshot(directory, lock_path) == before
        contender = RepoRepairCapacityLane(workspace)
        assert contender.try_acquire()
        contender.release()
    finally:
        parent_socket.close()


@LINUX_ONLY
def test_real_producer_after_ack_leaves_a_marker_and_exits_with_the_lane(tmp_path, spawned):  # noqa: F811
    workspace, lock_path, _identity = _workspace_lane(tmp_path)
    directory, parent_socket, process, ready = _start_real_producer(tmp_path, spawned, lock_path,
        isolation=False)
    try:
        registration = _registration(directory, ready, lock_path)
        producer.send(parent_socket, {"kind": "registered",
            "registration_digest": producer.digest(producer.canonical(registration)),
            "ready_digest": registration["ready_digest"]})
        # The minimal admission fails in the supervisor after the marker; the
        # producer exits, and only its exit releases the lane it inherited.
        _stdout, stderr = process.communicate()
    finally:
        parent_socket.close()
    assert process.returncode != 0, stderr
    service = _service(workspace, tmp_path)
    facts = restart._facts_from(service, "root", _journal(registered=True), registration,
        lane="probe", boot_reader=process_gone.current_boot_id)
    assert facts.marker == "present" and facts.completion == "absent" and facts.producer == "gone"
    assert facts.producer_proof in {"lane_released", "pid_absent"}
    assert restart.classify(facts).reason == "restart_commands_unproven_outside_sandbox"
    after_reboot = restart._facts_from(service, "root", _journal(registered=True), registration,
        lane="probe", boot_reader=lambda: "another-boot-session")
    assert restart.classify(after_reboot).classification == "lost_after_reboot"
    # A garbage completion is invalid evidence, never a result.
    (directory / "completion.json").write_bytes(b"{}")
    (directory / "completion.json").chmod(0o600)
    invalid = restart._facts_from(service, "root", _journal(registered=True), registration,
        lane="probe", boot_reader=process_gone.current_boot_id)
    assert invalid.completion == "invalid" and invalid.completion_error
    assert restart.classify(invalid).reason == "restart_evidence_invalid_unproven"


@LINUX_ONLY
def test_unregistered_iteration_reads_the_lane_and_directory_only(tmp_path):
    workspace, lock_path, _identity = _workspace_lane(tmp_path)
    service = _service(workspace, tmp_path)
    # The producer never launched: no directory at all, the lane is free.
    facts = restart._facts_from(service, "root", _journal(registered=False), None,
        lane="probe", boot_reader=process_gone.current_boot_id)
    assert facts.producer_directory == "absent" and facts.marker == "unknown"
    assert (facts.producer, facts.producer_proof) == ("gone", "lane_released")
    assert restart.classify(facts).classification == "not_dispatched"
    # Someone holds the lane: nothing is proven, nothing is concluded.
    holder = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = restart._facts_from(service, "root", _journal(registered=False), None,
            lane="probe", boot_reader=process_gone.current_boot_id)
        assert busy.producer == "unproven"
        assert restart.classify(busy).reason == "restart_lane_busy_unexplained"
    finally:
        os.close(holder)


# ── A registered producer found by a cold service, and the projection ─


@LINUX_ONLY
@pytest.mark.asyncio
async def test_cold_service_classifies_the_genuine_signed_completion_without_writing(
        accounting_db, monkeypatch, repository_admission_signer):  # noqa: F811
    from tests.test_repo_source_recovered_finalizer import _rows, _signed_ownerless_fixture
    flow = await _signed_ownerless_fixture(accounting_db, monkeypatch, "test_python")
    cold, jobs = flow["service"], flow["jobs"]
    job_id = flow["kwargs"]["job_id"]
    registration = flow["registration"]
    directory = Path(registration["directory_path"])
    lock_path = Path(registration["guard_path"])
    before_rows = await _rows(jobs)
    before_files = _snapshot(directory, lock_path)
    async with jobs._session() as db:
        root = await jobs._fetch(db, job_id)
        await _classify_cold(cold, jobs, root, job_id, registration, directory)
    # Classified and projected; nothing written anywhere.
    assert await _rows(jobs) == before_rows
    assert _snapshot(directory, lock_path) == before_files


async def _classify_cold(cold, jobs, root, job_id, registration, directory):
    # Same boot, nothing recorded as orphaned yet: the projection is exactly as before.
    assert cold._restart_orphans is None
    unchanged = recovery.repository_source_recovery_projection(cold, jobs, root)
    assert (unchanged["state"], unchanged["reason"]) == ("held_unknown", "original_completion_unproven")
    assert restart.restart_projection(cold, root) is None

    assert await restart.record_boot_orphans(cold) == frozenset({job_id})
    with pytest.raises(RuntimeError, match="already_recorded"):
        await restart.record_boot_orphans(cold)
    facts = restart.gather_facts(cold, root)
    assert facts.intent and facts.registered and not facts.result_recorded
    assert facts.iteration_id == registration["iteration_id"]
    assert facts.marker == "present"
    assert facts.completion == "valid", facts.completion_error
    assert facts.producer == "gone"
    admission = json.loads((directory / "admission.json").read_bytes())
    assert facts.isolated is (type(admission.get("isolation")) is dict)
    assert restart.classify(facts) == restart.Decision("adopt", "restart_result_recoverable")
    projected = recovery.repository_source_recovery_projection(cold, jobs, root)
    assert {key: projected[key] for key in ("state", "reason", "physical_hold", "original_result")} == {
        "state": "held_unknown", "reason": "restart_result_recoverable",
        "physical_hold": unchanged["physical_hold"], "original_result": None}

    # Without the completion only the marker is left: commands may have run
    # outside the sandbox (or confined, when the admission was isolated).
    retained = directory / "completion.json"
    saved = retained.read_bytes()
    retained.unlink()
    try:
        missing = restart.gather_facts(cold, root)
        assert missing.completion == "absent" and missing.marker == "present"
        expected = "restart_interrupted_confined" if missing.isolated else "restart_commands_unproven_outside_sandbox"
        assert restart.classify(missing).reason == expected
        assert recovery.repository_source_recovery_projection(cold, jobs, root)["reason"] == expected
    finally:
        retained.write_bytes(saved)
        retained.chmod(0o600)


@pytest.mark.asyncio
async def test_boot_orphans_are_recorded_only_before_anything_is_launched():
    launched = SimpleNamespace(_restart_orphans=None, _iterative_process_callbacks={"iteration": object()},
        _iterative_lanes={}, _iterative_model_callbacks={})
    with pytest.raises(RuntimeError, match="repository_restart_orphans_after_launch"):
        await restart.record_boot_orphans(launched)
    assert launched._restart_orphans is None


def test_only_boot_orphans_get_restart_reasons(monkeypatch):
    run = SimpleNamespace(run_identity="root")
    calls = []

    def facts(service, run_, *, lane):
        calls.append(lane)
        return _facts(producer="alive", producer_proof="alive")

    monkeypatch.setattr(restart, "gather_facts", facts)
    # Not computed (every same-boot service), empty, or another Root: unchanged.
    for orphans in (None, frozenset(), frozenset({"other"})):
        assert restart.restart_projection(SimpleNamespace(_restart_orphans=orphans), run) is None
    assert restart.restart_projection(SimpleNamespace(), run) is None
    assert calls == []
    orphan = SimpleNamespace(_restart_orphans=frozenset({"root"}))
    assert restart.restart_projection(orphan, run) == ("pending_original_producer", "restart_producer_finishing")
    # The projection never contends for the lane.
    assert calls == ["skip"]
    monkeypatch.setattr(restart, "gather_facts", lambda service, run_, *, lane: _facts(isolated=True))
    assert restart.restart_projection(orphan, run) == ("held_unknown", "restart_interrupted_confined")


# ── ADR-043 slice 7: publication restart classifier (rows 12-14) ──────


def _pub_facts(**overrides) -> restart.PublicationRestartFacts:
    values = dict(
        job_id="pub-1",
        settled=False,
        local_commit_state=restart.PublicationLocalCommitState.IN_PROGRESS,
        remote_intent_state=restart.PublicationRemoteIntentState.ABSENT,
        remote_readback_verified=False,
        local_producer="gone",
        local_producer_proof="pid_absent",
        remote_intent_effects=(),
        unresolved_remote_effects=(),
    )
    values.update(overrides)
    return restart.PublicationRestartFacts(**values)


def test_slice7_publication_restart_rows_12_to_14():
    # Row 12: interrupted local commit, no remote intent -> fail cleanly stating "nothing was sent to GitHub".
    local_interrupted = restart.classify_publication_restart(_pub_facts())
    assert local_interrupted.action is restart.PublicationRestartAction.FAIL_NOTHING_SENT
    assert local_interrupted.nothing_sent_to_github is True
    assert local_interrupted.replay_allowed is False
    assert local_interrupted.readback_only is False
    assert "nothing was sent to GitHub" in local_interrupted.message

    # Completed local commit with zero remote intent -> same D7 rule: never auto-replay remote writes.
    local_done_no_remote = restart.classify_publication_restart(
        _pub_facts(local_commit_state=restart.PublicationLocalCommitState.COMPLETED)
    )
    assert local_done_no_remote.action is restart.PublicationRestartAction.FAIL_NOTHING_SENT
    assert local_done_no_remote.nothing_sent_to_github is True
    assert local_done_no_remote.replay_allowed is False
    assert "nothing was sent to GitHub" in local_done_no_remote.message

    # Local producer still alive with zero remote intent -> await exit.
    local_alive = restart.classify_publication_restart(
        _pub_facts(local_producer="alive", local_producer_proof="alive")
    )
    assert local_alive.action is restart.PublicationRestartAction.AWAIT_EXIT
    assert local_alive.replay_allowed is False

    # Local producer unproven during in-progress local commit -> fail closed blocked.
    local_unproven = restart.classify_publication_restart(
        _pub_facts(local_producer="unproven", local_producer_proof="lane_busy_unexplained")
    )
    assert local_unproven.action is restart.PublicationRestartAction.BLOCKED
    assert local_unproven.replay_allowed is False

    # Row 13: remote intent recorded, readback incomplete -> GET readback ONLY, never replay write!
    remote_intent = restart.classify_publication_restart(
        _pub_facts(
            local_commit_state=restart.PublicationLocalCommitState.COMPLETED,
            remote_intent_state=restart.PublicationRemoteIntentState.PRESENT,
            remote_readback_verified=False,
            remote_intent_effects=("pub-1:pr",),
            unresolved_remote_effects=("pub-1:pr",),
        )
    )
    assert remote_intent.action is restart.PublicationRestartAction.READBACK_ONLY
    assert remote_intent.readback_only is True
    assert remote_intent.replay_allowed is False
    assert remote_intent.nothing_sent_to_github is False

    # Row 14: remote intent recorded and PR readback verified -> finalize without replaying write.
    remote_verified = restart.classify_publication_restart(
        _pub_facts(
            local_commit_state=restart.PublicationLocalCommitState.COMPLETED,
            remote_intent_state=restart.PublicationRemoteIntentState.PRESENT,
            remote_readback_verified=True,
            pr_readback_verified=True,
            remote_intent_effects=("pub-1:pr",),
            unresolved_remote_effects=(),
        )
    )
    assert remote_verified.action is restart.PublicationRestartAction.FINALIZE_READBACK
    assert remote_verified.readback_only is True
    assert remote_verified.replay_allowed is False

    # Medium #7: intermediate readbacks ONLY (blob/tree/commit/branch, NO PR readback) -> READBACK_ONLY, never FINALIZE!
    partial_readback = restart.classify_publication_restart(
        _pub_facts(
            local_commit_state=restart.PublicationLocalCommitState.COMPLETED,
            remote_intent_state=restart.PublicationRemoteIntentState.PRESENT,
            remote_readback_verified=True,
            pr_readback_verified=False,
            remote_intent_effects=("pub-1:blob_0", "pub-1:tree"),
            unresolved_remote_effects=(),
        )
    )
    assert partial_readback.action is restart.PublicationRestartAction.READBACK_ONLY
    assert partial_readback.readback_only is True
    assert partial_readback.replay_allowed is False

    # Settled publication -> no_action.
    settled = restart.classify_publication_restart(_pub_facts(settled=True))
    assert settled.action is restart.PublicationRestartAction.NO_ACTION
    assert settled.replay_allowed is False

    # Corrupt/unknown remote intent -> blocked, never replay!
    unknown_remote = restart.classify_publication_restart(
        _pub_facts(remote_intent_state=restart.PublicationRemoteIntentState.UNKNOWN)
    )
    assert unknown_remote.action is restart.PublicationRestartAction.BLOCKED
    assert unknown_remote.replay_allowed is False


def test_slice7_publication_restart_facts_from_job_and_projection():
    # Interrupted local producer before any remote intent.
    job_local = {
        "job_id": "pub-local",
        "status": "running",
        "checkpoints": [{"checkpoint_id": "publication_supervisor_admission"}],
        "effects": [
            {
                "effect_id": "pub-local:local_producer",
                "effect_type": "repo_publication_local_producer",
                "status": "intent",
                "receipt_kind": "effect",
                "details": {"verified": False},
            }
        ],
    }
    proj_local = recovery.publication_restart_projection(job_local, local_producer="gone")
    assert proj_local["action"] == "fail_nothing_sent"
    assert proj_local["nothing_sent_to_github"] is True
    assert proj_local["replay_allowed"] is False
    assert "nothing was sent to GitHub" in proj_local["message"]

    # Remote PR intent recorded without verified readback.
    job_remote = {
        "job_id": "pub-remote",
        "status": "unknown_external_effect",
        "checkpoints": [{"checkpoint_id": "local_commit"}],
        "effects": [
            {
                "effect_id": "pub-remote:pr",
                "effect_type": "repo_publication_pr",
                "status": "intent",
                "receipt_kind": "effect",
                "details": {"verified": False},
            }
        ],
    }
    proj_remote = recovery.publication_restart_projection(job_remote)
    assert proj_remote["action"] == "readback_only"
    assert proj_remote["readback_only"] is True
    assert proj_remote["replay_allowed"] is False
    assert proj_remote["unresolved_remote_effects"] == ["pub-remote:pr"]

    # Remote PR intent WITH matching verified readback.
    job_verified = {
        "job_id": "pub-verified",
        "status": "unknown_external_effect",
        "checkpoints": [{"checkpoint_id": "local_commit"}],
        "effects": [
            {
                "effect_id": "pub-verified:pr",
                "effect_type": "repo_publication_pr",
                "status": "intent",
                "receipt_kind": "effect",
                "details": {"verified": False},
            },
            {
                "effect_id": "pub-verified:pr",
                "effect_type": "repo_publication_pr",
                "status": "succeeded",
                "receipt_kind": "readback",
                "details": {"verified": True},
            },
        ],
    }
    proj_verified = recovery.publication_restart_projection(job_verified)
    assert proj_verified["action"] == "finalize_readback"
    assert proj_verified["remote_readback_verified"] is True
    assert proj_verified["replay_allowed"] is False

    # High #1: in-place replaced readback-only (no prior intent row) for intermediate blob -> PRESENT + READBACK_ONLY!
    job_inplace_blob = {
        "job_id": "pub-inplace-blob",
        "status": "unknown_external_effect",
        "checkpoints": [{"checkpoint_id": "local_commit"}],
        "effects": [
            {
                "effect_id": "pub-inplace-blob:blob_1",
                "effect_type": "repo_publication_blob_1",
                "status": "succeeded",
                "receipt_kind": "readback",
                "details": {"verified": True},
            }
        ],
    }
    proj_inplace_blob = recovery.publication_restart_projection(job_inplace_blob)
    assert proj_inplace_blob["remote_intent_state"] == "present"
    assert proj_inplace_blob["action"] == "readback_only"
    assert proj_inplace_blob["nothing_sent_to_github"] is False
    assert proj_inplace_blob["replay_allowed"] is False

    # High #1: "dispatched" remote effect -> unresolved PRESENT + READBACK_ONLY!
    job_dispatched = {
        "job_id": "pub-dispatched",
        "status": "unknown_external_effect",
        "checkpoints": [{"checkpoint_id": "local_commit"}],
        "effects": [
            {
                "effect_id": "pub-dispatched:branch",
                "effect_type": "repo_publication_branch",
                "status": "dispatched",
                "receipt_kind": "effect",
                "details": {"verified": False},
            }
        ],
    }
    proj_dispatched = recovery.publication_restart_projection(job_dispatched)
    assert proj_dispatched["remote_intent_state"] == "present"
    assert proj_dispatched["action"] == "readback_only"
    assert proj_dispatched["unresolved_remote_effects"] == ["pub-dispatched:branch"]

    # High #1: unrecognized remote status & non-str checkpoint_id fail closed to UNKNOWN/BLOCKED!
    for bad_job in (
        {
            "job_id": "pub-bad-status",
            "status": "running",
            "checkpoints": [],
            "effects": [
                {
                    "effect_id": "pub-bad-status:pr",
                    "effect_type": "repo_publication_pr",
                    "status": "mystery_state",
                    "receipt_kind": "effect",
                    "details": {},
                }
            ],
        },
        {
            "job_id": "pub-unverified-ok",
            "status": "running",
            "checkpoints": [],
            "effects": [
                {
                    "effect_id": "pub-unverified-ok:pr",
                    "effect_type": "repo_publication_pr",
                    "status": "succeeded",
                    "receipt_kind": "effect",
                    "details": {"verified": False},
                }
            ],
        },
        {
            "job_id": "pub-bad-cp",
            "status": "running",
            "checkpoints": [{"checkpoint_id": 123}],
            "effects": [],
        },
    ):
        proj_bad = recovery.publication_restart_projection(bad_job)
        assert proj_bad["remote_intent_state"] == "unknown"
        assert proj_bad["action"] == "blocked"
        assert proj_bad["replay_allowed"] is False

    # Malformed effects list -> fail closed blocked (never assume absent).
    job_corrupt = {"job_id": "pub-bad", "status": "running", "checkpoints": [], "effects": "corrupt"}
    proj_corrupt = recovery.publication_restart_projection(job_corrupt)
    assert proj_corrupt["action"] == "blocked"
    assert proj_corrupt["replay_allowed"] is False
    assert proj_corrupt["readback_only"] is True

    # Type check + zero clock fields on PublicationRestartFacts.
    with pytest.raises(TypeError, match="publication_restart_facts_required"):
        restart.classify_publication_restart({"job_id": "x"})
    fields = set(restart.PublicationRestartFacts.__dataclass_fields__)
    forbidden = ("time", "clock", "now", "deadline", "timeout", "elapsed", "expir", "lease", "ttl", "age")
    assert not [
        name for name in fields
        if any(part.startswith(word) for part in name.split("_") for word in forbidden)
    ]
