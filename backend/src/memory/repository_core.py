"""Core shared constants, predicates, and primitives for canonical memory persistence."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import os
import re
import sys
from typing import TYPE_CHECKING, Any, Iterator, TypeVar, cast

from sqlalchemy import and_, case, exists, func, or_, text
from sqlmodel import col, select

from src.db.models import (
    Memory,
    MemoryCategory,
    MemoryEdgeType,
    MemoryEntityType,
    MemoryEpisode,
    MemoryEpisodeType,
    MemoryKind,
    MemoryProposal,
    MemorySnapshotKind,
    MemorySource,
    MemoryStatus,
    MemoryTombstone,
)
from src.extensions.capability_execution import _effect_mac_key

if TYPE_CHECKING:
    from src.memory.repository import MemoryRepository


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_entity_key(name: str, entity_type: MemoryEntityType | str) -> str:
    normalized_type = _coerce_enum(entity_type, MemoryEntityType).value
    return f"{normalized_type}:{' '.join(name.strip().lower().split())}"


def _normalize_entity_name(name: str) -> str:
    return " ".join(name.strip().lower().split())


def _name_contains_requested_tokens(candidate_name: str, requested_name: str) -> bool:
    candidate_tokens = _normalize_entity_name(candidate_name).split()
    requested_tokens = _normalize_entity_name(requested_name).split()
    if not candidate_tokens or not requested_tokens or len(requested_tokens) > len(candidate_tokens):
        return False
    for index in range(len(candidate_tokens) - len(requested_tokens) + 1):
        if candidate_tokens[index : index + len(requested_tokens)] == requested_tokens:
            return True
    return False


_EnumT = TypeVar("_EnumT", bound=Enum)


def _coerce_enum(
    value: Any,
    enum_cls: type[_EnumT],
) -> _EnumT:
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {enum_cls.__name__}: {value!r}") from exc


END_OF_DAY_REPORT_SOURCE_TOOL = "end_of_day_goal_report"
END_OF_DAY_REPORT_KIND = "end_of_day_goal_report"
END_OF_DAY_REPORT_SCHEMA = "seraph.end_of_day_goal_report.v1"
END_OF_DAY_REPORT_LIST_MAX = 100
END_OF_DAY_REPORT_SCAN_CAP = 1_000


def end_of_day_report_metadata(episode: MemoryEpisode) -> dict[str, Any]:
    """Parse an episode's stored metadata JSON; malformed metadata is empty."""

    try:
        payload = json.loads(episode.metadata_json or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def is_end_of_day_report_episode(episode: MemoryEpisode) -> bool:
    """True only for episodes written by ``store_end_of_day_goal_report``."""

    if str(getattr(episode.episode_type, "value", episode.episode_type)) != MemoryEpisodeType.observer.value:
        return False
    if episode.source_tool_name != END_OF_DAY_REPORT_SOURCE_TOOL:
        return False
    metadata = end_of_day_report_metadata(episode)
    return (
        metadata.get("kind") == END_OF_DAY_REPORT_KIND
        and metadata.get("artifact_schema") == END_OF_DAY_REPORT_SCHEMA
    )


_CANONICAL_MEMORY_DELETE_EXPORT_REASON = "operator_delete_export"
_CANONICAL_MEMORY_REDACTED_STATE = "canonical_memory_redacted"
_CANONICAL_MEMORY_DELETE_ACTIONS = frozenset({
    "propagate_delete_export",
    "operator_delete_export",
})
_CANONICAL_MEMORY_DELETE_CONTENT = "[delete/export propagated by operator]"
# Durable marker for the derived vector purge (#1119).  It is written in the
# same transaction that removes a memory's canonical text, and set to
# "covered" only after the text is gone from the lance store at rest.  A
# pending marker survives a crash or a failed purge and is picked up by the
# next purge.
DERIVED_VECTOR_PURGE_KEY = "derived_vector_purge"
DERIVED_VECTOR_PURGE_PENDING = "pending"
DERIVED_VECTOR_PURGE_COVERED = "covered"
DERIVED_VECTOR_PURGE_NOT_COVERED = "not_covered"
# Each pending mark carries a fresh token; the purge marks a row covered only
# if the token it read is still current, so a row marked pending again
# meanwhile (a restore reapply) is never closed by an older purge.
DERIVED_VECTOR_PURGE_TOKEN_KEY = "derived_vector_purge_token"


def mark_derived_vector_purge_pending(metadata: dict[str, Any]) -> dict[str, Any]:
    """Set the durable pending marker (with a new token) on ``metadata``."""
    metadata[DERIVED_VECTOR_PURGE_KEY] = DERIVED_VECTOR_PURGE_PENDING
    metadata[DERIVED_VECTOR_PURGE_TOKEN_KEY] = os.urandom(16).hex()
    return metadata


def _metadata_json_field(path: str):
    """``json_extract`` that yields NULL, never an error, on malformed JSON."""
    return case(
        (func.json_valid(Memory.metadata_json) == 1, func.json_extract(Memory.metadata_json, path)),
        else_=None,
    )


def _derived_vector_purge_pending_clause():
    # The LIKE is a cheap prefilter on the key name (json.dumps always
    # quotes keys); the JSON-path comparison is the exact, spacing-free test.
    return and_(
        col(Memory.metadata_json).contains(f'"{DERIVED_VECTOR_PURGE_KEY}"'),
        _metadata_json_field(f"$.{DERIVED_VECTOR_PURGE_KEY}") == DERIVED_VECTOR_PURGE_PENDING,
    )
_EMPTY_TOMBSTONE_REVISION = hashlib.sha256(b"[]").hexdigest()
_MEMORY_EXPORT_SCHEMA_VERSION = "guardian.memory.export.v1"
_MEMORY_INDEX_SCHEMA_VERSION = "guardian.memory.derived_index.v1"
_MAX_RECOVERY_RECORDS = 10_000
_MAX_RECOVERY_SOURCE_RECORDS = 10_000
_MAX_RECOVERY_SOURCES_PER_RECORD = 1_000

# The browser cursor is deliberately a small, versioned envelope.  It carries
# only the two fields that define the stable record ordering; callers cannot
# use it to select an owner or bypass the authenticated query scope.
_MEMORY_RECORD_CURSOR_VERSION = 1
_MEMORY_RECORD_QUERY_MAX_LENGTH = 200
_MEMORY_RECORD_PAGE_DEFAULT = 20
_MEMORY_RECORD_PAGE_MAX = 50
_MEMORY_RECORD_SOURCE_MAX = 50
_MEMORY_RECORD_EDGE_MAX = 50
_MEMORY_RECORD_SCAN_MAX_BATCHES = 2
_MEMORY_RECORD_SUMMARY_MAX = 8_192
_MEMORY_RECORD_CONTENT_MAX = 65_536
_MEMORY_RECORD_SNIPPET_MAX = 2_048
# M5 acceptance normalizes canonical text to this existing limit.  The
# browser's verification check uses a SQL prefix capped at max+1 so a legacy
# oversized row cannot trigger an unbounded deferred content load.
_MEMORY_RECORD_M5_TEXT_MAX = 2_000
_MEMORY_RECORD_M5_SCOPE_MAX = 16_384
_MEMORY_RECORD_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,254}$")
_MEMORY_RECORD_DIGEST = re.compile(r"^[0-9a-fA-F]{64}$")
_MEMORY_RECORD_SAFE_PROVENANCE_FIELDS = (
    "proposal_id",
    "recovered_from_proposal_id",
    "source_task_id",
    "source_attempt_id",
    "goal_id",
    "artifact_ref",
    "readback_ref",
    "evidence_digest",
    "artifact_digest",
    "readback_digest",
    "typed_input_digest",
    "source_context_digest",
)



