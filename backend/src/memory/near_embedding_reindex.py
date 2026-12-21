"""Operator-started, item-bounded re-index of canonical memory into the NEAR TEE
embedding namespace (ADR-035, PR3d).

Never automatic. An authenticated settings action starts one finite run with
an explicit memory-egress consent and an item bound (no spend cap, #1284). The run is one durable job
in the existing workflow job ledger (admit -> queue -> claim -> per-batch
checkpoint/heartbeat -> succeeded / blocked / unknown_external_effect / cancelled);
every batch is an ordinary ``memory_embedding`` request through the shared
broker at that route's background priority (below chat), with its own
request record and best-effort NEAR billing readback inside the lease. There
is no new scheduler lane, queue or ledger.

Resumable and idempotent: the target namespace table itself is the
checkpoint. A later run skips canonical memories already present with the
same text and embeds only the rest; a stopped, blocked or interrupted run is
resumed by starting another run. Cancellation stops before the next batch (a
batch already admitted completes or settles through the broker). Until a run
covers every canonical memory, recall stays clearly labelled lexical: the
namespace is marked complete only then.

Source text is the canonical local memory (``Memory`` rows that are active,
not tombstoned and ordinary model memory). NEAR receives it in plaintext;
the vectors are derived workspace state.

ADR-040 (PR 4): the job follows the embedding slot's provider. With the slot
on the operator's own server it indexes into that server's namespace
(provider + endpoint revision, model, the dimension the slot's Test
measured, schema version) over the pinned own-server client, at zero cost.
Its memory-egress consent names the destination (the server's host and
endpoint revision); a start whose named destination is not the current one
is refused. The NEAR path is unchanged.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import settings

logger = logging.getLogger(__name__)

JOB_KIND = "memory.near-embedding-reindex.v1"
CAPABILITY_ID = JOB_KIND
MAX_REINDEX_ITEMS = 10_000
LEASE_SECONDS = 300
STATE_SCHEMA = "seraph.near.tee.embedding.index.v1"
STATE_FILE = "near-tee-embedding-index.json"
LEXICAL_NOTICE = ("Semantic recall is unavailable: memory recall uses lexical search until the NEAR "
    "embedding re-index completes.")
OWN_SERVER_LEXICAL_NOTICE = ("Semantic recall is unavailable: memory recall uses lexical search until the "
    "re-index of your memories on your own server completes.")
# Reasons that mean contact happened without an authoritative cost.
UNKNOWN_REASONS = frozenset({"remote_inference_uncertain"})
_TERMINAL = {"succeeded", "blocked", "cancelled", "failed", "cost_liability", "degraded", "unknown_external_effect"}


class ReindexStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_policy_revision: int = Field(ge=1)
    # Accepted from an older client and ignored (ADR-037, #1284).
    budget_microusd: int | None = Field(default=None, ge=0, le=1_000_000_000)
    max_items: int = Field(ge=1, le=MAX_REINDEX_ITEMS)
    memory_egress_acknowledged: bool = False
    request_uuid: str = Field(min_length=36, max_length=36)
    # ADR-040: the destination the operator's memory-egress consent names
    # (``destination.id`` of the status). Required for the own server.
    memory_egress_destination: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("request_uuid")
    @classmethod
    def canonical_uuid(cls, value):
        if str(UUID(value)) != value:
            raise ValueError("request_uuid must be canonical")
        return value


class ReindexCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    job_id: str = Field(min_length=1, max_length=128)


class ReindexRefused(RuntimeError):
    def __init__(self, status_code: int, code: str):
        self.status_code = status_code
        self.code = code
        super().__init__(code)


@dataclass
class _Runner:
    task: asyncio.Task | None = None
    cancel: asyncio.Event = field(default_factory=asyncio.Event)


_runners: dict[str, _Runner] = {}


# ── Derived index state (atomic workspace file) ─────────────────────────


def _state_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / STATE_FILE


def read_index_state() -> dict[str, Any]:
    try:
        payload = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": STATE_SCHEMA, "namespaces": {}, "last_job_id": None}
    if not isinstance(payload, dict) or payload.get("schema_version") != STATE_SCHEMA:
        return {"schema_version": STATE_SCHEMA, "namespaces": {}, "last_job_id": None}
    if not isinstance(payload.get("namespaces"), dict):
        payload["namespaces"] = {}
    return payload


# Every read-modify-write of the state file runs under this process lock and
# an exclusive advisory file lock (other worker processes), so concurrent
# writers (re-index runs, add_memory, canonical memory hooks) never lose an
# update.
_STATE_LOCK = threading.Lock()
_STATE_LOCAL = threading.local()
_NO_WRITE = "_no_write"
_LIVE_STATUSES = frozenset({"complete", "indexing"})


def _active_marker_path() -> Path:
    path = _state_path()
    return path.with_name(f".{path.name}.active")


@contextmanager
def _state_transaction():
    """Yield the current state; it is written back only if the body succeeds.

    Not reentrant: a nested transaction in the same thread would let the
    inner write be overwritten by the outer one, so it is refused. The body
    may set ``state["_no_write"]`` to skip the write. The ``.active`` marker
    exists exactly while some namespace is complete or indexing, so the
    memory-write hook's hot path is a single stat otherwise.
    """
    if getattr(_STATE_LOCAL, "depth", 0):
        raise RuntimeError("nested NEAR index state transaction")
    _STATE_LOCAL.depth = 1
    try:
        with _STATE_LOCK:
            yield from _locked_transaction()
    finally:
        _STATE_LOCAL.depth = 0


def _locked_transaction():
    """Hold the exclusive file lock across read, body and write."""
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path.with_name(f".{path.name}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except ImportError:  # pragma: no cover - non-POSIX hosts keep the process lock
            pass
        state = read_index_state()
        yield state
        if state.pop(_NO_WRITE, False):
            return
        _write_index_state(state)
        marker = _active_marker_path()
        if any(isinstance(entry, dict) and entry.get("status") in _LIVE_STATUSES
                for entry in state["namespaces"].values()):
            marker.touch(mode=0o600, exist_ok=True)
        else:
            marker.unlink(missing_ok=True)
    finally:
        os.close(descriptor)  # closing releases the advisory lock


def _write_index_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The caller holds the process and file locks, so one name per process is
    # enough; the workspace registry knows this form if a crash leaves it behind.
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(state, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _decay(entry: dict, reason_code: str) -> None:
    entry["decay_generation"] = int(entry.get("decay_generation") or 0) + 1
    if entry.get("status") == "complete":
        entry.update(status="incomplete", reason_code=reason_code,
            updated_at=datetime.now(timezone.utc).isoformat())


def mark_namespace_incomplete(metadata, reason_code: str) -> None:
    """Completeness decays: recall degrades to lexical until another run.

    Bumps the namespace's decay generation even while a run is indexing, so
    that run cannot mark the namespace complete over a change it never saw.
    """
    with _state_transaction() as state:
        entry = state["namespaces"].get(metadata.namespace)
        if isinstance(entry, dict):
            _decay(entry, reason_code)


def note_canonical_memory_change(reason_code: str = "near_tee_index_stale") -> None:
    """A canonical memory was created without a vector or its text changed.

    Called from the ``Memory`` ORM hook on every write path; decays every
    known namespace. Cheap when no index state exists; never raises.
    """
    try:
        if not _active_marker_path().exists():
            return  # hot path: one stat when no namespace is complete or indexing
        with _state_transaction() as state:
            live = [entry for entry in state["namespaces"].values()
                if isinstance(entry, dict) and entry.get("status") in _LIVE_STATUSES]
            if not live:
                state[_NO_WRITE] = True
            for entry in live:
                _decay(entry, reason_code)
    except Exception:
        logger.warning("could not record a canonical memory change for the NEAR index", exc_info=True)


_PENDING_KEY = "near_tee_index_decay_after_commit"


def _defer_decay(session) -> None:
    """Decay after the write commits (never for a rolled-back write)."""
    if session is None:
        note_canonical_memory_change()
    else:
        session.info[_PENDING_KEY] = True


def canonical_memory_written(kind: str, memory) -> None:
    """``Memory`` ORM unit-of-work hook: an active memory inserted without a
    vector, or an active memory whose summary/content changed or that became
    active again, decays every complete or indexing namespace after commit.
    Attaching a vector (``embedding_id``) or archiving does not (archived rows
    are filtered by recall and pruned by the next run)."""
    try:
        status = getattr(getattr(memory, "status", None), "value", getattr(memory, "status", None))
        if status != "active":
            return
        from sqlalchemy import inspect
        from sqlalchemy.orm import object_session
        if kind == "insert":
            if not getattr(memory, "embedding_id", None):
                _defer_decay(object_session(memory))
            return
        attrs = inspect(memory).attrs
        if any(attrs[name].history.has_changes() for name in ("content", "summary", "status")):
            _defer_decay(object_session(memory))
    except Exception:
        logger.warning("NEAR index memory hook failed", exc_info=True)


def _bind_value(value):
    return getattr(value, "value", value)


def canonical_memory_statement(orm_execute_state) -> None:
    """Session ``do_orm_execute`` hook for Core ``update(Memory)`` /
    ``insert(Memory)`` statements, which bypass the unit-of-work hook.

    It inspects the SET columns: ``summary``/``content``, or ``status`` set
    to active, decays (conservatively: the prior value is not visible); an
    insert without an ``embedding_id`` decays.
    """
    try:
        if not (orm_execute_state.is_update or orm_execute_state.is_insert):
            return
        statement = orm_execute_state.statement
        table = getattr(statement, "table", None)
        if getattr(table, "name", None) != "memories":
            return
        rows: list[dict[str, Any]] = []
        values = getattr(statement, "_values", None) or {}
        if values:
            rows.append({getattr(key, "key", key): _bind_value(value) for key, value in values.items()})
        for multi in getattr(statement, "_multi_values", ()) or ():
            for row in multi:
                if isinstance(row, dict):
                    rows.append({getattr(key, "key", key): _bind_value(value) for key, value in row.items()})
        parameters = orm_execute_state.parameters
        if isinstance(parameters, dict):
            parameters = [parameters]
        rows.extend(dict(row) for row in (parameters or []) if isinstance(row, dict))
        if not rows:
            return
        for row in rows:
            status = _bind_value(getattr(row.get("status"), "value", row.get("status")))
            if orm_execute_state.is_insert:
                if status in (None, "active") and not row.get("embedding_id"):
                    return _defer_decay(orm_execute_state.session)
            elif {"summary", "content"} & set(row) or ("status" in row and status == "active"):
                return _defer_decay(orm_execute_state.session)
    except Exception:
        logger.warning("NEAR index statement hook failed", exc_info=True)


def canonical_memory_commit(session) -> None:
    if session.info.pop(_PENDING_KEY, False):
        note_canonical_memory_change()


def canonical_memory_rollback(session) -> None:
    session.info.pop(_PENDING_KEY, None)


def _decay_generation(namespace: str) -> int:
    entry = read_index_state()["namespaces"].get(namespace)
    return int(entry.get("decay_generation") or 0) if isinstance(entry, dict) else 0


def _complete_if_unchanged(metadata, generation: int, **values) -> bool:
    """Mark complete only if no decay happened since the run read its source."""
    with _state_transaction() as state:
        entry = dict(state["namespaces"].get(metadata.namespace) or {})
        current = int(entry.get("decay_generation") or 0)
        entry.update({"provider": metadata.provider, "model": metadata.model, "dimension": metadata.dimension,
            "schema_version": metadata.schema_version, "updated_at": datetime.now(timezone.utc).isoformat()})
        if current != generation:
            entry.update(status="incomplete", reason_code="near_tee_index_changed_during_run",
                job_id=values.get("job_id"))
            state["namespaces"][metadata.namespace] = entry
            return False
        entry.update(status="complete", **values)
        state["namespaces"][metadata.namespace] = entry
        return True


def namespace_complete(namespace: str) -> bool:
    entry = read_index_state()["namespaces"].get(namespace)
    return isinstance(entry, dict) and entry.get("status") == "complete"


def _update_namespace(metadata, **values) -> None:
    with _state_transaction() as state:
        entry = dict(state["namespaces"].get(metadata.namespace) or {})
        entry.update({"provider": metadata.provider, "model": metadata.model, "dimension": metadata.dimension,
            "schema_version": metadata.schema_version, "updated_at": datetime.now(timezone.utc).isoformat()}, **values)
        state["namespaces"][metadata.namespace] = entry


def _remember_job(job_id: str) -> None:
    with _state_transaction() as state:
        state["last_job_id"] = job_id


# ── Canonical source ────────────────────────────────────────────────────


def _normalize(value) -> str:
    return " ".join(str(value or "").strip().split())


async def canonical_memory_items() -> list[tuple]:
    """(memory id, recall text, category, embedding id, allowed texts) for every
    active canonical memory, at most ``MAX_REINDEX_ITEMS + 1`` (over-cap probe).

    A vector written by ``add_memory`` is keyed by ``Memory.embedding_id``;
    hybrid recall accepts it when its text is the memory's summary or content.
    """
    from sqlmodel import col, select
    from src.db.engine import get_session
    from src.db.models import Memory, MemoryStatus
    from src.memory.hybrid_retrieval import _memory_hit_text
    from src.memory.repository import (
        _canonical_memory_deletion_marker, _canonical_memory_without_tombstone_clause,
        _ordinary_model_memory_clause,
    )
    async with get_session() as db:
        rows = (await db.execute(select(Memory).where(Memory.status == MemoryStatus.active)
            .where(_canonical_memory_without_tombstone_clause()).where(_ordinary_model_memory_clause())
            .order_by(col(Memory.id)).limit(MAX_REINDEX_ITEMS + 1))).scalars().all()
    items = []
    for memory in rows:
        if _canonical_memory_deletion_marker(memory) is not None:
            continue
        text = _memory_hit_text(memory)
        if text:
            allowed = frozenset(item for item in (_normalize(memory.summary), _normalize(memory.content)) if item)
            items.append((str(memory.id), text, str(getattr(memory.kind, "value", memory.kind) or "fact"),
                str(memory.embedding_id or "") or None, allowed))
    return items


def is_covered(item, stored: dict[str, str]) -> bool:
    """A canonical memory has a current vector under its id or its embedding id."""
    if item[0] in stored and _normalize(stored[item[0]]) == item[1]:
        return True
    return bool(item[3]) and item[3] in stored and _normalize(stored[item[3]]) in item[4]


def _batches(items, *, max_batch: int, max_tokens: int):
    from src.model_fabric.near_tee_embeddings import estimate_input_tokens
    batch: list = []
    for item in items:
        if estimate_input_tokens([item[1]]) > max_tokens:
            continue  # counted as oversize by the caller; never truncated
        if batch and (len(batch) >= max_batch or estimate_input_tokens([b[1] for b in batch] + [item[1]]) > max_tokens):
            yield batch
            batch = []
        batch.append(item)
    if batch:
        yield batch


# ── Projection ──────────────────────────────────────────────────────────


LOCAL_ONNX_LEXICAL_NOTICE = (
    "Using lexical memory recall until the local CPU ONNX embedding bundle is installed and verified."
)


def _reason(provider: str | None, suffix: str) -> str:
    """The reason code of ``suffix`` for the run's provider: ``local_onnx_*``
    for local ONNX, ``own_server_*`` for the operator's own server, NEAR's
    ``near_tee_*`` codes unchanged."""
    if provider == "local_onnx":
        return "local_onnx_" + suffix
    return ("own_server_" if provider == "own_server" else "near_tee_") + suffix


def own_server_reason(code: str | None) -> str | None:
    """An index or job reason as an own-server run reports it: shared index
    bookkeeping codes (``near_tee_index_stale`` …) name the own server."""
    if isinstance(code, str) and code.startswith("near_tee_"):
        return "own_server_" + code.removeprefix("near_tee_")
    return code


def _embedding_provider(configured) -> str:
    from src.model_fabric.configuration import (
        LOCAL_ONNX_PROVIDER_KIND,
        OWN_SERVER_PROVIDER_KIND,
        slot_provider,
    )
    if configured.status == "ready":
        selected = slot_provider(configured, "embedding")
        if selected == LOCAL_ONNX_PROVIDER_KIND:
            return LOCAL_ONNX_PROVIDER_KIND
        if selected == OWN_SERVER_PROVIDER_KIND:
            return OWN_SERVER_PROVIDER_KIND
    return "near_tee"


def _slot_and_metadata():
    from src.memory.embedder import near_tee_embedding_metadata, own_server_embedding_metadata
    from src.memory.local_onnx_embedder import (
        LocalOnnxInstallState,
        LocalOnnxIntegrityError,
        install_status,
        local_onnx_embedding_metadata,
    )
    from src.model_fabric.configuration import (near_tee_slot, near_tee_slot_block_reason, own_server_route_block_reason,
        own_server_slot, read_model_fabric_configuration)
    configured = read_model_fabric_configuration()
    provider = _embedding_provider(configured)
    if provider == "local_onnx":
        slot = configured.local_onnx_embedding
        try:
            metadata = local_onnx_embedding_metadata(configured)
        except LocalOnnxIntegrityError as exc:
            return configured, slot, exc.reason_code, None
        state = install_status(slot)
        if state is LocalOnnxInstallState.READY and metadata is not None:
            return configured, slot, None, metadata
        reason = f"local_onnx_{state.value}"
        return configured, slot, reason, metadata
    if provider == "own_server":
        slot = own_server_slot(configured, "embedding")
        return configured, slot, own_server_route_block_reason(configured, "embedding"), own_server_embedding_metadata()
    slot = near_tee_slot(configured, "embedding")
    reason = near_tee_slot_block_reason(configured, "embedding") if slot is not None else "near_tee_slot_unconfigured"
    return configured, slot, reason, near_tee_embedding_metadata()


def own_server_destination(configured) -> dict[str, Any] | None:
    """Where an own-server re-index sends memory text: the checked server's
    host and endpoint revision, with the honest label (ADR-040)."""
    from src.model_fabric.configuration import own_server_endpoint_for, own_server_label
    record = own_server_endpoint_for(configured)
    setup = getattr(configured, "own_server", None)
    if record is None or setup is None or setup.base_url is None:
        return None
    return {"provider": "own_server", "host": record.host, "endpoint_revision": record.revision,
        "id": f"own_server:{record.host}:{record.port}:r{record.revision}",
        "label": own_server_label(setup.base_url, "embedding")}


def _job_projection(job: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(job, dict):
        return None
    checkpoints = job.get("checkpoints") or []
    progress = {}
    for item in reversed(checkpoints):
        if isinstance(item, dict) and isinstance(item.get("payload"), dict) and item["payload"].get("kind") == "near_reindex_progress":
            progress = item["payload"]
            break
    status = job.get("status")
    live = job.get("job_id") in _runners
    return {"job_id": job.get("job_id"), "status": "interrupted" if status == "running" and not live else status,
        "reason_code": job.get("failure_reason"), "live": live,
        "planned_items": progress.get("planned_items"), "indexed_items": progress.get("indexed_items", 0),
        "skipped_existing": progress.get("skipped_existing", 0), "oversize_items": progress.get("oversize_items", 0),
        "batches": progress.get("batches", 0), "spent_microusd": progress.get("spent_microusd", 0),
        "namespace": progress.get("namespace"), "updated_at": job.get("updated_at")}


async def reindex_status() -> dict[str, Any]:
    """Local-only projection: never contacts NEAR."""
    from src.workflows.job_runtime import durable_job_repository
    from src.model_fabric.configuration import read_model_fabric_configuration
    provider, destination = "near_tee", None
    try:
        # Decided first, so an own-server operator never reads NEAR's notice
        # or codes when the rest of the projection fails.
        provider = _embedding_provider(read_model_fabric_configuration())
    except Exception:
        pass
    try:
        configured, slot, reason, metadata = _slot_and_metadata()
        if provider == "own_server":
            destination = own_server_destination(configured)
    except Exception:
        slot, reason, metadata = None, _reason(provider, "embedding_metadata_unavailable"), None
    state = read_index_state()
    job = None
    if state.get("last_job_id"):
        try:
            job = _job_projection(await durable_job_repository.get_job(state["last_job_id"]))
        except Exception:
            job = None
    # Read-only projection: completeness decays at write time (the Memory ORM
    # hook and add_memory), never on a settings read; no canonical or index scan.
    entry = state["namespaces"].get(metadata.namespace) if metadata else None
    complete = isinstance(entry, dict) and entry.get("status") == "complete"
    semantic = (metadata is not None and reason is None) if provider == "local_onnx" else (complete and reason is None)
    index_reason = None if complete else (entry or {}).get("reason_code") if isinstance(entry, dict) else None
    if provider == "own_server":
        # ADR-040: nothing an own-server operator reads names NEAR.
        index_reason, reason = own_server_reason(index_reason), own_server_reason(reason)
        if job is not None:
            job = {**job, "reason_code": own_server_reason(job.get("reason_code"))}
    notice = (
        None
        if semantic
        else LOCAL_ONNX_LEXICAL_NOTICE
        if provider == "local_onnx"
        else OWN_SERVER_LEXICAL_NOTICE
        if provider == "own_server"
        else LEXICAL_NOTICE
    )
    return {"schema_version": "seraph.near.tee.embedding.reindex.status.v1",
        "slot_configured": slot is not None, "slot_reason_code": reason,
        "namespace": metadata.namespace if metadata else None,
        "provider": provider, "model": metadata.model if metadata else (slot.model_id if slot else None),
        "measured_dimension": metadata.dimension if metadata else None,
        "index_complete": complete, "recall_mode": "semantic" if semantic else "lexical",
        "index_reason_code": index_reason,
        "notice": notice,
        "job": job, "max_items": MAX_REINDEX_ITEMS, "automatic": False, "destination": destination}


# ── Actions ─────────────────────────────────────────────────────────────


async def _retire_interrupted(job_id: str | None) -> None:
    """A run left ``running`` with no live runner here is closed before a new run."""
    from src.workflows.job_runtime import durable_job_repository
    if not job_id or job_id in _runners:
        return
    job = await durable_job_repository.get_job(job_id)
    if not job or job.get("status") in _TERMINAL:
        return
    lease = job.get("lease") or {}
    provider = (job.get("inputs") or {}).get("provider") if isinstance(job.get("inputs"), dict) else None
    try:
        await durable_job_repository.cancel_job(job_id, owner=lease.get("owner"),
            fencing_token=lease.get("fencing_token"), expected_revision=job.get("revision"),
            reason=_reason(provider, "reindex_interrupted"), result={"memory_status": "derived_index_only"},
            result_summary="Interrupted run closed before a new run")
    except Exception:
        logger.warning("could not close an interrupted re-index job", exc_info=True)
        raise ReindexRefused(409, _reason(provider, "reindex_interrupted_job_unclosed")) from None


async def start_reindex(principal, request: ReindexStartRequest) -> dict[str, Any]:
    from src.model_fabric.configuration import read_model_fabric_configuration
    from src.model_fabric.near_tee_catalog import catalog_receipt_block_reason
    from src.model_fabric.configuration import near_tee_profile_for_slot
    from src.workflows.job_runtime import DurableJobIdentity, DurableJobSpec, durable_job_repository

    configured = read_model_fabric_configuration()
    if configured.status != "ready" or request.expected_policy_revision != configured.egress_revision:
        raise ReindexRefused(409, "provider_policy_revision_changed")
    provider = _embedding_provider(configured)
    if provider == "local_onnx":
        raise ReindexRefused(409, "local_onnx_remote_reindex_unsupported")
    if provider == "own_server":
        return await _start_own_server_reindex(principal, request, configured)
    if not request.memory_egress_acknowledged:
        raise ReindexRefused(403, "near_tee_memory_egress_acknowledgement_required")
    if request.memory_egress_destination not in (None, "near_tee"):
        raise ReindexRefused(409, "near_tee_memory_egress_destination_changed")
    _configured, slot, reason, metadata = _slot_and_metadata()
    if reason is not None:
        raise ReindexRefused(409, reason)
    profile = near_tee_profile_for_slot("embedding", slot)
    if block := catalog_receipt_block_reason("embedding", profile, revision=configured.egress_revision):
        raise ReindexRefused(409, block)
    if metadata is None:
        raise ReindexRefused(409, "near_tee_embedding_dimension_unmeasured")
    if any(runner.task is not None and not runner.task.done() for runner in _runners.values()):
        raise ReindexRefused(409, "near_tee_reindex_already_running")
    await _retire_interrupted(read_index_state().get("last_job_id"))

    owner = principal.principal_id
    job_id = "near-reindex:" + hashlib.sha256(f"{owner}:{request.request_uuid}".encode()).hexdigest()[:40]
    plan = {"namespace": metadata.namespace, "model": metadata.model, "dimension": metadata.dimension,
        "profile_hash": profile.contract_hash, "policy_revision": configured.egress_revision,
        "max_items": request.max_items,
        "max_batch_size": slot.max_batch_size, "max_input_tokens": slot.max_input_tokens}
    authority = {"principal": owner, "session_id": principal.session_id, "owner_kind": "user",
        "operator_session_id": principal.session_id, "capability_id": CAPABILITY_ID,
        "permissions": ["canonical_memory_read", "near_tee_embedding_egress", "derived_vector_write"],
        "memory_egress_acknowledged": True,
        "limits": {"max_items": request.max_items, "max_batch_size": slot.max_batch_size}}
    job = await durable_job_repository.admit_job(DurableJobSpec(
        identity=DurableJobIdentity(job_id, "user", owner, JOB_KIND, CAPABILITY_ID, "near-embedding-reindex",
            request.request_uuid),
        inputs=plan, session_id=principal.session_id, operator_session_id=principal.session_id,
        priority=20, declared_authority=authority, max_attempts=1, max_outstanding_jobs=1,
        budget_microusd=0,
        run_fingerprint=hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()))
    if (job.get("receipt") or {}).get("status") == "deduped":
        return await reindex_status()
    job = await durable_job_repository.queue_job(job_id, expected_revision=job["revision"])
    lease_owner = f"near-reindex:{job_id}"
    job = await durable_job_repository.claim_job(job_id, owner=lease_owner, lease_seconds=LEASE_SECONDS,
        expected_revision=job["revision"])
    _remember_job(job_id)
    runner = _Runner()
    _runners[job_id] = runner
    runner.task = asyncio.create_task(_run(job_id, lease_owner, job["lease"]["fencing_token"], principal,
        plan, metadata, runner))
    return await reindex_status()


async def _start_own_server_reindex(principal, request: ReindexStartRequest, configured) -> dict[str, Any]:
    """ADR-040: the same job into the own-server namespace.

    The memory-egress consent must name the current destination (the checked
    server's host, port and endpoint revision); the slot's Test must have
    measured the dimension that keys the namespace.
    """
    from src.model_fabric.configuration import own_server_batch_size, own_server_endpoint_for, own_server_profile_for_slot
    from src.workflows.job_runtime import DurableJobIdentity, DurableJobSpec, durable_job_repository

    if not request.memory_egress_acknowledged:
        raise ReindexRefused(403, "own_server_memory_egress_acknowledgement_required")
    destination = own_server_destination(configured)
    if request.memory_egress_destination is None:
        raise ReindexRefused(403, "own_server_memory_egress_destination_required")
    if destination is None or request.memory_egress_destination != destination["id"]:
        raise ReindexRefused(409, "own_server_memory_egress_destination_changed")
    _configured, slot, reason, metadata = _slot_and_metadata()
    if reason is not None:
        raise ReindexRefused(409, reason)
    if metadata is None:
        raise ReindexRefused(409, "own_server_embedding_test_required")
    if any(runner.task is not None and not runner.task.done() for runner in _runners.values()):
        raise ReindexRefused(409, "own_server_reindex_already_running")
    await _retire_interrupted(read_index_state().get("last_job_id"))
    profile = own_server_profile_for_slot("embedding", slot, configured.own_server, own_server_endpoint_for(configured))
    owner = principal.principal_id
    job_id = "near-reindex:" + hashlib.sha256(f"{owner}:{request.request_uuid}".encode()).hexdigest()[:40]
    batch = own_server_batch_size(slot)
    plan = {"provider": "own_server", "namespace": metadata.namespace, "model": metadata.model,
        "dimension": metadata.dimension, "profile_hash": profile.contract_hash,
        "policy_revision": configured.egress_revision, "endpoint_revision": destination["endpoint_revision"],
        "max_items": request.max_items, "max_batch_size": batch, "max_input_tokens": slot.max_input_tokens}
    authority = {"principal": owner, "session_id": principal.session_id, "owner_kind": "user",
        "operator_session_id": principal.session_id, "capability_id": CAPABILITY_ID,
        "permissions": ["canonical_memory_read", "own_server_embedding_egress", "derived_vector_write"],
        "memory_egress_acknowledged": True,
        "memory_egress_destination": {key: destination[key] for key in ("provider", "host", "endpoint_revision", "id")},
        "limits": {"max_items": request.max_items, "max_batch_size": batch}}
    job = await durable_job_repository.admit_job(DurableJobSpec(
        identity=DurableJobIdentity(job_id, "user", owner, JOB_KIND, CAPABILITY_ID, "near-embedding-reindex",
            request.request_uuid),
        inputs=plan, session_id=principal.session_id, operator_session_id=principal.session_id,
        priority=20, declared_authority=authority, max_attempts=1, max_outstanding_jobs=1,
        budget_microusd=0,
        run_fingerprint=hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()))
    if (job.get("receipt") or {}).get("status") == "deduped":
        return await reindex_status()
    job = await durable_job_repository.queue_job(job_id, expected_revision=job["revision"])
    lease_owner = f"near-reindex:{job_id}"
    job = await durable_job_repository.claim_job(job_id, owner=lease_owner, lease_seconds=LEASE_SECONDS,
        expected_revision=job["revision"])
    _remember_job(job_id)
    runner = _Runner()
    _runners[job_id] = runner
    runner.task = asyncio.create_task(_run(job_id, lease_owner, job["lease"]["fencing_token"], principal,
        plan, metadata, runner))
    return await reindex_status()


async def cancel_reindex(request: ReindexCancelRequest) -> dict[str, Any]:
    from src.workflows.job_runtime import durable_job_repository
    runner = _runners.get(request.job_id)
    if runner is not None:
        runner.cancel.set()
        if runner.task is not None:
            # A batch already admitted completes or settles through the broker.
            await asyncio.shield(runner.task)
        return await reindex_status()
    job = await durable_job_repository.get_job(request.job_id)
    if not job or job.get("job_kind") != JOB_KIND:
        from src.model_fabric.configuration import read_model_fabric_configuration
        try:
            provider = _embedding_provider(read_model_fabric_configuration())
        except Exception:
            provider = "near_tee"
        raise ReindexRefused(404, _reason(provider, "reindex_job_not_found"))
    await _retire_interrupted(request.job_id)
    return await reindex_status()


async def wait_for_reindex(job_id: str) -> None:
    runner = _runners.get(job_id)
    if runner is not None and runner.task is not None:
        await asyncio.shield(runner.task)


# ── Runner ──────────────────────────────────────────────────────────────


async def _finish(job_id, owner, fence, status, *, reason=None, summary, result):
    from src.workflows.job_runtime import durable_job_repository
    current = await durable_job_repository.get_job(job_id)
    if not current or current.get("status") != "running":
        return
    progress = {key: value for key, value in result.items() if key != "memory_status"}
    progress["kind"] = "near_reindex_progress"
    current = await durable_job_repository.record_checkpoint(job_id, checkpoint_id="near-reindex:final",
        state=progress, checkpoint_payload=progress, owner=owner, fencing_token=fence,
        expected_revision=current["revision"])
    await durable_job_repository.transition_job(job_id, status, owner=owner, fencing_token=fence,
        expected_revision=current["revision"], reason=reason, result=result, result_summary=summary)


async def _run(job_id, owner, fence, principal, plan, metadata, runner: _Runner) -> None:
    from src.memory import vector_store
    from src.memory.embedder import EmbeddingError, embed_batch_near_tee, embed_batch_own_server
    from src.model_fabric.gpu_admission import (
        GPU_PREEMPTED_BY_INTERACTIVE_REASON,
        GpuPreemptedError,
        current_preemptible_lease,
    )
    from src.workflows.job_runtime import durable_job_repository
    # The run's provider is fixed by its plan: a run never switches provider.
    embed_batch = embed_batch_own_server if plan.get("provider") == "own_server" else embed_batch_near_tee

    progress = {"kind": "near_reindex_progress", "namespace": plan["namespace"], "planned_items": 0,
        "indexed_items": 0, "skipped_existing": 0, "oversize_items": 0, "batches": 0, "spent_microusd": 0}
    result = {"memory_status": "derived_index_only", "namespace": plan["namespace"]}
    try:
        # Finish any forgotten memory's pending vector purge (#1119) before
        # this run reads or writes the store.
        from src.memory.repository import memory_repository
        await memory_repository.purge_pending_derived_vectors()
        # The namespace entry exists (indexing, or complete) before the
        # generation is captured, so no decay can fall in an unfenced window.
        # Captured before the canonical source is read: any decay after this
        # point prevents this run from marking the namespace complete.
        if not namespace_complete(metadata.namespace):
            # A completed namespace is never downgraded by an incremental run.
            _update_namespace(metadata, status="indexing", job_id=job_id)
        generation = _decay_generation(metadata.namespace)
        probe = await canonical_memory_items()
        over_cap = len(probe) > MAX_REINDEX_ITEMS
        items = probe[:MAX_REINDEX_ITEMS]
        progress["over_cap"] = over_cap
        existing = await asyncio.to_thread(vector_store.namespace_row_texts, metadata)
        pending = [item for item in items if not is_covered(item, existing)]
        progress["skipped_existing"] = len(items) - len(pending)
        planned = pending[:plan["max_items"]]
        progress["planned_items"] = len(planned)
        from src.model_fabric.near_tee_embeddings import estimate_input_tokens
        progress["oversize_items"] = sum(1 for item in planned if estimate_input_tokens([item[1]]) > plan["max_input_tokens"])
        for batch in _batches(planned, max_batch=plan["max_batch_size"], max_tokens=plan["max_input_tokens"]):
            if runner.cancel.is_set():
                await _finish(job_id, owner, fence, "cancelled", reason="operator_cancelled",
                    summary="Re-index cancelled by the operator", result={**result, **progress})
                return
            lease = current_preemptible_lease()
            if lease is not None and lease.preemption_requested:
                progress["reason_code"] = GPU_PREEMPTED_BY_INTERACTIVE_REASON
                await _finish(job_id, owner, fence, "cancelled",
                    reason=GPU_PREEMPTED_BY_INTERACTIVE_REASON,
                    summary="Re-index yielded to interactive chat; start another run to resume",
                    result={**result, **progress})
                return
            # Keep the lease live before each (possibly long) broker call and
            # yield so queued chat is admitted first by the broker.
            await durable_job_repository.heartbeat_job(job_id, owner=owner, fencing_token=fence,
                lease_seconds=LEASE_SECONDS)
            await asyncio.sleep(0)
            try:
                vectors, cost, used = await asyncio.to_thread(embed_batch, [item[1] for item in batch],
                    principal=principal)
            except GpuPreemptedError as exc:
                # Previous batches are already persisted and checkpointed; yield cleanly.
                progress["reason_code"] = exc.reason
                await _finish(job_id, owner, fence, "cancelled", reason=exc.reason,
                    summary="Re-index yielded to interactive chat; start another run to resume",
                    result={**result, **progress})
                return
            except EmbeddingError as exc:
                progress["spent_microusd"] += int(getattr(exc, "cost_microusd", None) or 0)
                # An uncertain call outcome is never replayed; a request NEAR
                # has not priced yet is not a liability (#1284).
                status = "unknown_external_effect" if exc.reason_code in UNKNOWN_REASONS else "blocked"
                await _finish(job_id, owner, fence, status, reason=exc.reason_code,
                    summary="Re-index stopped: " + exc.reason_code, result={**result, **progress})
                return
            progress["spent_microusd"] += int(cost or 0)
            if used != metadata:
                await _finish(job_id, owner, fence, "blocked", reason="embedding_space_changed",
                    summary="Embedding namespace changed during re-index", result={**result, **progress})
                return
            await asyncio.to_thread(vector_store.write_namespace_rows, metadata,
                [{"id": item[0], "text": item[1], "category": item[2], "vector": vector}
                    for item, vector in zip(batch, vectors)])
            progress["indexed_items"] += len(batch)
            progress["batches"] += 1
            current = await durable_job_repository.get_job(job_id)
            await durable_job_repository.record_checkpoint(job_id, checkpoint_id=f"near-reindex:{progress['batches']}",
                state=dict(progress), checkpoint_payload=dict(progress), owner=owner, fencing_token=fence,
                expected_revision=current["revision"])
        # Verified local readback of the derived index before success: every
        # canonical memory not excluded as oversize is present with its text.
        if not over_cap:
            # Derived rows of memories that are no longer active canonical
            # memory (deleted, tombstoned, archived) are removed. A memory's
            # own id and its add_memory embedding id both count as canonical.
            canonical_ids = {item[0] for item in items} | {item[3] for item in items if item[3]}
            stale = [row_id for row_id in existing if row_id not in canonical_ids]
            if stale:
                await asyncio.to_thread(vector_store.delete_namespace_rows, metadata, stale)
        stored = await asyncio.to_thread(vector_store.namespace_row_texts, metadata)
        covered = [item for item in items if is_covered(item, stored)]
        digest = hashlib.sha256(json.dumps(sorted((item[0], hashlib.sha256(item[1].encode()).hexdigest())
            for item in covered)).encode()).hexdigest()
        current = await durable_job_repository.get_job(job_id)
        await durable_job_repository.record_readback(job_id, target_path=f"lance/memories__{metadata.namespace}",
            status="succeeded", effect_type="near_embedding_index", effect_id=f"near-reindex-index:{job_id}",
            target_digest=digest, readback_id=f"near-reindex-readback:{job_id}",
            verified_at=datetime.now(timezone.utc).isoformat(),
            details={"verified": True, "memory_status": "derived_index_only", "covered_items": len(covered),
                "canonical_items": len(items)},
            owner=owner, fencing_token=fence, expected_revision=current["revision"])
        oversize = {item[0] for item in items if estimate_input_tokens([item[1]]) > plan["max_input_tokens"]}
        covered_ids = {item[0] for item in covered}
        remaining = sum(1 for item in items if item[0] not in covered_ids and item[0] not in oversize)
        progress["covered_items"] = len(covered)
        if over_cap:
            # More canonical memories than one run may cover: never complete.
            _update_namespace(metadata, status="incomplete", job_id=job_id, reason_code=_reason(plan.get("provider"), "reindex_over_cap"),
                remaining_items=max(remaining, 0))
        elif remaining == 0:
            # Oversize memories (over the slot's input bound) are never
            # truncated; they stay reachable through lexical recall only.
            _complete_if_unchanged(metadata, generation, job_id=job_id, item_count=len(items), reason_code=None,
                excluded_oversize_items=progress["oversize_items"],
                completed_at=datetime.now(timezone.utc).isoformat())
        else:
            _update_namespace(metadata, status="incomplete", job_id=job_id, remaining_items=max(remaining, 0),
                reason_code=_reason(plan.get("provider"), "reindex_items_remaining"), oversize_items=progress["oversize_items"])
        await _finish(job_id, owner, fence, "succeeded", summary=f"Indexed {progress['indexed_items']} memories",
            result={**result, **progress, "remaining_items": max(remaining, 0)})
    except Exception:
        logger.exception("re-index run failed")
        try:
            await _finish(job_id, owner, fence, "blocked", reason=_reason(plan.get("provider"), "reindex_failed"),
                summary="Re-index failed; start another run to resume", result={**result, **progress})
        except Exception:
            logger.exception("could not record the re-index failure")
    finally:
        _runners.pop(job_id, None)


def _reset_reindex_state() -> None:
    """Test isolation: forget process-local runners."""
    _runners.clear()


def new_request_uuid() -> str:
    return str(uuid4())
