"""Read-only restart classifier for original repository work (#1063, ADR-043).

After a backend restart nothing in memory says what the original producer
of a repository Root was doing. This module answers that from durable facts
and kernel proofs only, and changes nothing:

* ``gather_facts(service, run)`` reads the Root's journal, the producer
  directory and the process proofs. It writes nothing: no journal record, no
  file, and the lane is at most probed (taken and dropped) or not touched.
* ``classify(facts)`` is a pure function implementing the decision table of
  the design (section 3.4). It returns what a later reconciler would do and a
  plain ``restart_*`` reason; it never does it.
* ``record_boot_orphans(service)`` computes, once and before this process
  launches anything, which Roots were left with open work by the previous
  process. The set is held on the service instance, never as module state.
  Same-boot behaviour is unchanged: a Root that is not in that set is
  projected exactly as before.

No clock is evidence here (``CLOCK_SEAM_MODULES``): elapsed time, deadlines
and lease expiry never decide what happened.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Literal

from src.execution import process_gone

Action = Literal["no_action", "resume", "await_exit", "blocked", "adopt", "close_no_result"]
Marker = Literal["absent", "present", "unknown"]
Completion = Literal["valid", "invalid", "absent"]
Presence = Literal["present", "absent", "unknown"]
Producer = Literal["gone", "alive", "unproven", "not_observed"]
Classification = Literal["model_call_interrupted", "not_dispatched", "interrupted_confined",
    "lost_after_reboot", "evidence_invalid"]
Effects = Literal["none", "confined_to_stage", "unknown_outside_sandbox"]

SETTLED_STATUSES = frozenset({"succeeded", "degraded", "cancelled", "failed"})
ROOT_KIND = "engineering.repo-repair.v1"
ROOT_SCOPE = "original-repository-child"
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,95}$")


@dataclass(frozen=True, slots=True)
class RestartFacts:
    """What the journal, the producer directory and the kernel say. No clock.

    ``marker``, ``completion``, ``isolated`` and ``stage`` come from the
    latest iteration's producer directory; ``producer``/``producer_proof``
    from ``process_gone.observe`` (``not_observed`` when no execution intent
    is open, so no proof is needed).
    """

    job_id: str
    iteration_id: str | None
    settled: bool
    model_call_open: bool
    intent: bool
    registered: bool
    result_recorded: bool
    stop_requested: bool
    producer_directory: Presence
    marker: Marker
    completion: Completion
    completion_error: str | None
    completion_outcome: str | None
    isolated: bool
    stage: Presence
    producer: Producer
    producer_proof: str | None


@dataclass(frozen=True, slots=True)
class Decision:
    """What a reconciler would do; ``classification``/``effects`` only for closes."""

    action: Action
    reason: str
    classification: Classification | None = None
    effects: Effects | None = None
    descendants_gone: str | None = None


def descendants_gone(facts: RestartFacts) -> str | None:
    """DescendantsGone (design 3.2), from facts alone.

    * ``boot_changed``: a new boot session ended every process.
    * ``isolated_producer_gone``: commands ran inside bwrap, which runs with
      ``--die-with-parent`` as its pid namespace's init, and the producer
      (its parent) is gone, so the namespace and every command in it ended.

    A verified completion's own cleanup proof is used by adoption, not here.
    """
    if facts.producer != "gone":
        return None
    if facts.producer_proof == "boot_changed":
        return "boot_changed"
    if facts.isolated:
        return "isolated_producer_gone"
    return None


def classify(facts: RestartFacts) -> Decision:
    """The decision table (design 3.4). Pure: same facts, same decision."""
    if type(facts) is not RestartFacts:
        raise TypeError("restart_facts_required")
    if facts.settled:
        return Decision("no_action", "restart_settled")
    if facts.model_call_open and not facts.intent:
        # 2 #1: the model request is never repeated; nothing else ran.
        return Decision("close_no_result", "restart_model_call_interrupted",
            "model_call_interrupted", "none")
    if not facts.intent or facts.result_recorded:
        if facts.stop_requested:
            # 2 #10: the operator already asked for Stop; drive it to terminal.
            return Decision("resume", "restart_stop_resumes")
        if not facts.intent:
            # 2 #2, #3: awaiting approval resumes unchanged.
            return Decision("no_action", "restart_no_open_execution")
        # 2 #9: the result is recorded; the decision-table step is idempotent.
        return Decision("resume", "restart_result_recorded")
    if facts.producer == "alive":
        # 2 #6: the producer survived and finishes on its own; wait for its exit event.
        return Decision("await_exit", "restart_producer_finishing")
    if facts.producer != "gone":
        # 2 #16: nothing proves the producer gone, so nothing may be touched.
        return Decision("blocked", "restart_" + (facts.producer_proof or "producer_unproven"))
    if facts.completion == "valid":
        # 2 #8, #15: a recorded completion is adopted through the existing writer.
        return Decision("adopt", "restart_result_recoverable")
    gone = descendants_gone(facts)
    if facts.completion == "invalid":
        if gone is not None:
            return Decision("close_no_result", "restart_evidence_invalid", "evidence_invalid",
                _effects(facts), gone)
        return Decision("blocked", "restart_evidence_invalid_unproven")
    if _not_dispatched(facts):
        # 2 #4, #5 (#11 reclassifies the same way): provably no command ran.
        return Decision("close_no_result", "restart_not_dispatched", "not_dispatched", "none")
    if gone is not None:
        if facts.isolated:
            # 2 #7a: sandboxed commands were stopped with their namespace.
            return Decision("close_no_result", "restart_interrupted_confined", "interrupted_confined",
                "confined_to_stage", gone)
        # 2 #7c: a new boot ended everything; outside effects are unknown.
        return Decision("close_no_result", "restart_lost_after_reboot", "lost_after_reboot",
            "unknown_outside_sandbox", gone)
    # 2 #7b: commands ran outside the sandbox and cannot be proven stopped.
    return Decision("blocked", "restart_commands_unproven_outside_sandbox")


def _not_dispatched(facts: RestartFacts) -> bool:
    """Zero commands, proven (ADR-043, the dispatch marker rule).

    * No registration is committed: the producer waits for the ACK, which
      follows the registration commit, before it reads the token, so no
      command could start. A marker that is present anyway (a database
      restored from an older backup) wins and means possibly dispatched; a
      marker that could not be read leaves this unproven unless the producer
      directory itself never existed.
    * A registration exists: only an isolated admission's absent marker
      counts. Isolated commands cannot see the producer directory; a command
      without isolation runs as the backend user and could delete the file.
    """
    if facts.marker == "present":
        return False
    if not facts.registered:
        return facts.marker == "absent" or facts.producer_directory == "absent"
    return facts.isolated and facts.marker == "absent"


def _effects(facts: RestartFacts) -> Effects:
    if facts.marker == "absent" and (facts.isolated or not facts.registered):
        return "none"
    return "confined_to_stage" if facts.isolated else "unknown_outside_sandbox"


# ── facts ───────────────────────────────────────────────────────────────


def _source():
    from src.workflows import repo_repair_source
    return repo_repair_source


def _latest_iteration(run) -> tuple[int, str] | None:
    """The highest prepared iteration of this Root, from the journal."""
    source = _source()
    original, work, *_ = source.read_repository_original(run)
    latest = None
    for index in range(1, work.limits.max_iterations + 1):
        identity = source.iteration_identity(run.run_identity, original["repository_attempt_id"],
            source._source_digest(original["original_input"]), index)
        if source._repository_record(run, "repository:prepared:" + identity) is not None:
            latest = (index, identity)
    return latest


def _journal_facts(run) -> dict[str, Any]:
    source = _source()
    record = source._repository_record
    latest = _latest_iteration(run)
    stop = record(run, "repository:stop-intent:v1") is not None
    terminal = record(run, "repository:terminal:v1") is not None
    facts: dict[str, Any] = {"settled": run.status in SETTLED_STATUSES,
        "stop_requested": stop and not terminal, "iteration_id": None, "iteration_index": None,
        "model_call_open": False, "intent": False, "registered": False, "result_recorded": False}
    if latest is None:
        return facts
    index, identity = latest

    def present(role):
        return record(run, "repository:" + role + ":" + identity) is not None

    facts.update(iteration_id=identity, iteration_index=index,
        model_call_open=present("callback-start") and not present("response"),
        intent=present("execution"), registered=present("producer"),
        result_recorded=present("cleanup") and present("readback"))
    return facts


def is_restart_orphan(run) -> bool:
    """Open work the previous process left: an execution intent without a
    recorded result, a model call without a response, or a Stop without a
    terminal. A Root whose journal cannot be read is not counted (its
    projection already fails closed)."""
    from src.workflows.job_runtime import DurableJobLeaseError
    try:
        facts = _journal_facts(run)
    except (DurableJobLeaseError, ValueError, KeyError, TypeError):
        return False
    if facts["settled"]:
        return False
    return bool((facts["intent"] and not facts["result_recorded"])
        or facts["model_call_open"] or facts["stop_requested"])


def _error_code(exc: BaseException, fallback: str) -> str:
    value = exc.args[0] if exc.args else None
    return value if type(value) is str and _CODE.fullmatch(value) else fallback


def _read_admission(directory_path: Path, registration: dict | None) -> dict | None:
    """The producer's ``admission.json``; bound to the registration when one exists."""
    from src.execution import repo_original_producer as producer
    from src.execution.repo_sandbox import _open_trusted_directory
    try:
        directory = _open_trusted_directory(directory_path)
    except (OSError, ValueError):
        return None
    try:
        raw = producer.read_file(directory, "admission.json", producer.MAX_ENVELOPE)
    except (OSError, ValueError):
        return None
    finally:
        os.close(directory)
    if registration is not None and (producer.digest(raw) != registration.get("admission_digest")
            or producer.digest(raw) != (registration.get("ready") or {}).get("admission_digest")):
        return None
    try:
        admission = json.loads(raw)
    except ValueError:
        return None
    durable = admission.get("original_producer") if type(admission) is dict else None
    if type(durable) is not dict or durable.get("directory") != str(directory_path):
        return None
    return admission