# One guardian-state build reconciles tombstones at most once (#1074).
_TOMBSTONE_RECONCILIATION_SCOPE: ContextVar[tuple[object, dict[str, dict[str, int | str]]] | None] = ContextVar(
    "seraph_tombstone_reconciliation_scope", default=None,
)


@contextmanager
def tombstone_reconciliation_scope() -> Iterator[None]:
    """Reuse one tombstone reconciliation receipt for the enclosed work.

    Only a receipt computed inside the scope is reused, and only by the task
    that opened it: tasks it spawns inherit the context but reconcile for
    themselves, so concurrent work never trusts another task's receipt.
    """
    token = _TOMBSTONE_RECONCILIATION_SCOPE.set((asyncio.current_task(), {}))
    try:
        yield
    finally:
        _TOMBSTONE_RECONCILIATION_SCOPE.reset(token)


async def _begin_canonical_write(db) -> None:
    """Serialize canonical writes across tasks and processes on SQLite.

    Canonical deletion is a durable authority.  A deferred SQLite transaction
    can otherwise read a clean row and only acquire the writer lock after a
    concurrent delete has committed.  ``BEGIN IMMEDIATE`` makes the read,
    guard, and write one cross-process critical section.
    """

    await db.execute(text("BEGIN IMMEDIATE"))


