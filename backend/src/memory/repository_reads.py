"""Canonical memory record queries, provenance validation, and read projections."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote

from sqlalchemy import and_, case, exists, func, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer
from sqlmodel import col, select

from src.db.engine import get_session
from src.db.models import (
    Goal,
    Memory,
    MemoryCategory,
    MemoryEdge,
    MemoryEdgeType,
    MemoryEntity,
    MemoryEntityType,
    MemoryEpisode,
    MemoryEpisodeType,
    MemoryKind,
    MemoryProposal,
    MemoryProposalPrivacyState,
    MemoryProposalStatus,
    MemorySnapshot,
    MemorySnapshotKind,
    MemorySource,
    MemoryStatus,
    MemoryTombstone,
    WorkBoardAttempt,
    WorkBoardDecisionAdmissionStatus,
    WorkBoardDecisionReceipt,
    WorkBoardDecisionStatus,
    WorkBoardTask,
)
import src.vault.redaction as vault_redaction
from src.extensions.capability_execution import CapabilityJournalError
from src.memory.repository_core import (
    END_OF_DAY_REPORT_KIND,
    END_OF_DAY_REPORT_LIST_MAX,
    END_OF_DAY_REPORT_SCAN_CAP,
    END_OF_DAY_REPORT_SCHEMA,
    END_OF_DAY_REPORT_SOURCE_TOOL,
    _EMPTY_TOMBSTONE_REVISION,
    _MEMORY_RECORD_CONTENT_MAX,
    _MEMORY_RECORD_CURSOR_VERSION,
    _MEMORY_RECORD_DIGEST,
    _MEMORY_RECORD_EDGE_MAX,
    _MEMORY_RECORD_M5_SCOPE_MAX,
    _MEMORY_RECORD_M5_TEXT_MAX,
    _MEMORY_RECORD_PAGE_DEFAULT,
    _MEMORY_RECORD_PAGE_MAX,
    _MEMORY_RECORD_QUERY_MAX_LENGTH,
    _MEMORY_RECORD_REFERENCE,
    _MEMORY_RECORD_SAFE_PROVENANCE_FIELDS,
    _MEMORY_RECORD_SCAN_MAX_BATCHES,
    _MEMORY_RECORD_SNIPPET_MAX,
    _MEMORY_RECORD_SOURCE_MAX,
    _MEMORY_RECORD_SUMMARY_MAX,
    _MemoryRepositoryBase,
    _canonical_memory_without_deletion_marker_clause,
    _canonical_memory_without_tombstone_clause,
    _coerce_enum,
    _memory_tombstone_revision,
    _name_contains_requested_tokens,
    _normalize_entity_key,
    _normalize_entity_name,
    _normalize_utc_timestamp,
    _now,
    _ordinary_model_memory_clause,
    _parse_recovery_timestamp,
    _recovery_timestamp,
    _resolve_canonical_memory_deletion_marker,
    _sqlite_json_object_path,
    is_end_of_day_report_episode,
)
from src.memory.repository_m5 import (
    _M5_RECOVERY_DIGEST,
    _m5_receipt_binding_matches,
    _m5_receipt_integrity_matches,
    _m5_rollback_lifecycle_state,
    _m5_rollback_marker_from_memory,
    _m5_rollback_marker_state,
    _m5_rollback_proposal_id_from_memory,
    _m5_selection_binding_matches,
    _m5_selection_scope,
    _m5_verified_source_binding,
)

if TYPE_CHECKING:
    from src.coach.evidence import EvidenceReadGrant, SourceEvidence

def _encode_memory_record_cursor(updated_at: datetime, memory_id: str) -> str:
    payload = {
        "v": _MEMORY_RECORD_CURSOR_VERSION,
        "updated_at": _recovery_timestamp(updated_at),
        "id": str(memory_id),
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return encoded.rstrip("=")


def _decode_memory_record_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    normalized = str(cursor or "").strip()
    if not normalized:
        return None
    try:
        padded = normalized + ("=" * (-len(normalized) % 4))
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError, binascii.Error) as exc:
        raise ValueError("cursor must be a valid opaque memory record cursor") from exc
    if not isinstance(payload, dict) or payload.get("v") != _MEMORY_RECORD_CURSOR_VERSION:
        raise ValueError("cursor must be a valid opaque memory record cursor")
    memory_id = payload.get("id")
    timestamp = payload.get("updated_at")
    if not isinstance(memory_id, str) or not memory_id.strip() or not isinstance(timestamp, str):
        raise ValueError("cursor must be a valid opaque memory record cursor")
    try:
        parsed_timestamp = _parse_recovery_timestamp(timestamp, field_name="cursor.updated_at")
    except ValueError as exc:
        raise ValueError("cursor must be a valid opaque memory record cursor") from exc
    if parsed_timestamp is None:
        raise ValueError("cursor must be a valid opaque memory record cursor")
    return parsed_timestamp, memory_id.strip()


def _escape_memory_record_query(value: str) -> str:
    """Escape LIKE metacharacters so record search remains literal."""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _memory_record_reference(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if (
        not normalized
        or not _MEMORY_RECORD_REFERENCE.fullmatch(normalized)
        or normalized.startswith("/")
        or ".." in normalized.split("/")
        or "://" in normalized
    ):
        return None
    return normalized


def _memory_record_digest(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not _MEMORY_RECORD_DIGEST.fullmatch(normalized):
        return None
    return normalized


def _memory_record_bounded_text(
    value: Any,
    *,
    max_length: int,
) -> tuple[str | None, bool]:
    """Return a bounded text preview and whether the source was capped."""

    if value is None:
        return None, False
    normalized = str(value)
    if len(normalized) <= max_length:
        return normalized, False
    return normalized[:max_length], True


def _memory_record_scope_statement(
    *,
    owner_session_id: str,
    query: str | None = None,
    kind: MemoryKind | str | None = None,
    status: MemoryStatus | str | None = MemoryStatus.active,
    cursor: tuple[datetime, str] | None = None,
    recovered_read_scopes: dict[str, str] | None = None,
):
    """Build the owner-fenced SQL scope used by both record reads.

    Keep the owner predicate first in the condition list.  Besides documenting
    the trust boundary, this makes it difficult for a future search/count
    change to accidentally become a global memory query.
    """

    normalized_owner = str(owner_session_id or "").strip()
    if not normalized_owner:
        raise ValueError("owner_session_id is required")
    normalized_status = _coerce_enum(status, MemoryStatus) if status is not None else None
    normalized_query = None if query is None else str(query)
    if normalized_query is not None and len(normalized_query) > _MEMORY_RECORD_QUERY_MAX_LENGTH:
        raise ValueError("q must be at most 200 characters")

    from src.auth.ownership import read_scope_clause
    conditions = [
        read_scope_clause(Memory.id, Memory.source_session_id, normalized_owner, recovered_read_scopes or {}),
        _canonical_memory_without_tombstone_clause(),
        _canonical_memory_without_deletion_marker_clause(),
        *([Memory.status == normalized_status] if normalized_status is not None else []),
    ]
    if kind is not None:
        conditions.append(Memory.kind == _coerce_enum(kind, MemoryKind))
    if normalized_query:
        escaped_query = _escape_memory_record_query(normalized_query.lower())
        pattern = f"%{escaped_query}%"
        conditions.append(
            or_(
                func.lower(Memory.content).like(pattern, escape="\\"),
                func.lower(func.coalesce(Memory.summary, "")).like(pattern, escape="\\"),
            )
        )
    if cursor is not None:
        cursor_timestamp, cursor_id = cursor
        conditions.append(
            or_(
                col(Memory.updated_at) < cursor_timestamp,
                (col(Memory.updated_at) == cursor_timestamp) & (col(Memory.id) < cursor_id),
            )
        )
    return select(Memory).where(*conditions)


def _memory_record_metadata(memory: Memory) -> dict[str, Any]:
    try:
        parsed = json.loads(memory.metadata_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _memory_record_safe_provenance(
    memory: Memory,
    sources: list[MemorySource],
    *,
    sources_truncated: bool = False,
) -> dict[str, Any]:
    """Project only bounded, opaque provenance references for the browser."""

    metadata = _memory_record_metadata(memory)
    provenance = metadata.get("work_board_provenance")
    if not isinstance(provenance, dict):
        provenance = metadata.get("provenance")
    if not isinstance(provenance, dict):
        provenance = metadata

    safe: dict[str, Any] = {
        "source_count": len(sources),
        "source_types": sorted(
            {
                str(source.source_type).strip()
                for source in sources
                if str(source.source_type or "").strip()
            }
        ),
        "sources_truncated": bool(sources_truncated),
    }
    privacy_boundary = metadata.get("privacy_boundary")
    if not isinstance(privacy_boundary, str):
        privacy_boundary = provenance.get("privacy_boundary")
    if isinstance(privacy_boundary, str) and privacy_boundary.strip():
        normalized_boundary = privacy_boundary.strip()
        if len(normalized_boundary) <= 128 and "\x00" not in normalized_boundary:
            safe["privacy_boundary"] = normalized_boundary

    if provenance is not metadata:
        schema_version = provenance.get("schema_version")
        if isinstance(schema_version, str) and schema_version == "work_board_provenance.v1":
            safe["schema_version"] = schema_version

    for field in _MEMORY_RECORD_SAFE_PROVENANCE_FIELDS:
        value = provenance.get(field)
        if field.endswith("digest"):
            normalized = _memory_record_digest(value)
        else:
            normalized = _memory_record_reference(value)
        if normalized is not None:
            safe[field] = normalized

    # Presence of a metadata object is not proof.  The asynchronous projection
    # path validates the existing signed M5 binding and owner rows before it
    # changes this conservative value to true.
    safe["verified_source"] = False
    safe["verification_state"] = "unverified"
    return safe


async def _memory_record_owner_validated_provenance(
    db,
    memory: Memory,
    *,
    owner_session_id: str,
    sources: list[MemorySource],
    sources_truncated: bool = False,
) -> dict[str, Any]:
    """Keep provenance only when its referenced owner rows still exist.

    Memory metadata is durable input, not an authority.  M5 references are
    useful to the cockpit only after their existing owner-scoped task,
    attempt, goal, or proposal row is found.  Signed-source status additionally
    goes through the repository's existing M5 MAC verifier.
    """

    safe = _memory_record_safe_provenance(
        memory,
        sources,
        sources_truncated=sources_truncated,
    )
    metadata = _memory_record_metadata(memory)
    provenance = metadata.get("work_board_provenance")
    if not isinstance(provenance, dict):
        provenance = metadata.get("provenance")
    if not isinstance(provenance, dict):
        provenance = metadata
    normalized_owner = str(owner_session_id or "").strip()

    proposal = None
    proposal_id = safe.get("proposal_id")
    if isinstance(proposal_id, str):
        proposal = (
            await db.execute(
                select(MemoryProposal).where(
                    MemoryProposal.proposal_id == proposal_id,
                    MemoryProposal.owner_session_id == normalized_owner,
                    MemoryProposal.accepted_memory_id == memory.id,
                )
            )
        ).scalars().first()
        if proposal is None:
            safe.pop("proposal_id", None)

    # The canonical M5 writer keeps the goal identity inside the durable
    # proposal/binding rather than copying it to memory metadata.  Resolve
    # that authoritative goal by the current operator session before any
    # nested binding fields can be projected into the browser.
    proposal_goal = None
    if proposal is not None and isinstance(proposal.goal_id, str) and proposal.goal_id.strip():
        proposal_goal = (
            await db.execute(
                select(Goal).where(
                    Goal.id == proposal.goal_id.strip(),
                    Goal.owner_session_id == normalized_owner,
                )
            )
        ).scalars().first()

    recovered_proposal_id = safe.get("recovered_from_proposal_id")
    if isinstance(recovered_proposal_id, str):
        recovered = (
            await db.execute(
                select(MemoryProposal.proposal_id).where(
                    MemoryProposal.proposal_id == recovered_proposal_id,
                    MemoryProposal.owner_session_id == normalized_owner,
                )
            )
        ).scalar_one_or_none()
        if recovered is None:
            safe.pop("recovered_from_proposal_id", None)

    task = None
    source_task_id = safe.get("source_task_id")
    if isinstance(source_task_id, str):
        task = (
            await db.execute(
                select(WorkBoardTask).where(
                    WorkBoardTask.task_id == source_task_id,
                    WorkBoardTask.owner_session_id == normalized_owner,
                )
            )
        ).scalars().first()
        if task is None:
            safe.pop("source_task_id", None)
        elif proposal is not None and proposal.source_task_id != task.task_id:
            safe.pop("source_task_id", None)

    source_attempt_id = safe.get("source_attempt_id")
    if isinstance(source_attempt_id, str):
        attempt = (
            await db.execute(
                select(WorkBoardAttempt)
                .join(WorkBoardTask, col(WorkBoardTask.task_id) == col(WorkBoardAttempt.task_id))
                .where(
                    WorkBoardAttempt.attempt_id == source_attempt_id,
                    WorkBoardTask.owner_session_id == normalized_owner,
                )
            )
        ).scalars().first()
        if attempt is None:
            safe.pop("source_attempt_id", None)
        elif proposal is not None and proposal.source_attempt_id != attempt.attempt_id:
            safe.pop("source_attempt_id", None)

    goal = None
    goal_id = safe.get("goal_id")
    if isinstance(goal_id, str):
        goal = (
            await db.execute(
                select(Goal).where(
                    Goal.id == goal_id,
                    Goal.owner_session_id == normalized_owner,
                )
            )
        ).scalars().first()
        if goal is None:
            safe.pop("goal_id", None)
        elif proposal is not None and proposal.goal_id != goal.id:
            safe.pop("goal_id", None)

    # These fields have no independent owner authority.  Keep them only when
    # they agree with an owner-bound accepted proposal for this memory.
    proposal_fields = {
        "evidence_digest": "evidence_digest",
        "readback_ref": "readback_ref",
        "readback_digest": "readback_digest",
        "artifact_ref": "artifact_ref",
        "artifact_digest": "artifact_digest",
        "typed_input_digest": "typed_input_digest",
        "source_context_digest": "source_context_digest",
    }
    if proposal is None:
        for field in proposal_fields:
            safe.pop(field, None)
    else:
        for safe_field, proposal_field in proposal_fields.items():
            if safe.get(safe_field) != getattr(proposal, proposal_field, None):
                safe.pop(safe_field, None)

    # An M5 source is verified only when the durable selection MAC is valid for
    # the current owner and canonical memory metadata.  A copied or malformed
    # ``verified_source_binding`` therefore remains explicitly unverified.
    verified = False
    if proposal is not None:
        try:
            # Match the same canonical authority inputs used by
            # ``list_m5_accepted_memory_candidates`` without calling that
            # resolver: it may block/quarantine stale rows, while this route
            # is a passive read.  In particular, a valid old metadata MAC is
            # insufficient after content or proposal lifecycle changes.
            proposal_status = _coerce_enum(proposal.status, MemoryProposalStatus)
            proposal_privacy = _coerce_enum(
                proposal.privacy_state,
                MemoryProposalPrivacyState,
            )
            proposal_digest = str(proposal.accepted_memory_content_digest or "").strip().lower()
            scope_json = str(proposal.memory_scope_json or "")
            proposal_scope = None
            if len(scope_json) <= _MEMORY_RECORD_M5_SCOPE_MAX:
                try:
                    proposal_scope = json.loads(scope_json)
                except (TypeError, ValueError):
                    proposal_scope = None

            current_digest = None
            if memory.status is MemoryStatus.active and len(scope_json) <= _MEMORY_RECORD_M5_SCOPE_MAX:
                # Never dereference the deferred ORM content here.  SQLite's
                # bounded prefix lets us prove that accepted M5 text is within
                # the canonical 2,000-character limit before hashing it.
                current_prefix = (
                    await db.execute(
                        select(
                            func.substr(
                                Memory.content,
                                1,
                                _MEMORY_RECORD_M5_TEXT_MAX + 1,
                            )
                        ).where(Memory.id == memory.id)
                    )
                ).scalar_one_or_none()
                if (
                    isinstance(current_prefix, str)
                    and 0 < len(current_prefix) <= _MEMORY_RECORD_M5_TEXT_MAX
                ):
                    current_digest = hashlib.sha256(current_prefix.encode("utf-8")).hexdigest()

            has_verified_source = any(
                source.source_type == "work_board_m5"
                and source.source_session_id == normalized_owner
                and source.source_message_id is None
                for source in sources
            )
            verified = bool(
                proposal_status is MemoryProposalStatus.accepted
                and proposal_privacy is not MemoryProposalPrivacyState.redacted
                and memory.status is MemoryStatus.active
                and memory.source_session_id == normalized_owner
                and proposal.owner_session_id == normalized_owner
                and proposal.accepted_memory_id == memory.id
                and proposal.accepted_by_session_id == normalized_owner
                and proposal.accepted_by_principal_id == proposal.owner_principal_id
                and proposal_digest
                and _M5_RECOVERY_DIGEST.fullmatch(proposal_digest)
                and current_digest == proposal_digest
                and provenance.get("accepted_content_digest") == current_digest
                and provenance.get("owner_principal_id") == proposal.owner_principal_id
                and provenance.get("owner_session_id") == normalized_owner
                and provenance.get("source_context_digest") == proposal.source_context_digest
                and has_verified_source
                and proposal_scope is not None
            ) and _m5_selection_binding_matches(
                provenance,
                proposal_id=proposal.proposal_id,
                accepted_content_digest=current_digest,
                decision_effect=proposal.decision_effect,
                memory_scope=proposal_scope,
                source_binding=proposal,
                corrects_memory_id=proposal.corrects_memory_id,
                recovered_from_proposal_id=proposal.recovered_from_proposal_id,
            )
            if verified:
                # These values are intentionally sourced from the current
                # accepted proposal's normalized source binding.  The MAC
                # comparison above has already proved that the binding in
                # memory metadata still equals this proposal, so the browser
                # does not need the writer to duplicate them at top level.
                source_binding = _m5_verified_source_binding(proposal)
                if source_binding is not None:
                    for field in ("artifact_ref", "readback_ref"):
                        normalized_ref = _memory_record_reference(
                            source_binding.get(field)
                        )
                        if normalized_ref is not None:
                            safe[field] = normalized_ref
                    for field in (
                        "artifact_digest",
                        "readback_digest",
                        "typed_input_digest",
                    ):
                        normalized_digest = _memory_record_digest(source_binding.get(field))
                        if normalized_digest is not None:
                            safe[field] = normalized_digest
                    capability_id = _memory_record_reference(
                        source_binding.get("capability_id")
                    )
                    capability_version = _memory_record_reference(
                        source_binding.get("capability_version")
                    )
                    if capability_id is not None:
                        safe["capability_id"] = capability_id
                    if capability_version is not None:
                        safe["capability_version"] = capability_version
                if (
                    proposal_goal is not None
                    and int(proposal_goal.revision or 0) == int(proposal.goal_revision or 0)
                ):
                    safe["goal_id"] = proposal_goal.id
                    safe["goal_revision"] = int(proposal.goal_revision or 0)
        except (CapabilityJournalError, TypeError, ValueError):
            verified = False
    safe["verified_source"] = verified
    safe["verification_state"] = "verified" if verified else "unverified"
    return safe


async def _memory_record_redact(db, value: str | None) -> tuple[str | None, bool]:
    """Redact a projection value without opening an audit-writing session."""

    if value is None:
        return None, False
    try:
        redacted = await vault_redaction.redact_secrets_in_text_readonly(
            db,
            value,
            fail_closed=True,
        )
    except Exception:
        # A passive browser read must fail closed if vault inspection itself is
        # unavailable.  It must never fall back to returning the raw value.
        return "[redaction unavailable]", True
    return redacted, redacted == "[redaction unavailable]"


def _memory_record_links(
    memory_id: str,
    safe_provenance: dict[str, Any],
) -> list[dict[str, str]]:
    """Return typed links to existing owner-authorized inspectors only."""

    normalized_memory_id = _memory_record_reference(memory_id)
    if normalized_memory_id is None:
        return []
    encoded_memory_id = quote(normalized_memory_id, safe="")
    links: list[dict[str, str]] = [
        {
            "kind": "record",
            "label": "Memory record",
            "id": normalized_memory_id,
            "href": f"/api/memory/records/{encoded_memory_id}",
        },
        {
            "kind": "audit",
            "label": "Audit history",
            "id": normalized_memory_id,
            "href": f"/api/memory/audit?memory_id={quote(normalized_memory_id, safe='')}",
        },
    ]
    for field in (
        "proposal_id",
        "source_task_id",
        "source_attempt_id",
        "goal_id",
        "artifact_ref",
        "readback_ref",
    ):
        value = safe_provenance.get(field)
        normalized_value = _memory_record_reference(value)
        if normalized_value is None:
            continue
        kind = {
            "proposal_id": "proposal",
            "source_task_id": "task",
            "source_attempt_id": "attempt",
            "goal_id": "goal",
            "artifact_ref": "artifact",
            "readback_ref": "readback",
        }[field]
        link: dict[str, str] = {
            "kind": kind,
            "label": kind.replace("_", " ").title(),
            "id": normalized_value,
        }
        # The Work Board task inspector is an existing owner-authorized GET.
        # Other opaque references have no universally authorized detail route,
        # so they remain typed IDs without an invented URL.
        if field == "source_task_id":
            link["href"] = f"/api/work-board/tasks/{quote(normalized_value, safe='')}"
        links.append(link)
    return links


async def _load_memory_record_sources(
    db,
    *,
    memory_ids: list[str],
    owner_session_id: str,
) -> tuple[dict[str, list[MemorySource]], set[str]]:
    """Load only owner-bound sources with a bounded per-record projection."""

    source_by_memory: dict[str, list[MemorySource]] = {}
    truncated_memory_ids: set[str] = set()
    normalized_owner = str(owner_session_id or "").strip()
    for memory_id in memory_ids:
        rows = (
            await db.execute(
                select(MemorySource)
                .options(defer(cast(Any, MemorySource.snippet)))
                .where(
                    MemorySource.memory_id == memory_id,
                    MemorySource.source_session_id == normalized_owner,
                )
                .order_by(col(MemorySource.created_at).asc(), col(MemorySource.id).asc())
                .limit(_MEMORY_RECORD_SOURCE_MAX + 1)
            )
        ).scalars().all()
        if len(rows) > _MEMORY_RECORD_SOURCE_MAX:
            truncated_memory_ids.add(memory_id)
        source_by_memory[memory_id] = list(rows[:_MEMORY_RECORD_SOURCE_MAX])
    return source_by_memory, truncated_memory_ids


async def _load_memory_record_previews(
    db,
    *,
    memory_ids: list[str],
    field: str,
    max_length: int,
) -> dict[str, tuple[str | None, bool]]:
    """Load bounded SQL text previews without hydrating legacy large fields."""

    if not memory_ids:
        return {}
    column: Any
    if field == "content":
        column = Memory.content
    elif field == "summary":
        column = Memory.summary
    else:
        raise ValueError("unsupported memory preview field")
    rows = (
        await db.execute(
            select(
                Memory.id,
                func.substr(column, 1, max_length + 1),
            ).where(col(Memory.id).in_(memory_ids))
        )
    ).all()
    return {
        str(memory_id): _memory_record_bounded_text(value, max_length=max_length)
        for memory_id, value in rows
    }


async def _load_memory_record_source_previews(
    db,
    *,
    source_ids: list[str],
    owner_session_id: str,
) -> dict[str, tuple[str | None, bool]]:
    """Load owner-bound, bounded source snippets for a detail response."""

    if not source_ids:
        return {}
    rows = (
        await db.execute(
            select(
                MemorySource.id,
                func.substr(
                    MemorySource.snippet,
                    1,
                    _MEMORY_RECORD_SNIPPET_MAX + 1,
                ),
            )
            .where(
                col(MemorySource.id).in_(source_ids),
                MemorySource.source_session_id == str(owner_session_id or "").strip(),
            )
        )
    ).all()
    return {
        str(source_id): _memory_record_bounded_text(
            value,
            max_length=_MEMORY_RECORD_SNIPPET_MAX,
        )
        for source_id, value in rows
    }


async def current_memory_record_summaries(
    db,
    *,
    owner_session_id: str,
    memory_ids: list[str],
) -> dict[str, tuple[str | None, bool]]:
    """Current owner-visible list-safe summaries for exact record ids.

    Uses the caller's session (so a writer can recheck inside its own
    transaction) with the same owner/tombstone/deletion-marker predicate,
    preview bound and fail-closed redaction as ``list_memory_records``.
    Records no longer visible are omitted.
    """

    ids = list(dict.fromkeys(memory_ids))
    if not ids:
        return {}
    rows = (
        await db.execute(
            _memory_record_scope_statement(owner_session_id=owner_session_id, status=MemoryStatus.active)
            .where(col(Memory.id).in_(ids))
            .options(defer(cast(Any, Memory.content)), defer(cast(Any, Memory.summary)))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    visible = [row for row in rows if _resolve_canonical_memory_deletion_marker(row, check_text=False) is None]
    previews = await _load_memory_record_previews(
        db,
        memory_ids=[row.id for row in visible],
        field="summary",
        max_length=_MEMORY_RECORD_SUMMARY_MAX,
    )
    summaries: dict[str, tuple[str | None, bool]] = {}
    for row in visible:
        value, truncated = previews.get(row.id, (None, False))
        safe_summary, _degraded = await _memory_record_redact(db, value)
        summaries[row.id] = (safe_summary, truncated)
    return summaries


async def _memory_record_projection(
    db,
    memory: Memory,
    *,
    owner_session_id: str,
    sources: list[MemorySource],
    sources_truncated: bool = False,
    summary_preview: tuple[str | None, bool] = (None, False),
    content_preview: tuple[str | None, bool] = (None, False),
    source_previews: dict[str, tuple[str | None, bool]] | None = None,
    detail: bool,
) -> dict[str, Any]:
    safe_provenance = await _memory_record_owner_validated_provenance(
        db,
        memory,
        owner_session_id=owner_session_id,
        sources=sources,
        sources_truncated=sources_truncated,
    )
    summary_value, summary_truncated = summary_preview
    safe_summary, summary_degraded = await _memory_record_redact(db, summary_value)
    raw_metadata = _memory_record_metadata(memory)
    operator_control = raw_metadata.get("operator_control")
    is_pinned = bool(operator_control.get("pinned", False)) if isinstance(operator_control, dict) else False
    payload: dict[str, Any] = {
        "id": memory.id,
        "kind": _coerce_enum(memory.kind, MemoryKind).value,
        "status": _coerce_enum(memory.status, MemoryStatus).value,
        "summary": safe_summary,
        "confidence": float(memory.confidence or 0.0),
        "pinned": is_pinned,
        "created_at": _recovery_timestamp(memory.created_at),
        "updated_at": _recovery_timestamp(memory.updated_at),
        "last_confirmed_at": _recovery_timestamp(memory.last_confirmed_at),
        "source_session_id": owner_session_id,
        "safe_provenance": safe_provenance,
        "privacy_boundary": safe_provenance.get("privacy_boundary"),
        "links": _memory_record_links(memory.id, safe_provenance),
        "summary_truncated": summary_truncated,
    }
    if not detail:
        return payload

    content_value, content_truncated = content_preview
    content, content_degraded = await _memory_record_redact(db, content_value)
    source_payload: list[dict[str, Any]] = []
    source_degraded = False
    snippets_truncated = False
    for source in sources:
        snippet_value, snippet_truncated = (source_previews or {}).get(
            source.id,
            (None, False),
        )
        snippet, snippet_degraded = await _memory_record_redact(db, snippet_value)
        source_degraded = source_degraded or snippet_degraded
        snippets_truncated = snippets_truncated or snippet_truncated
        safe_source_message_id = _memory_record_reference(source.source_message_id)
        source_payload.append(
            {
                "id": source.id,
                "source_type": source.source_type,
                "source_session_id": (
                    source.source_session_id
                    if source.source_session_id == owner_session_id
                    else None
                ),
                "source_message_id": safe_source_message_id,
                "snippet": snippet,
                "snippet_truncated": snippet_truncated,
                "created_at": _recovery_timestamp(source.created_at),
            }
        )

    owner_memory = aliased(Memory)
    owner_memory_ids = (
        select(owner_memory.id)
        .where(owner_memory.source_session_id == owner_session_id)
        .where(_canonical_memory_without_tombstone_clause(owner_memory))
        .where(_canonical_memory_without_deletion_marker_clause(owner_memory))
    )
    edge_rows = (
        await db.execute(
            select(MemoryEdge)
            .where(
                or_(
                    (
                        (col(MemoryEdge.from_memory_id) == memory.id)
                        & col(MemoryEdge.to_memory_id).in_(owner_memory_ids)
                    ),
                    (
                        (col(MemoryEdge.to_memory_id) == memory.id)
                        & col(MemoryEdge.from_memory_id).in_(owner_memory_ids)
                    ),
                )
            )
            .order_by(col(MemoryEdge.created_at).asc(), col(MemoryEdge.id).asc())
            .limit(_MEMORY_RECORD_EDGE_MAX + 1)
        )
    ).scalars().all()
    edges_truncated = len(edge_rows) > _MEMORY_RECORD_EDGE_MAX
    edge_rows = edge_rows[:_MEMORY_RECORD_EDGE_MAX]
    endpoint_ids = {
        edge.from_memory_id for edge in edge_rows
    } | {edge.to_memory_id for edge in edge_rows}
    endpoint_rows = (
        await db.execute(
            select(Memory)
            .options(defer(cast(Any, Memory.content)), defer(cast(Any, Memory.summary)))
            .where(
                col(Memory.id).in_(endpoint_ids),
                Memory.source_session_id == owner_session_id,
                _canonical_memory_without_tombstone_clause(),
                _canonical_memory_without_deletion_marker_clause(),
            )
        )
    ).scalars().all() if endpoint_ids else []
    visible_endpoints = {str(row.id) for row in endpoint_rows}
    edges_truncated = edges_truncated or len(visible_endpoints) < len(endpoint_rows)
    edge_rows = [
        edge
        for edge in edge_rows
        if (
            edge.from_memory_id == memory.id
            and edge.to_memory_id in visible_endpoints
        )
        or (
            edge.to_memory_id == memory.id
            and edge.from_memory_id in visible_endpoints
        )
    ]
    conflict_edges: list[dict[str, Any]] = []
    for edge in edge_rows:
        other_id = edge.to_memory_id if edge.from_memory_id == memory.id else edge.from_memory_id
        if other_id not in visible_endpoints:
            continue
        conflict_edges.append(
            {
                "id": edge.id,
                "edge_type": _coerce_enum(edge.edge_type, MemoryEdgeType).value,
                "direction": "outgoing" if edge.from_memory_id == memory.id else "incoming",
                "memory_id": other_id,
                "weight": float(edge.weight or 0.0),
            }
        )
    payload.update(
        {
            "content": content,
            "content_truncated": content_truncated,
            "redaction_state": (
                "degraded"
                if summary_degraded or content_degraded or source_degraded
                else "available"
            ),
            "sources": source_payload,
            "source_state": {
                "count": len(source_payload),
                "types": safe_provenance.get("source_types", []),
                "verified": safe_provenance.get("verified_source", False),
                "truncated": sources_truncated,
                "snippets_truncated": snippets_truncated,
            },
            "conflict_state": {
                "status": _coerce_enum(memory.status, MemoryStatus).value,
                "superseded_by_memory_id": next(
                    (
                        edge["memory_id"]
                        for edge in conflict_edges
                        if edge["edge_type"] == MemoryEdgeType.supersedes.value
                        and edge["direction"] == "incoming"
                    ),
                    None,
                ),
                "has_conflicts": any(
                    edge["edge_type"] == MemoryEdgeType.contradicts.value
                    for edge in conflict_edges
                ),
                "edges": conflict_edges,
                "truncated": edges_truncated,
            },
            # A visible row has already passed the tombstone and canonical
            # deletion-marker predicates.  Deleted rows return None instead of
            # being represented as recoverable detail.
            "tombstone_state": "none",
            "audit_links": [
                link
                for link in _memory_record_links(memory.id, safe_provenance)
                if link.get("kind") == "audit"
            ],
        }
    )
    return payload



class MemoryRepositoryReadsMixin(_MemoryRepositoryBase):
    """Read-only queries, bounded memory record pagination, and report evidence."""

    async def list_sources(
        self,
        *,
        memory_id: str,
    ) -> list[MemorySource]:
        async with get_session() as db:
            tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(
                        MemoryTombstone.memory_id == memory_id
                    )
                )
            ).scalars().first()
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()
            redact_sources = tombstone is not None or (
                memory is not None and _resolve_canonical_memory_deletion_marker(memory) is not None
            )
            result = await db.execute(
                select(MemorySource)
                .where(MemorySource.memory_id == memory_id)
                .order_by(col(MemorySource.created_at).asc())
            )
            sources = result.scalars().all()
            for source in sources:
                if redact_sources:
                    source.snippet = None
                db.expunge(source)
            return list(sources)

    async def find_merge_candidate(
        self,
        *,
        kind: MemoryKind | str,
        summary: str | None,
        content: str,
        subject_entity_id: str | None = None,
        project_entity_id: str | None = None,
        status: MemoryStatus | str = MemoryStatus.active,
    ) -> Memory | None:
        normalized_kind = _coerce_enum(kind, MemoryKind)
        normalized_status = _coerce_enum(status, MemoryStatus)
        normalized_summary = self._normalize_memory_text(summary)
        normalized_content = self._normalize_memory_text(content)
        if not normalized_summary and not normalized_content:
            return None

        async with get_session() as db:
            stmt = (
                select(Memory)
                .where(Memory.kind == normalized_kind)
                .where(Memory.status == normalized_status)
                .where(_canonical_memory_without_tombstone_clause())
                .order_by(
                    col(Memory.reinforcement).desc(),
                    col(Memory.importance).desc(),
                    col(Memory.updated_at).desc(),
                    col(Memory.created_at).desc(),
                )
            )
            if subject_entity_id is not None:
                stmt = stmt.where(
                    or_(
                        col(Memory.subject_entity_id) == subject_entity_id,
                        col(Memory.subject_entity_id).is_(None),
                    )
                )
            else:
                stmt = stmt.where(col(Memory.subject_entity_id).is_(None))
            if project_entity_id is not None:
                stmt = stmt.where(
                    or_(
                        col(Memory.project_entity_id) == project_entity_id,
                        col(Memory.project_entity_id).is_(None),
                    )
                )
            else:
                stmt = stmt.where(col(Memory.project_entity_id).is_(None))

            candidates = (await db.execute(stmt)).scalars().all()
            for memory in candidates:
                if _resolve_canonical_memory_deletion_marker(memory) is not None:
                    continue
                candidate_summary = self._normalize_memory_text(memory.summary)
                candidate_content = self._normalize_memory_text(memory.content)
                if normalized_summary and candidate_summary == normalized_summary:
                    db.expunge(memory)
                    return memory
                if normalized_content and candidate_content == normalized_content:
                    db.expunge(memory)
                    return memory
            return None

    async def find_entities_by_names(
        self,
        *,
        names: tuple[str, ...],
        entity_type: MemoryEntityType | str,
    ) -> dict[str, MemoryEntity]:
        normalized_entity_type = _coerce_enum(entity_type, MemoryEntityType)
        requested = {
            name: _normalize_entity_key(name, normalized_entity_type)
            for name in dict.fromkeys(name.strip() for name in names if name.strip())
        }
        if not requested:
            return {}

        async with get_session() as db:
            result = await db.execute(
                select(MemoryEntity).where(
                    MemoryEntity.entity_type == normalized_entity_type,
                    ~col(MemoryEntity.canonical_key).startswith("owner:"),
                )
            )
            entities = result.scalars().all()
            resolved: dict[str, MemoryEntity] = {}
            for entity in entities:
                candidate_keys = {
                    _normalize_entity_key(entity.canonical_name, normalized_entity_type)
                }
                candidate_keys.update(
                    _normalize_entity_key(alias, normalized_entity_type)
                    for alias in json.loads(entity.aliases_json or "[]")
                    if alias
                )
                for requested_name, requested_key in requested.items():
                    if requested_key not in candidate_keys or requested_name in resolved:
                        continue
                    resolved[requested_name] = entity
            unresolved_names = [name for name in requested if name not in resolved]
            if unresolved_names and normalized_entity_type == MemoryEntityType.project:
                for requested_name in unresolved_names:
                    matches: list[MemoryEntity] = []
                    for entity in entities:
                        candidate_names = [entity.canonical_name]
                        candidate_names.extend(
                            alias for alias in json.loads(entity.aliases_json or "[]") if alias
                        )
                        if any(
                            _name_contains_requested_tokens(candidate_name, requested_name)
                            for candidate_name in candidate_names
                        ):
                            matches.append(entity)
                    unique_matches = {entity.id: entity for entity in matches}
                    if len(unique_matches) == 1:
                        resolved[requested_name] = next(iter(unique_matches.values()))
            for entity in {id(entity): entity for entity in resolved.values()}.values():
                db.expunge(entity)
            return resolved

    async def list_memories(
        self,
        *,
        kind: MemoryKind | str | None = None,
        limit: int = 20,
        status: MemoryStatus | str = MemoryStatus.active,
        for_model_context: bool = False,
    ) -> list[Memory]:
        normalized_status = _coerce_enum(status, MemoryStatus)
        async with get_session() as db:
            stmt = (
                select(Memory)
                .where(Memory.status == normalized_status)
                .order_by(col(Memory.importance).desc(), col(Memory.created_at).desc())
                .limit(limit)
            )
            stmt = stmt.where(_canonical_memory_without_tombstone_clause())
            if for_model_context:
                stmt = stmt.where(_ordinary_model_memory_clause())
            if kind:
                stmt = stmt.where(Memory.kind == _coerce_enum(kind, MemoryKind))
            result = await db.execute(stmt)
            memories = [
                memory
                for memory in result.scalars().all()
                if not (
                    _resolve_canonical_memory_deletion_marker(memory) is not None
                )
            ]
            for memory in memories:
                db.expunge(memory)
            return list(memories)

    async def get_memory(
        self,
        memory_id: str,
        *,
        include_deleted: bool = False,
    ) -> Memory | None:
        normalized_memory_id = str(memory_id or "").strip()
        if not normalized_memory_id:
            return None
        async with get_session() as db:
            stmt = select(Memory).where(Memory.id == normalized_memory_id)
            if not include_deleted:
                stmt = stmt.where(_canonical_memory_without_tombstone_clause())
            memory = (
                await db.execute(stmt)
            ).scalars().first()
            if (
                memory is not None
                and not include_deleted
                and _resolve_canonical_memory_deletion_marker(memory) is not None
            ):
                return None
            if memory is not None:
                db.expunge(memory)
            return memory

    async def list_memory_records(
        self,
        *,
        owner_session_id: str,
        limit: int = _MEMORY_RECORD_PAGE_DEFAULT,
        cursor: str | None = None,
        query: str | None = None,
        kind: MemoryKind | str | None = None,
        status: MemoryStatus | str = MemoryStatus.active,
        recovered_read_scopes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Return an authenticated owner's metadata-first memory page.

        This read path is intentionally separate from ``list_memories``.  It
        binds the owner in SQL before search/count/pagination, applies the
        canonical tombstone predicate, and only then builds the browser-safe
        projection.  It never invokes embeddings, providers, or audit writes.
        """

        if int(limit) < 1 or int(limit) > _MEMORY_RECORD_PAGE_MAX:
            raise ValueError("limit must be between 1 and 50")
        normalized_limit = int(limit)
        decoded_cursor = _decode_memory_record_cursor(cursor)
        normalized_query = None if query is None or not str(query).strip() else str(query)
        # Build once up front so invalid owner/status/kind/query values fail
        # before opening a database session.
        scope_statement = _memory_record_scope_statement(
            owner_session_id=owner_session_id,
            query=normalized_query,
            kind=kind,
            status=status,
            recovered_read_scopes=recovered_read_scopes,
        )

        async with get_session() as db:
            count_scope = scope_statement.with_only_columns(
                Memory.id,
                maintain_column_froms=True,
            )
            count_statement = select(func.count()).select_from(
                count_scope.order_by(None).subquery()
            )
            total_count = int((await db.execute(count_statement)).scalar_one() or 0)

            visible_rows: list[Memory] = []
            scan_cursor = decoded_cursor
            last_scanned_cursor = decoded_cursor
            scan_batches = 0
            batch_was_full = False
            while (
                len(visible_rows) <= normalized_limit
                and scan_batches < _MEMORY_RECORD_SCAN_MAX_BATCHES
            ):
                scan_batches += 1
                page_statement = _memory_record_scope_statement(
                    owner_session_id=owner_session_id,
                    query=normalized_query,
                    kind=kind,
                    status=status,
                    cursor=scan_cursor,
                    recovered_read_scopes=recovered_read_scopes,
                ).options(
                    defer(cast(Any, Memory.content)),
                    defer(cast(Any, Memory.summary)),
                ).order_by(col(Memory.updated_at).desc(), col(Memory.id).desc()).limit(
                    normalized_limit + 1
                )
                rows = (await db.execute(page_statement)).scalars().all()
                if not rows:
                    batch_was_full = False
                    break
                last_scanned: tuple[datetime, str] | None = None
                for memory in rows:
                    last_scanned = (
                        _normalize_utc_timestamp(memory.updated_at) or datetime.min.replace(tzinfo=timezone.utc),
                        memory.id,
                    )
                    last_scanned_cursor = last_scanned
                    if _resolve_canonical_memory_deletion_marker(memory, check_text=False) is not None:
                        continue
                    visible_rows.append(memory)
                    if len(visible_rows) > normalized_limit:
                        break
                batch_was_full = len(rows) >= normalized_limit + 1
                if len(visible_rows) > normalized_limit or len(rows) < normalized_limit + 1:
                    break
                if last_scanned is None or last_scanned == scan_cursor:
                    break
                scan_cursor = last_scanned

            scan_truncated = bool(
                scan_batches >= _MEMORY_RECORD_SCAN_MAX_BATCHES
                and len(visible_rows) <= normalized_limit
                and batch_was_full
            )
            has_next = len(visible_rows) > normalized_limit or scan_truncated
            page_rows = visible_rows[:normalized_limit]
            source_by_memory: dict[str, list[MemorySource]] = {}
            truncated_memory_ids = set()
            if page_rows:
                for source_owner in {str(memory.source_session_id) for memory in page_rows}:
                    sources, truncated = await _load_memory_record_sources(
                        db, memory_ids=[memory.id for memory in page_rows if memory.source_session_id == source_owner],
                        owner_session_id=source_owner,
                    )
                    source_by_memory.update(sources)
                    truncated_memory_ids.update(truncated)
            summary_previews = await _load_memory_record_previews(
                db,
                memory_ids=[memory.id for memory in page_rows],
                field="summary",
                max_length=_MEMORY_RECORD_SUMMARY_MAX,
            )
            records = [
                await _memory_record_projection(
                    db,
                    memory,
                    owner_session_id=str(memory.source_session_id).strip(),
                    sources=source_by_memory.get(memory.id, []),
                    sources_truncated=memory.id in truncated_memory_ids,
                    summary_preview=summary_previews.get(memory.id, (None, False)),
                    detail=False,
                )
                for memory in page_rows
            ]
            if recovered_read_scopes:
                from src.auth.ownership import RECOVERED_FIELDS
                for record in records:
                    if record["id"] in recovered_read_scopes:
                        record.update(RECOVERED_FIELDS)
            next_cursor = None
            if has_next and page_rows:
                if scan_truncated and last_scanned_cursor is not None:
                    next_cursor = _encode_memory_record_cursor(*last_scanned_cursor)
                else:
                    last = page_rows[-1]
                    next_cursor = _encode_memory_record_cursor(last.updated_at, last.id)
            confirmation_times = [
                ts
                for memory in page_rows
                if (ts := _normalize_utc_timestamp(memory.last_confirmed_at)) is not None
            ]
            last_confirmed_at = max(confirmation_times) if confirmation_times else None
            return {
                "records": records,
                "next_cursor": next_cursor,
                "total_count": total_count,
                "scan_truncated": scan_truncated,
                # This is the latest confirmation timestamp represented by the
                # returned page, never the wall-clock time of the read.
                "last_confirmed_at": _recovery_timestamp(last_confirmed_at),
            }

    async def get_memory_record(
        self,
        *,
        owner_session_id: str,
        memory_id: str,
    ) -> dict[str, Any] | None:
        """Return one owner-scoped detail record or ``None`` without a hint."""

        normalized_id = str(memory_id or "").strip()
        normalized_owner = str(owner_session_id or "").strip()
        if not normalized_id or not normalized_owner:
            return None
        statement = _memory_record_scope_statement(
            owner_session_id=normalized_owner,
            status=None,
        ).options(
            defer(cast(Any, Memory.content)),
            defer(cast(Any, Memory.summary)),
        ).where(
            Memory.id == normalized_id
        )
        async with get_session() as db:
            memory = (await db.execute(statement)).scalars().first()
            if memory is None or _resolve_canonical_memory_deletion_marker(memory, check_text=False) is not None:
                return None
            source_by_memory, truncated_memory_ids = await _load_memory_record_sources(
                db,
                memory_ids=[memory.id],
                owner_session_id=normalized_owner,
            )
            summary_previews = await _load_memory_record_previews(
                db,
                memory_ids=[memory.id],
                field="summary",
                max_length=_MEMORY_RECORD_SUMMARY_MAX,
            )
            content_previews = await _load_memory_record_previews(
                db,
                memory_ids=[memory.id],
                field="content",
                max_length=_MEMORY_RECORD_CONTENT_MAX,
            )
            source_previews = await _load_memory_record_source_previews(
                db,
                source_ids=[source.id for source in source_by_memory.get(memory.id, [])],
                owner_session_id=normalized_owner,
            )
            return await _memory_record_projection(
                db,
                memory,
                owner_session_id=normalized_owner,
                sources=source_by_memory.get(memory.id, []),
                sources_truncated=memory.id in truncated_memory_ids,
                summary_preview=summary_previews.get(memory.id, (None, False)),
                content_preview=content_previews.get(memory.id, (None, False)),
                source_previews=source_previews,
                detail=True,
            )

    async def get_memory_tombstone(self, memory_id: str) -> MemoryTombstone | None:
        """Read the local canonical deletion authority for one memory."""

        normalized_memory_id = str(memory_id or "").strip()
        if not normalized_memory_id:
            return None
        async with get_session() as db:
            tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(
                        MemoryTombstone.memory_id == normalized_memory_id
                    )
                )
            ).scalars().first()
            if tombstone is not None:
                db.expunge(tombstone)
            return tombstone

    async def get_memory_tombstone_revision(self, *, owner_session_id: str | None = None) -> str:
        """Read a content-free revision of the canonical tombstone ledger.

        Recovery callers must provide their authenticated owner.  The optional
        unscoped form remains for internal global snapshot/index maintenance.
        """

        async with get_session() as db:
            return await _memory_tombstone_revision(db, owner_session_id=owner_session_id)

    async def list_memories_for_reindex(self, *, limit: int = 10_000) -> list[Memory]:
        """Return active canonical rows safe for a local deterministic reindex.

        Reconciliation runs first, so a stale active row from restore is
        redacted before it can be admitted to a derived index.
        """

        bounded_limit = min(max(int(limit), 1), 10_000)
        async with self._canonical_memory_lock:
            reconciliation = await self.reconcile_memory_tombstones(_acquire_lock=False)
            if reconciliation.get("status") != "ready":
                return []
            async with get_session() as db:
                result = await db.execute(
                    select(Memory)
                    .outerjoin(MemoryTombstone, col(MemoryTombstone.memory_id) == col(Memory.id))
                    .where(Memory.status == MemoryStatus.active)
                    .where(_ordinary_model_memory_clause())
                    .where(col(MemoryTombstone.id).is_(None))
                    .order_by(col(Memory.updated_at).asc(), col(Memory.id).asc())
                    .limit(bounded_limit)
                )
                memories = result.scalars().all()
                memories = [
                    memory
                    for memory in memories
                    if _resolve_canonical_memory_deletion_marker(memory) is None
                ]
                for memory in memories:
                    db.expunge(memory)
                return list(memories)

    async def list_memories_for_scope(
        self,
        *,
        kind: MemoryKind | str,
        scope: dict[str, Any],
        limit: int = 20,
        status: MemoryStatus | str = MemoryStatus.active,
        exact_scope_keys: tuple[str, ...] = (),
    ) -> list[Memory]:
        normalized_kind = _coerce_enum(kind, MemoryKind)
        normalized_status = _coerce_enum(status, MemoryStatus)
        normalized_scope = {
            str(key): value
            for key, value in (scope or {}).items()
            if str(key).strip() and value is not None
        }
        if not normalized_scope:
            raise ValueError("scope must contain at least one key")
        normalized_scope_key = self._scoped_memory_key(
            kind=normalized_kind,
            scope=normalized_scope,
        )
        normalized_exact_scope_keys = tuple(
            dict.fromkeys(str(key).strip() for key in exact_scope_keys if str(key).strip())
        )

        def _matches_exact_scope_keys(metadata: dict[str, Any]) -> bool:
            if not normalized_exact_scope_keys:
                return True
            return all(
                (
                    metadata.get(key) == normalized_scope[key]
                    if key in normalized_scope
                    else metadata.get(key) is None
                )
                for key in normalized_exact_scope_keys
            )

        matches: list[Memory] = []
        async with get_session() as db:
            exact_stmt = (
                select(Memory)
                .where(Memory.kind == normalized_kind)
                .where(Memory.status == normalized_status)
                .where(Memory.scope_key == normalized_scope_key)
                .order_by(
                    col(Memory.importance).desc(),
                    col(Memory.last_confirmed_at).desc(),
                    col(Memory.created_at).desc(),
                )
                .limit(limit)
            )
            exact_stmt = exact_stmt.where(_canonical_memory_without_tombstone_clause(), _ordinary_model_memory_clause())
            exact_result = await db.execute(exact_stmt)
            for memory in exact_result.scalars().all():
                if _resolve_canonical_memory_deletion_marker(memory) is not None:
                    continue
                try:
                    metadata = json.loads(memory.metadata_json or "{}")
                except json.JSONDecodeError:
                    continue
                if not isinstance(metadata, dict):
                    continue
                if not _matches_exact_scope_keys(metadata):
                    continue
                db.expunge(memory)
                matches.append(memory)
            if matches:
                return matches

            legacy_stmt = (
                select(Memory)
                .where(Memory.kind == normalized_kind)
                .where(Memory.status == normalized_status)
                .where(func.json_valid(Memory.metadata_json) == 1)
                .where(func.json_type(Memory.metadata_json, "$") == "object")
                .order_by(
                    col(Memory.importance).desc(),
                    col(Memory.last_confirmed_at).desc(),
                    col(Memory.created_at).desc(),
                )
                .limit(limit)
            )
            legacy_stmt = legacy_stmt.where(_canonical_memory_without_tombstone_clause(), _ordinary_model_memory_clause())
            for key, value in normalized_scope.items():
                legacy_stmt = legacy_stmt.where(
                    func.json_extract(Memory.metadata_json, _sqlite_json_object_path(key)) == value
                )
            result = await db.execute(legacy_stmt)
            for memory in result.scalars().all():
                if _resolve_canonical_memory_deletion_marker(memory) is not None:
                    continue
                try:
                    metadata = json.loads(memory.metadata_json or "{}")
                except json.JSONDecodeError:
                    continue
                if not isinstance(metadata, dict):
                    continue
                if not all(metadata.get(key) == value for key, value in normalized_scope.items()):
                    continue
                if not _matches_exact_scope_keys(metadata):
                    continue
                db.expunge(memory)
                matches.append(memory)
        return matches

    async def list_memories_for_entities(
        self,
        *,
        subject_entity_ids: tuple[str, ...] = (),
        project_entity_ids: tuple[str, ...] = (),
        kinds: tuple[MemoryKind | str, ...] = (),
        limit: int = 20,
        status: MemoryStatus | str = MemoryStatus.active,
        for_model_context: bool = False,
    ) -> list[Memory]:
        normalized_status = _coerce_enum(status, MemoryStatus)
        normalized_subject_ids = tuple(
            dict.fromkeys(entity_id.strip() for entity_id in subject_entity_ids if entity_id.strip())
        )
        normalized_project_ids = tuple(
            dict.fromkeys(entity_id.strip() for entity_id in project_entity_ids if entity_id.strip())
        )
        normalized_kinds = tuple(
            dict.fromkeys(_coerce_enum(kind, MemoryKind) for kind in kinds)
        )
        if not normalized_subject_ids and not normalized_project_ids:
            return []
        async with get_session() as db:
            stmt = (
                select(Memory)
                .where(Memory.status == normalized_status)
                .order_by(
                    col(Memory.importance).desc(),
                    col(Memory.last_confirmed_at).desc(),
                    col(Memory.created_at).desc(),
                )
                .limit(limit)
            )
            stmt = stmt.where(_canonical_memory_without_tombstone_clause())
            if for_model_context:
                stmt = stmt.where(_ordinary_model_memory_clause())
            filters = []
            if normalized_subject_ids:
                filters.append(col(Memory.subject_entity_id).in_(normalized_subject_ids))
            if normalized_project_ids:
                filters.append(col(Memory.project_entity_id).in_(normalized_project_ids))
            stmt = stmt.where(or_(*filters))
            if normalized_kinds:
                stmt = stmt.where(col(Memory.kind).in_(normalized_kinds))
            result = await db.execute(stmt)
            memories = [
                memory
                for memory in result.scalars().all()
                if _resolve_canonical_memory_deletion_marker(memory) is None
            ]
            for memory in memories:
                db.expunge(memory)
            return list(memories)

    async def list_memories_by_kinds(
        self,
        *,
        kinds: tuple[MemoryKind | str, ...],
        limit_per_kind: int = 3,
        status: MemoryStatus | str = MemoryStatus.active,
        for_model_context: bool = False,
    ) -> dict[str, list[Memory]]:
        normalized_status = _coerce_enum(status, MemoryStatus)
        normalized_kinds = tuple(dict.fromkeys(_coerce_enum(kind, MemoryKind) for kind in kinds))
        if not normalized_kinds:
            return {}

        async with get_session() as db:
            stmt = (
                select(Memory)
                .where(Memory.status == normalized_status)
                .where(col(Memory.kind).in_(normalized_kinds))
                .order_by(
                    col(Memory.importance).desc(),
                    col(Memory.last_confirmed_at).desc(),
                    col(Memory.created_at).desc(),
                )
            )
            stmt = stmt.where(_canonical_memory_without_tombstone_clause())
            if for_model_context:
                stmt = stmt.where(_ordinary_model_memory_clause())
            result = await db.execute(stmt)
            grouped: dict[str, list[Memory]] = {kind.value: [] for kind in normalized_kinds}
            for memory in result.scalars().all():
                if _resolve_canonical_memory_deletion_marker(memory) is not None:
                    continue
                bucket = grouped.setdefault(memory.kind.value, [])
                if len(bucket) >= limit_per_kind:
                    continue
                db.expunge(memory)
                bucket.append(memory)
            return {key: value for key, value in grouped.items() if value}

    async def list_episodes(
        self,
        *,
        session_id: str | None = None,
        episode_types: tuple[MemoryEpisodeType | str, ...] = (),
        subject_entity_ids: tuple[str, ...] = (),
        project_entity_ids: tuple[str, ...] = (),
        limit: int = 20,
    ) -> list[MemoryEpisode]:
        normalized_episode_types = tuple(
            dict.fromkeys(_coerce_enum(item, MemoryEpisodeType) for item in episode_types)
        )
        normalized_subject_ids = tuple(
            dict.fromkeys(entity_id.strip() for entity_id in subject_entity_ids if entity_id.strip())
        )
        normalized_project_ids = tuple(
            dict.fromkeys(entity_id.strip() for entity_id in project_entity_ids if entity_id.strip())
        )
        async with get_session() as db:
            stmt = (
                select(MemoryEpisode)
                .order_by(
                    col(MemoryEpisode.observed_at).desc(),
                    col(MemoryEpisode.salience).desc(),
                    col(MemoryEpisode.created_at).desc(),
                )
                .limit(limit)
            )
            if session_id is not None:
                stmt = stmt.where(MemoryEpisode.session_id == session_id)
            if normalized_episode_types:
                stmt = stmt.where(col(MemoryEpisode.episode_type).in_(normalized_episode_types))
            entity_filters = []
            if normalized_subject_ids:
                entity_filters.append(col(MemoryEpisode.subject_entity_id).in_(normalized_subject_ids))
            if normalized_project_ids:
                entity_filters.append(col(MemoryEpisode.project_entity_id).in_(normalized_project_ids))
            if entity_filters:
                stmt = stmt.where(or_(*entity_filters))
            result = await db.execute(stmt)
            episodes = result.scalars().all()
            for episode in episodes:
                db.expunge(episode)
            return list(episodes)

    async def coach_report_evidence(
        self, db: AsyncSession, grant: EvidenceReadGrant,
    ) -> SourceEvidence | None:
        """Read only the report receipt's date and canonical goal counts."""
        from src.coach.evidence import EvidenceFact, SourceEvidence, require_evidence_read

        if not await require_evidence_read(db, grant, source="end_of_day_report", owner_domain="seraph.memory.v1"):
            return None
        metadata = case((func.json_valid(MemoryEpisode.metadata_json) == 1, MemoryEpisode.metadata_json), else_="{}")
        row = (await db.execute(select(
            MemoryEpisode.observed_at,
            func.json_extract(metadata, "$.active_goal_count"),
            func.json_extract(metadata, "$.completed_goal_count"),
        ).where(
            MemoryEpisode.episode_type == MemoryEpisodeType.observer,
            MemoryEpisode.source_tool_name == END_OF_DAY_REPORT_SOURCE_TOOL,
            func.json_extract(metadata, "$.kind") == END_OF_DAY_REPORT_KIND,
            func.json_extract(metadata, "$.artifact_schema") == END_OF_DAY_REPORT_SCHEMA,
        ).order_by(col(MemoryEpisode.observed_at).desc(), col(MemoryEpisode.id).desc()).limit(1))).first()
        if row is None:
            return None
        observed, active, completed = row
        report_counts: tuple[tuple[Literal["Active goals", "Completed goals"], Any], ...] = (
            ("Active goals", active),
            ("Completed goals", completed),
        )
        return SourceEvidence(source="end_of_day_report", observed_at=observed, facts=tuple(
            EvidenceFact(label=label, count=count)
            for label, count in report_counts
            if type(count) is int and count >= 0
        ))

    async def list_end_of_day_report_episodes(self, *, limit: int = 30) -> list[MemoryEpisode]:
        """Return stored end-of-day goal report episodes, newest first.

        SQL prefilters on the indexed ``episode_type`` and ``source_tool_name``
        columns.  The report ``kind`` and ``artifact_schema`` live inside the
        JSON ``metadata_json`` text, so they are checked in Python on bounded
        pages.  At most ``END_OF_DAY_REPORT_SCAN_CAP`` candidate rows are read,
        so a store polluted with look-alike rows cannot make this unbounded.
        """

        bounded_limit = max(1, min(int(limit), END_OF_DAY_REPORT_LIST_MAX))
        page_size = max(bounded_limit, 25)
        collected: list[MemoryEpisode] = []
        scanned = 0
        async with get_session() as db:
            while len(collected) < bounded_limit and scanned < END_OF_DAY_REPORT_SCAN_CAP:
                stmt = (
                    select(MemoryEpisode)
                    .where(MemoryEpisode.episode_type == MemoryEpisodeType.observer)
                    .where(MemoryEpisode.source_tool_name == END_OF_DAY_REPORT_SOURCE_TOOL)
                    .order_by(
                        col(MemoryEpisode.observed_at).desc(),
                        col(MemoryEpisode.created_at).desc(),
                        col(MemoryEpisode.id).desc(),
                    )
                    .offset(scanned)
                    .limit(min(page_size, END_OF_DAY_REPORT_SCAN_CAP - scanned))
                )
                page = list((await db.execute(stmt)).scalars().all())
                if not page:
                    break
                scanned += len(page)
                for episode in page:
                    db.expunge(episode)
                    if len(collected) < bounded_limit and is_end_of_day_report_episode(episode):
                        collected.append(episode)
        return collected

    async def get_end_of_day_report_episode(self, episode_id: str) -> MemoryEpisode | None:
        """Return one end-of-day report episode, or ``None`` if it is not one."""

        normalized_id = str(episode_id or "").strip()
        if not normalized_id:
            return None
        async with get_session() as db:
            episode = await db.get(MemoryEpisode, normalized_id)
            if episode is None:
                return None
            db.expunge(episode)
        return episode if is_end_of_day_report_episode(episode) else None

    async def list_edges(
        self,
        *,
        from_memory_id: str | None = None,
        to_memory_id: str | None = None,
        edge_type: MemoryEdgeType | str | None = None,
    ) -> list[MemoryEdge]:
        async with get_session() as db:
            # Tombstones are canonical authority.  Keep both endpoint
            # predicates in the same read transaction so a stale edge never
            # becomes context merely because its row survived deletion.
            stmt = (
                select(MemoryEdge)
                .where(
                    ~exists().where(
                        col(MemoryTombstone.memory_id) == col(MemoryEdge.from_memory_id)
                    ),
                    ~exists().where(
                        col(MemoryTombstone.memory_id) == col(MemoryEdge.to_memory_id)
                    ),
                )
                .order_by(col(MemoryEdge.created_at).asc())
            )
            if from_memory_id is not None:
                stmt = stmt.where(
                    MemoryEdge.from_memory_id == str(from_memory_id).strip()
                )
            if to_memory_id is not None:
                stmt = stmt.where(
                    MemoryEdge.to_memory_id == str(to_memory_id).strip()
                )
            if edge_type is not None:
                stmt = stmt.where(MemoryEdge.edge_type == _coerce_enum(edge_type, MemoryEdgeType))
            result = await db.execute(stmt)
            edges = result.scalars().all()
            endpoint_ids = {
                memory_id
                for edge in edges
                for memory_id in (edge.from_memory_id, edge.to_memory_id)
            }
            if endpoint_ids:
                endpoint_result = await db.execute(
                    select(Memory).where(col(Memory.id).in_(endpoint_ids))
                )
                canonical_endpoint_ids = {
                    memory.id
                    for memory in endpoint_result.scalars().all()
                    if _resolve_canonical_memory_deletion_marker(memory) is None
                }
                edges = [
                    edge
                    for edge in edges
                    if edge.from_memory_id in canonical_endpoint_ids
                    and edge.to_memory_id in canonical_endpoint_ids
                ]
            for edge in edges:
                db.expunge(edge)
            return list(edges)

    async def get_snapshot(self, kind: MemorySnapshotKind | str = MemorySnapshotKind.bounded_guardian_context) -> MemorySnapshot | None:
        normalized_kind = _coerce_enum(kind, MemorySnapshotKind)
        reconciliation = await self.reconcile_memory_tombstones()
        if reconciliation.get("status") != "ready":
            return None
        async with get_session() as db:
            # A deferred snapshot keeps the revision and the row consistent
            # without the writer lock (#1074). A stale row is reported as
            # absent; the next save_snapshot replaces it under the lock, and
            # only this method reads snapshots, so it is never served.
            await db.execute(text("BEGIN"))
            current_revision = await _memory_tombstone_revision(db)
            result = await db.execute(
                select(MemorySnapshot).where(MemorySnapshot.kind == normalized_kind)
            )
            snapshot = result.scalars().first()
            if snapshot is not None:
                snapshot_revision = snapshot.canonical_tombstone_revision
                if (
                    snapshot_revision != current_revision
                    and not (
                        snapshot_revision is None
                        and current_revision == _EMPTY_TOMBSTONE_REVISION
                    )
                ):
                    return None
            if snapshot is not None:
                db.expunge(snapshot)
            return snapshot