def _directory_presence(directory_path: Path | None) -> Presence:
    if directory_path is None:
        return "unknown"
    try:
        metadata = os.lstat(directory_path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    return "present" if stat.S_ISDIR(metadata.st_mode) else "unknown"


def _stage_presence(admission: dict | None, registration: dict | None) -> Presence:
    if admission is None or type(admission.get("stage")) is not str:
        return "unknown"
    recorded = (registration or {}).get("stage_identity") or admission["original_producer"].get("stage_identity")
    try:
        metadata = os.lstat(admission["stage"])
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    if (not stat.S_ISDIR(metadata.st_mode) or not isinstance(recorded, (list, tuple))
            or list(recorded) != [metadata.st_dev, metadata.st_ino]):
        return "unknown"
    return "present"


def _completion_facts(directory_path: Path | None, registration: dict | None,
                      admission: dict | None) -> tuple[Completion, str | None, str | None]:
    """``valid`` only by the clock-free restart verifier on a registered producer."""
    from src.execution import repo_original_producer as producer
    if directory_path is None:
        return "invalid", "original_producer_directory_unknown", None
    try:
        os.lstat(directory_path / "completion.json")
    except FileNotFoundError:
        return "absent", None, None
    except OSError:
        return "invalid", "original_producer_completion_unreadable", None
    if registration is None:
        # A completion without a committed registration cannot be bound to anything.
        return "invalid", "original_producer_registration_missing", None
    maximum = ((admission or {}).get("original_producer") or {}).get("max_output_bytes")
    if type(maximum) is not int or not 0 < maximum <= 16 * 1024 * 1024:
        return "invalid", "original_producer_admission_changed", None
    try:
        body, _outputs = producer.verify_completion_for_restart(registration, maximum_output=maximum)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return "invalid", _error_code(exc, "original_producer_completion_unreadable"), None
    return "valid", None, body.get("outcome")


def _producer_directory(service, registration: dict | None, iteration_id: str) -> Path | None:
    if registration is not None:
        value = registration.get("directory_path")
        return Path(value) if type(value) is str and Path(value).is_absolute() else None
    workspace = getattr(getattr(service, "sandbox", None), "workspace_dir", None)
    if workspace is None:
        return None
    return (Path(workspace).expanduser() / "artifacts" / "repo-sandbox" / "staging"
        / "original-producers" / iteration_id)


def _observe_producer(service, registration: dict | None, *, lane: process_gone.LaneMode,
                      boot_reader: Callable[[], str | None]) -> tuple[Producer, str | None]:
    try:
        facts = (process_gone.ProducerFacts.from_registration(registration) if registration is not None
            else process_gone.ProducerFacts.lane_only(service._workspace()))
    except (ValueError, OSError):
        return "unproven", "no_process_facts"
    observed = process_gone.observe(facts, boot_reader=boot_reader, lane=lane)
    if isinstance(observed, process_gone.Gone):
        if observed.lane is not None:  # only in "retain" mode, never used here
            observed.lane.release()
        return "gone", observed.kind
    if isinstance(observed, process_gone.Alive):
        observed.close()
        return "alive", "alive"
    return "unproven", observed.reason


def gather_facts(service, run, *, lane: Literal["probe", "skip"] = "probe",
                 boot_reader: Callable[[], str | None] = process_gone.current_boot_id) -> RestartFacts:
    """Read the journal, the producer directory and the proofs. Writes nothing.

    ``lane="probe"`` takes and drops the recorded lane's flock (read-only
    open); ``lane="skip"`` never touches it, for read-only displays.
    """
    if lane not in ("probe", "skip"):
        raise ValueError("restart_facts_lane_mode")
    from src.workflows.repo_repair_source_recovery import read_registered_repository_producer
    journal = _journal_facts(run)
    registration = None
    if journal["registered"]:
        registration = read_registered_repository_producer(run, iteration_index=journal["iteration_index"])
    return _facts_from(service, run.run_identity, journal, registration, lane=lane, boot_reader=boot_reader)


def _facts_from(service, job_id: str, journal: dict[str, Any], registration: dict | None, *,
                lane: Literal["probe", "skip"], boot_reader: Callable[[], str | None]) -> RestartFacts:
    """The file and proof half of ``gather_facts``, given the journal facts."""
    iteration_id = journal["iteration_id"]
    directory_path = None if iteration_id is None else _producer_directory(service, registration, iteration_id)
    admission = None if directory_path is None else _read_admission(directory_path, registration)
    marker: Marker = "unknown"
    if directory_path is not None and admission is not None:
        from src.execution.repo_original_producer import dispatch_marker_state
        identity = None if registration is None else registration["ready"].get("directory_identity")
        marker = dispatch_marker_state(directory_path, admission, directory_identity=identity)
    isolated = admission is not None and type(admission.get("isolation")) is dict
    completion: Completion = "absent"
    completion_error: str | None = None
    outcome: str | None = None
    if iteration_id is not None:
        completion, completion_error, outcome = _completion_facts(directory_path, registration, admission)
    producer: Producer = "not_observed"
    proof = None
    if journal["intent"] and not journal["result_recorded"] and not journal["settled"]:
        producer, proof = _observe_producer(service, registration, lane=lane, boot_reader=boot_reader)
    return RestartFacts(job_id=job_id, iteration_id=iteration_id, settled=journal["settled"],
        model_call_open=journal["model_call_open"], intent=journal["intent"],
        registered=journal["registered"], result_recorded=journal["result_recorded"],
        stop_requested=journal["stop_requested"], producer_directory=_directory_presence(directory_path),
        marker=marker, completion=completion, completion_error=completion_error,
        completion_outcome=outcome, isolated=isolated, stage=_stage_presence(admission, registration),
        producer=producer, producer_proof=proof)


# ── boot orphan set and projection ─────────────────────────────────────


async def record_boot_orphans(service) -> frozenset[str]:
    """Compute, once, the Roots the previous process left with open work.

    Must run before this process launches anything for repository work, so
    nothing it launches is counted. The set is held on the service instance
    (``service._restart_orphans``); ``None`` there means not computed, and
    every projection then behaves exactly as before.
    """
    from sqlalchemy import select
    from sqlmodel import col
    from src.db.models import WorkflowRunState
    if getattr(service, "_restart_orphans", None) is not None:
        raise RuntimeError("repository_restart_orphans_already_recorded")
    if service._iterative_process_callbacks or service._iterative_lanes or service._iterative_model_callbacks:
        raise RuntimeError("repository_restart_orphans_after_launch")
    orphans = set()
    # ``id`` is a TEXT column of uuid hex; "" is below every id, so the first
    # page starts above all rows exactly as the old integer sentinel did.
    after: str = ""
    async with service.session_factory() as db:
        while True:
            roots = list((await db.execute(select(WorkflowRunState).where(
                col(WorkflowRunState.job_kind) == ROOT_KIND,
                col(WorkflowRunState.idempotency_scope) == ROOT_SCOPE,
                col(WorkflowRunState.id) > after).order_by(WorkflowRunState.id).limit(64))).scalars())
            if not roots:
                break
            for root in roots:
                after = root.id
                if root.run_identity == root.root_run_identity and is_restart_orphan(root):
                    orphans.add(root.run_identity)
    recorded = frozenset(orphans)
    service._restart_orphans = recorded
    return recorded


def restart_projection(service, run) -> tuple[str, str] | None:
    """Projection ``(state, reason)`` for a boot orphan, or None for any other Root.

    Uses only existing projection states: a provably running producer is
    ``pending_original_producer`` (proven by pidfd, not by an in-memory
    callback); everything else stays ``held_unknown`` with a plain
    ``restart_*`` reason. Never touches the lane.
    """
    orphans = getattr(service, "_restart_orphans", None)
    if not orphans or run.run_identity not in orphans:
        return None
    decision = classify(gather_facts(service, run, lane="skip"))
    if decision.action == "await_exit":
        return "pending_original_producer", decision.reason
    return "held_unknown", decision.reason


__all__ = [
    "Decision",
    "RestartFacts",
    "classify",
    "descendants_gone",
    "gather_facts",
    "is_restart_orphan",
    "record_boot_orphans",
    "restart_projection",
]