async def _memory_tombstone_revision(
    db,
    *,
    owner_session_id: str | None = None,
) -> str:
    """Return a content-free revision for the durable delete ledger.

    Recovery exports use an owner-scoped revision so one operator session does
    not learn that another session's delete ledger changed.  Internal
    reconciliation callers omit the owner and retain the global authority.
    """

    statement = select(
        MemoryTombstone.id,
        MemoryTombstone.memory_id,
        MemoryTombstone.created_at,
    ).select_from(MemoryTombstone).outerjoin(
        Memory,
        col(Memory.id) == col(MemoryTombstone.memory_id),
    )
    normalized_owner = str(owner_session_id or "").strip()
    if normalized_owner:
        statement = statement.where(Memory.source_session_id == normalized_owner)
    rows = (await db.execute(statement.order_by(col(MemoryTombstone.created_at).asc(), col(MemoryTombstone.id).asc()))).all()
    payload = [
        {
            "id": str(row[0]),
            "memory_id": str(row[1]),
            "created_at": _recovery_timestamp(row[2]),
        }
        for row in rows
    ]
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _parse_recovery_timestamp(value: Any, *, field_name: str) -> datetime | None:
    """Parse an archive timestamp without accepting local-time ambiguity."""

    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must include a timezone")
    return _normalize_utc_timestamp(parsed)


def _normalize_utc_timestamp(value: datetime | None) -> datetime | None:
    """Normalize persisted or incoming datetimes before recovery comparisons."""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _recovery_timestamp(value: datetime | None) -> str | None:
    aware = _normalize_utc_timestamp(value)
    return aware.isoformat() if aware is not None else None


def _recovery_json_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()


_MEMORY_EXPORT_ENVELOPE_FIELDS = (
    "schema_version",
    "owner_session_id",
    "canonical_tombstone_revision",
    "memories",
    "tombstones",
    "m5_proposals",
    "m5_decision_receipts",
    "generated_at",
    "status",
    "operator_status",
    "provenance",
    "no_learning_reason",
    "reconciliation",
    "counts",
    "memory_ids",
    "tombstone_ids",
)


def _canonical_memory_without_tombstone_clause(memory_model=Memory):
    """Return the SQL predicate for a memory with no durable delete authority."""

    return ~exists().where(MemoryTombstone.memory_id == memory_model.id)


def _ordinary_model_memory_clause(memory_model=Memory):
    """Offer-only learning cannot become an unrelated model instruction.

    The canonical proposal link also excludes damaged/rewritten metadata.
    This predicate is for model consumers, not canonical inspection/recovery.
    """
    metadata = case((func.json_valid(memory_model.metadata_json) == 1,
        memory_model.metadata_json), else_="{}")
    namespaces = ("guardian_opportunity_preference.v1", "task_method_scope.v1")
    return and_(
        *(func.coalesce(func.json_extract(metadata, path), "").not_in(namespaces) for path in (
            "$.work_board_provenance.memory_scope.schema_version",
            "$.provenance.memory_scope.schema_version", "$.memory_scope.schema_version")),
        ~exists().where(MemoryProposal.accepted_memory_id == memory_model.id,
            MemoryProposal.schema_version.in_(("opportunity_recommendation.v1", "task_method_proposal.v1"))),
    )


def _canonical_memory_without_deletion_marker_clause(memory_model=Memory):
    """Return the SQL predicate for rows without a canonical delete marker.

    The Python marker checker remains the final defense for malformed or
    future metadata shapes, but list/count queries must exclude today's
    terminal rows before materializing an owner scope.  SQLite's JSON
    functions let this predicate mirror the existing marker vocabulary while
    keeping owner filtering and pagination inside SQL.
    """

    raw_metadata = func.coalesce(memory_model.metadata_json, "")
    safe_metadata = case(
        (func.json_valid(raw_metadata) == 1, raw_metadata),
        else_="{}",
    )

    def json_text(path: str):
        return func.lower(
            func.trim(func.coalesce(func.json_extract(safe_metadata, path), ""))
        )

    def json_type(path: str):
        return func.json_type(safe_metadata, path)

    operator_control_type = json_type("$.operator_control")
    nested_operator_control_malformed = and_(
        operator_control_type.is_not(None),
        operator_control_type != "object",
    )

    text_fields = (
        "$.archived_reason",
        "$.delete_export_state",
        "$.last_action",
        "$.operator_control.delete_export_state",
        "$.operator_control.last_action",
    )
    malformed_text_field = or_(*(
        and_(
            json_type(path).is_not(None),
            json_type(path) != "text",
        )
        for path in text_fields
    ))
    malformed_metadata = or_(
        and_(
            func.length(func.trim(raw_metadata)) > 0,
            or_(
                func.json_valid(raw_metadata) != 1,
                func.json_type(safe_metadata, "$") != "object",
            ),
        ),
        nested_operator_control_malformed,
        malformed_text_field,
    )

    marker = or_(
        json_text("$.archived_reason") == _CANONICAL_MEMORY_DELETE_EXPORT_REASON,
        json_text("$.operator_control.delete_export_state")
        == _CANONICAL_MEMORY_REDACTED_STATE,
        json_text("$.delete_export_state") == _CANONICAL_MEMORY_REDACTED_STATE,
        json_text("$.operator_control.last_action").in_(_CANONICAL_MEMORY_DELETE_ACTIONS),
        json_text("$.last_action").in_(_CANONICAL_MEMORY_DELETE_ACTIONS),
        func.trim(memory_model.content) == _CANONICAL_MEMORY_DELETE_CONTENT,
        func.trim(func.coalesce(memory_model.summary, ""))
        == _CANONICAL_MEMORY_DELETE_CONTENT,
        and_(
            memory_model.status.in_((MemoryStatus.archived, MemoryStatus.superseded)),
            malformed_metadata,
        ),
    )
    return ~marker


def _canonical_memory_is_active(memory: Memory) -> bool:
    try:
        return _coerce_enum(memory.status, MemoryStatus) is MemoryStatus.active
    except (TypeError, ValueError):
        return False


def _canonical_memory_deletion_marker(
    memory: Memory,
    *,
    check_text: bool = True,
) -> str | None:
    """Return a durable canonical delete marker, if one is present.

    Canonical delete/export is terminal for the local memory record. Read both
    the current nested operator-control fields and older top-level markers so
    provider or learning ingress cannot revive a tombstone after a metadata
    shape migration. Malformed metadata on an archived or superseded row fails
    closed because it cannot disprove that a canonical deletion marker exists;
    an active malformed row remains an ordinary writable record.
    """

    raw_metadata = getattr(memory, "metadata_json", None)
    metadata_malformed = False
    try:
        parsed_metadata = json.loads(raw_metadata or "{}")
    except (TypeError, json.JSONDecodeError):
        parsed_metadata = {}
        metadata_malformed = bool(raw_metadata)
    metadata = parsed_metadata if isinstance(parsed_metadata, dict) else {}
    if not isinstance(parsed_metadata, dict):
        metadata_malformed = True

    operator_control_value = metadata.get("operator_control")
    if operator_control_value is None:
        operator_control: dict[str, Any] = {}
    elif isinstance(operator_control_value, dict):
        operator_control = operator_control_value
    else:
        operator_control = {}
        metadata_malformed = True

    def _marker_value(value: Any) -> str:
        if not isinstance(value, str):
            return ""
        return value.strip().lower()

    archived_reason = _marker_value(metadata.get("archived_reason"))
    if "archived_reason" in metadata and not isinstance(metadata.get("archived_reason"), str):
        metadata_malformed = True
    if archived_reason == _CANONICAL_MEMORY_DELETE_EXPORT_REASON:
        return f"archived_reason={archived_reason}"

    delete_export_state_value = operator_control.get("delete_export_state")
    top_level_delete_export_state = metadata.get("delete_export_state")
    if "delete_export_state" in operator_control and not isinstance(delete_export_state_value, str):
        metadata_malformed = True
    if "delete_export_state" in metadata and not isinstance(top_level_delete_export_state, str):
        metadata_malformed = True
    for delete_export_state in (
        _marker_value(delete_export_state_value),
        _marker_value(top_level_delete_export_state),
    ):
        if delete_export_state == _CANONICAL_MEMORY_REDACTED_STATE:
            return f"delete_export_state={delete_export_state}"

    last_action_value = operator_control.get("last_action")
    if "last_action" in operator_control and not isinstance(last_action_value, str):
        metadata_malformed = True
    top_level_last_action = metadata.get("last_action")
    if "last_action" in metadata and not isinstance(top_level_last_action, str):
        metadata_malformed = True
    for last_action in (
        _marker_value(last_action_value),
        _marker_value(top_level_last_action),
    ):
        if last_action in _CANONICAL_MEMORY_DELETE_ACTIONS:
            return f"last_action={last_action}"

    # The propagated replacement is itself a canonical redaction marker. Keep
    # this fallback for records written before the explicit state fields. A
    # metadata-only browser read can skip these deferred text columns because
    # the SQL scope already contains the same bounded marker predicates.
    if check_text:
        content = str(getattr(memory, "content", "") or "").strip()
        summary = str(getattr(memory, "summary", "") or "").strip()
        if content == _CANONICAL_MEMORY_DELETE_CONTENT:
            return "content=canonical_memory_redacted"
        if summary == _CANONICAL_MEMORY_DELETE_CONTENT:
            return "summary=canonical_memory_redacted"

    if metadata_malformed:
        status = getattr(memory, "status", None)
        try:
            normalized_status = _coerce_enum(status, MemoryStatus).value
        except (TypeError, ValueError):
            normalized_status = str(status or "").strip().lower()
        if normalized_status in {MemoryStatus.archived.value, MemoryStatus.superseded.value}:
            return "metadata=malformed_suppressed_memory"

    return None


def _sqlite_json_object_path(key: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return f"$.{key}"
    escaped_key = key.replace('"', '\\"')
    return f'$."{escaped_key}"'


@dataclass(frozen=True)
class MemoryWriteResult:
    memory_id: str
    subject_entity_id: str | None = None
    project_entity_id: str | None = None
    message_source_count: int = 0
    session_source_created: bool = False


@dataclass(frozen=True)
class MemorySourceWriteResult:
    source_id: str
    created: bool


@dataclass(frozen=True)
class MemoryTombstoneWriteResult:
    memory: Memory
    tombstone: MemoryTombstone
    created: bool




def _resolve_effect_mac_key() -> bytes:
    """Resolve the active effect MAC key via ``src.memory.repository`` when loaded."""
    repo_module = sys.modules.get("src.memory.repository")
    if repo_module is not None:
        return cast(bytes, repo_module._effect_mac_key())
    return _effect_mac_key()


def _resolve_canonical_memory_deletion_marker(
    memory: Memory,
    *,
    check_text: bool = True,
) -> str | None:
    """Resolve deletion-marker inspection via ``src.memory.repository`` when loaded."""
    repo_module = sys.modules.get("src.memory.repository")
    if repo_module is not None:
        return cast(
            str | None,
            repo_module._canonical_memory_deletion_marker(memory, check_text=check_text),
        )
    return _canonical_memory_deletion_marker(memory, check_text=check_text)


def _build_memory_source(**kwargs: Any) -> MemorySource:
    """Construct ``MemorySource`` via ``src.memory.repository`` when loaded."""
    repo_module = sys.modules.get("src.memory.repository")
    if repo_module is not None:
        return cast(MemorySource, repo_module.MemorySource(**kwargs))
    return MemorySource(**kwargs)


class _MemoryRepositoryBase:
    """Runtime no-op base declaring shared ``MemoryRepository`` host attributes for mypy."""

    if TYPE_CHECKING:
        _scoped_memory_locks: dict[str, asyncio.Lock]
        _canonical_memory_lock: asyncio.Lock
        _last_purge_failure_signature: str | None

        @staticmethod
        def _normalize_memory_text(value: str | None) -> str: ...

        @staticmethod
        def _normalize_source_snippet(value: str | None) -> str | None: ...

        def _get_scoped_memory_lock(
            self,
            *,
            kind: MemoryKind,
            scope: dict[str, Any],
        ) -> asyncio.Lock: ...

        @staticmethod
        def _scoped_memory_key(
            *,
            kind: MemoryKind,
            scope: dict[str, Any],
        ) -> str: ...

        @staticmethod
        def _normalize_episode_kwargs(
            *,
            episode_type: MemoryEpisodeType | str,
            summary: str,
            content: str,
            session_id: str | None,
            source_message_id: str | None,
            source_tool_name: str | None,
            source_role: str | None,
            subject_entity_id: str | None,
            project_entity_id: str | None,
            salience: float,
            confidence: float,
            metadata: dict[str, Any] | None,
            observed_at: datetime | None,
        ) -> dict[str, Any]: ...

        async def reconcile_memory_tombstones(
            self,
            *,
            owner_session_id: str | None = None,
            _acquire_lock: bool = True,
        ) -> dict[str, int | str]: ...

        async def get_memory_tombstone_revision(
            self,
            *,
            owner_session_id: str | None = None,
        ) -> str: ...

        async def list_memories_for_reindex(self, *, limit: int = 10_000) -> list[Memory]: ...

        async def purge_pending_derived_vectors(
            self,
            *,
            owner_session_id: str | None = None,
        ) -> dict[str, Any]: ...
