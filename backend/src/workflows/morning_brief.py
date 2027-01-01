"""Deterministic zero-inference Morning Sovereign Brief (#1835).

Assembles an owner-scoped morning overview from existing local Seraph owners
with zero model inference by default (``allow_model_inference=False``):
* Active goals (strictly owner-scoped)
* WorkBoard items (strictly owner-scoped)
* Recent owner-scoped Entity Wiki fact updates (workspace-global ``Memory``
  rows without an owner column are strictly omitted)
* Connector deltas (strictly local DB readback filtered by ``since`` — zero
  external provider calls or subprocesses)
* Research radar findings (strictly owner-tagged persisted dossiers & inbox
  captures; untagged and foreign entries are omitted)

An optional synthesis hook may run ONLY when BOTH ``allow_model_inference=True``
AND ``synthesis_consent_granted=True`` AND the shared admission broker reports
ready (zero cross-provider fallback).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
import hashlib
import inspect
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select as sa_select
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, select

from config.settings import settings
from src.db import engine as db_engine
from src.db.fact_models import MemoryFact
from src.db.models import (
    GitHubActivityItem,
    GitHubActivitySource,
    Goal,
    GoalStatus,
    MemoryEntity,
    WorkBoardStatus,
    WorkBoardTask,
)
from src.model_fabric.remote_inference_admission import get_remote_inference_admission_broker
from src.security.trust_contract import TrustPrincipal
from src.utils.clock import get_clock
from src.workflows.proactive_research import (
    InboxCaptureStore,
    ProactiveResearchError,
    list_persisted_dossiers,
    redact_capture_text,
)
from src.workflows.research_source_collectors import (
    ResearchSourceStatus,
    _read_google_connector_bindings,
    _read_native_sdk_connector_evidence,
)

_MAX_ITEM_TEXT = 240
_DEFAULT_LOOKBACK_HOURS = 24
_DEFAULT_LIMIT_PER_SECTION = 10


class BriefSourceStatus(StrEnum):
    """Honest per-section and overall source status for a Morning Sovereign Brief."""

    OK = "ok"
    EMPTY = "empty"
    UNCONFIGURED = "unconfigured"
    CONSENT_REQUIRED = "consent_required"
    DISCONNECTED = "disconnected"
    DEGRADED = "degraded"


class BriefSectionKind(StrEnum):
    """Closed set of Morning Sovereign Brief section kinds."""

    ACTIVE_GOALS = "active_goals"
    WORK_BOARD = "work_board"
    MEMORY_UPDATES = "memory_updates"
    CONNECTOR_DELTAS = "connector_deltas"
    RESEARCH_RADAR = "research_radar"


class MorningBriefSynthesisStatus(StrEnum):
    """Outcome state for the optional admitted synthesis step."""

    DISABLED = "disabled"
    SKIPPED_NO_CONSENT = "skipped_no_consent"
    SKIPPED_UNAVAILABLE = "skipped_unavailable"
    SKIPPED_EMPTY = "skipped_empty"
    SYNTHESIZED = "synthesized"
    DEGRADED = "degraded"


class MorningBriefItem(BaseModel):
    """One bounded, redacted line item inside a Morning Sovereign Brief section."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=256)
    title: str = Field(min_length=1, max_length=_MAX_ITEM_TEXT)
    summary: str = Field(default="", max_length=_MAX_ITEM_TEXT)
    source: str = Field(min_length=1, max_length=64)
    status: str = Field(default="", max_length=64)
    url: str | None = Field(default=None, max_length=1024)
    updated_at: str | None = None


class MorningBriefSection(BaseModel):
    """Structured section of the Morning Sovereign Brief with honest status."""

    model_config = ConfigDict(extra="forbid")

    kind: BriefSectionKind
    title: str = Field(min_length=1, max_length=120)
    status: BriefSourceStatus
    item_count: int = Field(ge=0)
    items: list[MorningBriefItem] = Field(default_factory=list)
    detail: str = Field(default="", max_length=500)
    degraded: bool = False


class MorningBriefSynthesis(BaseModel):
    """Explicit receipt describing whether optional synthesis ran."""

    model_config = ConfigDict(extra="forbid")

    status: MorningBriefSynthesisStatus
    model_inference_called: bool = False
    text: str | None = None
    route_id: str | None = None
    detail: str = Field(default="", max_length=500)


class MorningBrief(BaseModel):
    """Deterministic Morning Sovereign Brief with honest source & inference truth."""

    model_config = ConfigDict(extra="forbid")

    brief_id: str = Field(min_length=1, max_length=128)
    brief_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    owner_principal_id: str = Field(min_length=1, max_length=256)
    generated_at: str
    allow_model_inference: bool = False
    model_inference_invoked: bool = False
    overall_status: BriefSourceStatus
    headline: str = Field(min_length=1, max_length=320)
    degraded_sources: list[str] = Field(default_factory=list)
    sections: list[MorningBriefSection] = Field(default_factory=list)
    synthesis: MorningBriefSynthesis
    markdown: str


MorningBriefSynthesizer = Callable[
    [Sequence[MorningBriefSection], str],
    tuple[str, str | None] | Awaitable[tuple[str, str | None]],
]


def _truncate_safe(value: Any, limit: int = _MAX_ITEM_TEXT) -> str:
    cleaned, _ = redact_capture_text(str(value or ""))
    collapsed = " ".join(cleaned.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(1, limit - 3)].rstrip() + "..."


def _sanitize_brief_url(raw_url: Any) -> str | None:
    """Allow only credential-free http/https URLs; strip userinfo, query, and fragment."""
    if not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    hostname = parsed.hostname.lower()
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{host_display}:{port}"
    else:
        netloc = host_display
    return urlunsplit((scheme, netloc, parsed.path or "/", "", ""))[:1024]


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return aware.astimezone(timezone.utc).isoformat()


def _parse_aware_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _validate_brief_date(brief_date: str | None, now: datetime) -> str:
    if brief_date is None:
        return now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    cleaned = brief_date.strip()
    date.fromisoformat(cleaned)
    return cleaned


async def _collect_active_goals(principal_id: str, limit: int) -> MorningBriefSection:
    try:
        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(Goal)
                    .where(
                        col(Goal.status) == GoalStatus.active.value,
                        col(Goal.owner_principal_id) == principal_id,
                    )
                    .order_by(col(Goal.updated_at).desc(), col(Goal.id).asc())
                    .limit(limit)
                )
            ).scalars().all()
    except (SQLAlchemyError, OSError, RuntimeError, ValueError):
        return MorningBriefSection(
            kind=BriefSectionKind.ACTIVE_GOALS,
            title="Active Goals",
            status=BriefSourceStatus.DEGRADED,
            item_count=0,
            items=[],
            detail="Active goals could not be read.",
            degraded=True,
        )

    items = [
        MorningBriefItem(
            id=str(row.id),
            title=_truncate_safe(row.title) or "Untitled goal",
            summary=_truncate_safe(row.description or ""),
            source="goals",
            status=str(getattr(row.status, "value", row.status)),
            updated_at=_iso_utc(row.updated_at),
        )
        for row in rows
    ]
    if not items:
        return MorningBriefSection(
            kind=BriefSectionKind.ACTIVE_GOALS,
            title="Active Goals",
            status=BriefSourceStatus.EMPTY,
            item_count=0,
            items=[],
            detail="No active goals for this operator.",
        )
    return MorningBriefSection(
        kind=BriefSectionKind.ACTIVE_GOALS,
        title="Active Goals",
        status=BriefSourceStatus.OK,
        item_count=len(items),
        items=items,
        detail=f"{len(items)} active goal(s).",
    )


async def _collect_work_board_items(principal_id: str, limit: int) -> MorningBriefSection:
    try:
        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(WorkBoardTask)
                    .where(
                        col(WorkBoardTask.owner_principal_id) == principal_id,
                        col(WorkBoardTask.status).notin_((WorkBoardStatus.done, WorkBoardStatus.archived)),
                    )
                    .order_by(col(WorkBoardTask.priority).asc(), col(WorkBoardTask.creation_sequence).asc())
                    .limit(limit)
                )
            ).scalars().all()
    except (SQLAlchemyError, OSError, RuntimeError, ValueError):
        return MorningBriefSection(
            kind=BriefSectionKind.WORK_BOARD,
            title="Work Board",
            status=BriefSourceStatus.DEGRADED,
            item_count=0,
            items=[],
            detail="Work board items could not be read.",
            degraded=True,
        )

    items = [
        MorningBriefItem(
            id=str(row.task_id),
            title=_truncate_safe(row.title) or f"Task {row.task_id}",
            summary=_truncate_safe(row.body or ""),
            source="work_board",
            status=str(getattr(row.status, "value", row.status)),
            updated_at=_iso_utc(row.updated_at) if hasattr(row, "updated_at") else None,
        )
        for row in rows
    ]
    if not items:
        return MorningBriefSection(
            kind=BriefSectionKind.WORK_BOARD,
            title="Work Board",
            status=BriefSourceStatus.EMPTY,
            item_count=0,
            items=[],
            detail="No open work board items.",
        )
    return MorningBriefSection(
        kind=BriefSectionKind.WORK_BOARD,
        title="Work Board",
        status=BriefSourceStatus.OK,
        item_count=len(items),
        items=items,
        detail=f"{len(items)} open work board item(s).",
    )


async def _collect_memory_updates(
    *,
    owner_identity_id: str | None,
    since: datetime,
    limit: int,
) -> MorningBriefSection:
    """Collect strictly owner-scoped Entity Wiki facts.

    Workspace-global ``Memory`` rows carry no owner column and are strictly
    omitted to prevent cross-owner leakage.
    """
    if not owner_identity_id:
        return MorningBriefSection(
            kind=BriefSectionKind.MEMORY_UPDATES,
            title="Memory & Entity Updates",
            status=BriefSourceStatus.UNCONFIGURED,
            item_count=0,
            items=[],
            detail="No enrolled operator identity bound; unscoped_memory_omitted.",
        )

    items: list[MorningBriefItem] = []
    try:
        async with db_engine.get_session() as db:
            fact_rows = (
                await db.execute(
                    sa_select(
                        col(MemoryFact.fact_id),
                        col(MemoryEntity.canonical_name),
                        col(MemoryFact.predicate),
                        col(MemoryFact.value_text),
                        col(MemoryFact.updated_at),
                    )
                    .join(MemoryEntity, col(MemoryFact.entity_id) == col(MemoryEntity.id))
                    .where(
                        col(MemoryFact.owner_identity_id) == owner_identity_id,
                        col(MemoryFact.status) == "active",
                        col(MemoryFact.updated_at) >= since,
                    )
                    .order_by(col(MemoryFact.updated_at).desc(), col(MemoryFact.fact_id).asc())
                    .limit(limit)
                )
            ).all()
            for fact_id, entity_name, predicate, value_text, updated_at in fact_rows:
                items.append(
                    MorningBriefItem(
                        id=f"fact:{fact_id}",
                        title=_truncate_safe(f"{entity_name} — {predicate}"),
                        summary=_truncate_safe(value_text),
                        source="entity_wiki",
                        status="active",
                        updated_at=_iso_utc(updated_at),
                    )
                )
    except (SQLAlchemyError, OSError, RuntimeError, ValueError):
        return MorningBriefSection(
            kind=BriefSectionKind.MEMORY_UPDATES,
            title="Memory & Entity Updates",
            status=BriefSourceStatus.DEGRADED,
            item_count=0,
            items=[],
            detail="Owner-scoped entity wiki updates could not be read; unscoped_memory_omitted.",
            degraded=True,
        )

    if not items:
        return MorningBriefSection(
            kind=BriefSectionKind.MEMORY_UPDATES,
            title="Memory & Entity Updates",
            status=BriefSourceStatus.EMPTY,
            item_count=0,
            items=[],
            detail="No recent owner-scoped entity updates in window (unscoped_memory_omitted).",
        )
    return MorningBriefSection(
        kind=BriefSectionKind.MEMORY_UPDATES,
        title="Memory & Entity Updates",
        status=BriefSourceStatus.OK,
        item_count=len(items),
        items=items,
        detail=f"{len(items)} recent owner-scoped entity update(s) (unscoped_memory_omitted).",
    )


async def _read_github_db_deltas(
    *,
    owner_identity_id: str | None,
    since: datetime,
    limit: int,
) -> tuple[ResearchSourceStatus, list[dict[str, Any]], str]:
    """Read persisted GitHubActivityItem rows directly (zero subprocess, zero network)."""
    if not owner_identity_id:
        return ResearchSourceStatus.UNCONFIGURED, [], "github:identity_unbound"
    async with db_engine.get_session() as db:
        source = (
            await db.execute(
                select(GitHubActivitySource)
                .where(col(GitHubActivitySource.owner_identity_id) == owner_identity_id)
                .limit(1)
            )
        ).scalars().first()
        if source is None:
            return ResearchSourceStatus.UNCONFIGURED, [], "github:not_connected"
        if source.state != "active" or source.revoked_at is not None:
            return ResearchSourceStatus.DEGRADED, [], f"github:{source.state}"
        rows = (
            await db.execute(
                select(GitHubActivityItem)
                .where(
                    col(GitHubActivityItem.owner_identity_id) == owner_identity_id,
                    col(GitHubActivityItem.occurred_at) >= since,
                )
                .order_by(col(GitHubActivityItem.occurred_at).desc(), col(GitHubActivityItem.id).asc())
                .limit(limit)
            )
        ).scalars().all()
    items = [
        {
            "id": str(row.id),
            "title": f"[{row.kind}] {row.repository}: {row.title}",
            "url": row.html_url,
            "occurred_at": _iso_utc(row.occurred_at),
            "connector": "github",
            "status": row.kind,
        }
        for row in rows
    ]
    status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
    return status, items, f"github:{len(items)}_item(s)"


def _classify_connector_detail(status: ResearchSourceStatus, detail: str) -> BriefSourceStatus:
    lowered = detail.lower()
    if status is ResearchSourceStatus.COLLECTED:
        return BriefSourceStatus.OK
    if status is ResearchSourceStatus.EMPTY:
        return BriefSourceStatus.EMPTY
    if "consent" in lowered:
        return BriefSourceStatus.CONSENT_REQUIRED
    if status is ResearchSourceStatus.DEGRADED:
        if any(token in lowered for token in ("stopped", "revoked", "disconnected")):
            return BriefSourceStatus.DISCONNECTED
        return BriefSourceStatus.DEGRADED
    if status is ResearchSourceStatus.BLOCKED:
        return BriefSourceStatus.CONSENT_REQUIRED
    return BriefSourceStatus.UNCONFIGURED


def _extract_entry_timestamp(entry: dict[str, Any]) -> datetime | None:
    for key in ("occurred_at", "received_at", "fetched_at", "created_at"):
        raw = entry.get(key)
        parsed = _parse_aware_utc(raw)
        if parsed is not None:
            return parsed
    return None


async def _collect_connector_deltas(
    *,
    principal: TrustPrincipal,
    owner_identity_id: str | None,
    since: datetime,
    limit: int,
) -> MorningBriefSection:
    since_utc = since.astimezone(timezone.utc) if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
    items: list[MorningBriefItem] = []
    source_states: list[BriefSourceStatus] = []
    notes: list[str] = []

    readers: tuple[tuple[str, Any], ...] = (
        ("github", lambda: _read_github_db_deltas(owner_identity_id=owner_identity_id, since=since_utc, limit=limit)),
        ("gmail", lambda: _read_google_connector_bindings("gmail", principal, limit)),
        ("calendar", lambda: _read_google_connector_bindings("calendar", principal, limit)),
        ("slack", lambda: _read_native_sdk_connector_evidence("slack", principal, limit)),
        ("m365", lambda: _read_native_sdk_connector_evidence("m365", principal, limit)),
    )

    for connector_name, reader in readers:
        try:
            raw_status, raw_items, detail = await reader()
        except (SQLAlchemyError, OSError, RuntimeError, ValueError):
            source_states.append(BriefSourceStatus.DEGRADED)
            notes.append(f"{connector_name}:unavailable")
            continue

        # Filter non-github connector deltas strictly by `since_utc`; omit undated/older rows.
        if connector_name != "github":
            filtered_items = [
                entry for entry in raw_items
                if (ts := _extract_entry_timestamp(entry)) is not None and ts >= since_utc
            ]
            if raw_status is ResearchSourceStatus.COLLECTED and not filtered_items:
                raw_status = ResearchSourceStatus.EMPTY
                detail = f"{connector_name}:0_item(s)_in_window"
            raw_items = filtered_items

        mapped = _classify_connector_detail(raw_status, detail)
        source_states.append(mapped)
        notes.append(detail)
        remaining = limit - len(items)
        if remaining <= 0:
            continue
        for entry in raw_items[:remaining]:
            entry_id = str(entry.get("id") or f"{connector_name}:{len(items)}")
            entry_ts = _extract_entry_timestamp(entry)
            items.append(
                MorningBriefItem(
                    id=f"{connector_name}:{entry_id}"[:256],
                    title=_truncate_safe(entry.get("title") or entry_id),
                    summary=_truncate_safe(entry.get("summary") or entry.get("capability_id") or ""),
                    source=connector_name,
                    status=str(entry.get("status") or mapped.value)[:64],
                    url=_sanitize_brief_url(entry.get("url")),
                    updated_at=entry_ts.isoformat() if entry_ts is not None else None,
                )
            )

    degraded = any(
        state in {BriefSourceStatus.DEGRADED, BriefSourceStatus.DISCONNECTED}
        for state in source_states
    )
    if items:
        status = BriefSourceStatus.DEGRADED if degraded else BriefSourceStatus.OK
    elif BriefSourceStatus.DEGRADED in source_states:
        status = BriefSourceStatus.DEGRADED
    elif BriefSourceStatus.DISCONNECTED in source_states:
        status = BriefSourceStatus.DISCONNECTED
    elif BriefSourceStatus.CONSENT_REQUIRED in source_states:
        status = BriefSourceStatus.CONSENT_REQUIRED
    elif BriefSourceStatus.EMPTY in source_states:
        status = BriefSourceStatus.EMPTY
    else:
        status = BriefSourceStatus.UNCONFIGURED

    return MorningBriefSection(
        kind=BriefSectionKind.CONNECTOR_DELTAS,
        title="Connector Deltas",
        status=status,
        item_count=len(items),
        items=items,
        detail="; ".join(notes)[:500],
        degraded=degraded,
    )


def _collect_research_radar(
    *,
    workspace_dir: Path,
    owner_principal_id: str,
    limit: int,
) -> MorningBriefSection:
    """Read strictly owner-tagged dossiers & inbox captures (omit untagged/foreign rows)."""
    items: list[MorningBriefItem] = []
    try:
        dossiers = list_persisted_dossiers(
            workspace_dir=workspace_dir,
            limit=min(3, limit),
            owner_principal_id=owner_principal_id,
        )
        for dossier in dossiers:
            items.append(
                MorningBriefItem(
                    id=f"dossier:{dossier.dossier_id}",
                    title=_truncate_safe(dossier.title),
                    summary=_truncate_safe(dossier.push_summary),
                    source="research_dossier",
                    status="persisted",
                    updated_at=dossier.generated_at,
                )
            )
        remaining = limit - len(items)
        if remaining > 0:
            captures, _ = InboxCaptureStore(workspace_dir=workspace_dir).list_captures(
                limit=remaining,
                owner_principal_id=owner_principal_id,
            )
            for cap in captures:
                items.append(
                    MorningBriefItem(
                        id=f"capture:{cap.capture_id}",
                        title=_truncate_safe(cap.title),
                        summary=_truncate_safe(cap.content),
                        source=f"inbox:{cap.source.value}",
                        status="captured",
                        url=_sanitize_brief_url(cap.url),
                        updated_at=cap.captured_at,
                    )
                )
    except (ProactiveResearchError, OSError, ValueError, RuntimeError):
        return MorningBriefSection(
            kind=BriefSectionKind.RESEARCH_RADAR,
            title="Research Radar",
            status=BriefSourceStatus.DEGRADED,
            item_count=0,
            items=[],
            detail="Research dossiers or inbox captures could not be read.",
            degraded=True,
        )

    if not items:
        return MorningBriefSection(
            kind=BriefSectionKind.RESEARCH_RADAR,
            title="Research Radar",
            status=BriefSourceStatus.EMPTY,
            item_count=0,
            items=[],
            detail="No owner-scoped research dossiers or inbox captures yet.",
        )
    return MorningBriefSection(
        kind=BriefSectionKind.RESEARCH_RADAR,
        title="Research Radar",
        status=BriefSourceStatus.OK,
        item_count=len(items),
        items=items,
        detail=f"{len(items)} research radar item(s).",
    )


def _compute_overall_status(sections: Sequence[MorningBriefSection]) -> tuple[BriefSourceStatus, list[str]]:
    degraded_sources = [
        section.kind.value
        for section in sections
        if section.status in {BriefSourceStatus.DEGRADED, BriefSourceStatus.DISCONNECTED}
    ]
    if degraded_sources:
        return BriefSourceStatus.DEGRADED, degraded_sources
    if any(section.status is BriefSourceStatus.OK for section in sections):
        return BriefSourceStatus.OK, degraded_sources
    if any(section.status is BriefSourceStatus.CONSENT_REQUIRED for section in sections):
        return BriefSourceStatus.CONSENT_REQUIRED, degraded_sources
    if all(section.status is BriefSourceStatus.UNCONFIGURED for section in sections):
        return BriefSourceStatus.UNCONFIGURED, degraded_sources
    return BriefSourceStatus.EMPTY, degraded_sources


def _render_markdown(brief: MorningBrief) -> str:
    lines: list[str] = [
        f"# Morning Sovereign Brief ({brief.brief_date})",
        "",
        f"- **Brief ID**: `{brief.brief_id}`",
        f"- **Generated At**: `{brief.generated_at}`",
        f"- **Overall Status**: `{brief.overall_status.value}`",
        f"- **Model Inference Invoked**: `{str(brief.model_inference_invoked).lower()}`",
        "",
        brief.headline,
        "",
    ]
    if brief.degraded_sources:
        lines.append(f"- **Degraded Sources**: {', '.join(brief.degraded_sources)}")
        lines.append("")
    if brief.synthesis.text:
        lines.append("## Synthesis")
        lines.append("")
        lines.append(brief.synthesis.text)
        lines.append("")
    for section in brief.sections:
        lines.append(f"## {section.title} (`{section.status.value}`)")
        lines.append("")
        if section.detail:
            lines.append(f"_{section.detail}_")
            lines.append("")
        for item in section.items:
            safe_url = _sanitize_brief_url(item.url)
            suffix = f" ({safe_url})" if safe_url else ""
            if item.summary:
                lines.append(f"- **{item.title}**: {item.summary}{suffix}")
            else:
                lines.append(f"- **{item.title}**{suffix}")
        if section.items:
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _broker_is_ready(broker_status: Any) -> tuple[bool, str]:
    if not isinstance(broker_status, dict):
        return False, "admission_broker_status_invalid"
    if bool(broker_status.get("degraded")):
        code = str(broker_status.get("degradation_code") or "degraded")
        return False, f"admission_broker_degraded:{code}"
    state = str(broker_status.get("status") or "").strip().lower()
    if state != "ready":
        return False, f"admission_broker_not_ready:{state or 'unknown'}"
    return True, "ready"


async def _run_optional_synthesis(
    *,
    sections: Sequence[MorningBriefSection],
    brief_date: str,
    allow_model_inference: bool,
    synthesis_consent_granted: bool,
    synthesizer: MorningBriefSynthesizer | None,
) -> MorningBriefSynthesis:
    if not allow_model_inference:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.DISABLED,
            model_inference_called=False,
            detail="Deterministic zero-inference brief (default).",
        )
    if not synthesis_consent_granted:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.SKIPPED_NO_CONSENT,
            model_inference_called=False,
            detail="Explicit synthesis consent is required before invoking inference.",
        )
    if not any(section.items for section in sections):
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.SKIPPED_EMPTY,
            model_inference_called=False,
            detail="No source items available to synthesize.",
        )

    # Always verify the shared admission broker health before any synthesis callback runs.
    try:
        broker = get_remote_inference_admission_broker()
        broker_status = await broker.status()
    except Exception as exc:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.SKIPPED_UNAVAILABLE,
            model_inference_called=False,
            detail=f"admission_broker_unavailable:{type(exc).__name__}",
        )
    ready, reason = _broker_is_ready(broker_status)
    if not ready:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.SKIPPED_UNAVAILABLE,
            model_inference_called=False,
            detail=reason,
        )

    if synthesizer is None:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.SKIPPED_UNAVAILABLE,
            model_inference_called=False,
            detail="No admitted synthesis route bound; keeping deterministic brief.",
        )

    try:
        raw_result = synthesizer(sections, brief_date)
        if inspect.isawaitable(raw_result):
            text, route_id = await raw_result
        else:
            text, route_id = raw_result
    except Exception as exc:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.DEGRADED,
            model_inference_called=True,
            detail=f"synthesis_failed:{type(exc).__name__}",
        )
    safe_text = _truncate_safe(text, 2000)
    if not safe_text:
        return MorningBriefSynthesis(
            status=MorningBriefSynthesisStatus.DEGRADED,
            model_inference_called=True,
            route_id=route_id,
            detail="synthesis_empty_output",
        )
    return MorningBriefSynthesis(
        status=MorningBriefSynthesisStatus.SYNTHESIZED,
        model_inference_called=True,
        text=safe_text,
        route_id=route_id,
        detail="Synthesized via admitted boundary.",
    )


async def generate_morning_sovereign_brief(
    *,
    principal: TrustPrincipal,
    owner_identity_id: str | None = None,
    workspace_dir: str | Path | None = None,
    brief_date: str | None = None,
    lookback_hours: int = _DEFAULT_LOOKBACK_HOURS,
    limit_per_section: int = _DEFAULT_LIMIT_PER_SECTION,
    allow_model_inference: bool = False,
    synthesis_consent_granted: bool = False,
    synthesizer: MorningBriefSynthesizer | None = None,
) -> MorningBrief:
    """Assemble an owner-scoped Morning Sovereign Brief deterministically by default."""
    clean_principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    if not clean_principal_id:
        raise ValueError("Authenticated operator principal_id is required")

    now = get_clock().now(timezone.utc)
    effective_date = _validate_brief_date(brief_date, now)
    bounded_lookback = max(1, min(int(lookback_hours), 168))
    bounded_limit = max(1, min(int(limit_per_section), 50))
    since = now - timedelta(hours=bounded_lookback)
    root = Path(workspace_dir or settings.workspace_dir)

    goals_section = await _collect_active_goals(clean_principal_id, bounded_limit)
    work_board_section = await _collect_work_board_items(clean_principal_id, bounded_limit)
    memory_section = await _collect_memory_updates(
        owner_identity_id=owner_identity_id,
        since=since,
        limit=bounded_limit,
    )
    connector_section = await _collect_connector_deltas(
        principal=principal,
        owner_identity_id=owner_identity_id,
        since=since,
        limit=bounded_limit,
    )
    radar_section = _collect_research_radar(
        workspace_dir=root,
        owner_principal_id=clean_principal_id,
        limit=bounded_limit,
    )

    sections = [
        goals_section,
        work_board_section,
        memory_section,
        connector_section,
        radar_section,
    ]
    overall_status, degraded_sources = _compute_overall_status(sections)
    synthesis = await _run_optional_synthesis(
        sections=sections,
        brief_date=effective_date,
        allow_model_inference=allow_model_inference,
        synthesis_consent_granted=synthesis_consent_granted,
        synthesizer=synthesizer,
    )

    total_items = sum(section.item_count for section in sections)
    if degraded_sources:
        headline = (
            f"{effective_date}: {total_items} item(s) collected; "
            f"degraded source(s): {', '.join(degraded_sources)}."
        )
    elif total_items == 0:
        headline = f"{effective_date}: No new items across active goals, work board, memory, connectors, or research radar."
    else:
        headline = f"{effective_date}: {total_items} item(s) across {len(sections)} section(s) (deterministic brief)."

    digest = hashlib.sha256(
        f"{clean_principal_id}:{effective_date}:{total_items}:{overall_status.value}".encode("utf-8")
    ).hexdigest()[:12]
    base_brief = MorningBrief(
        brief_id=f"morning-brief-{effective_date}-{digest}",
        brief_date=effective_date,
        owner_principal_id=clean_principal_id,
        generated_at=now.isoformat(),
        allow_model_inference=allow_model_inference,
        model_inference_invoked=synthesis.model_inference_called,
        overall_status=overall_status,
        headline=headline[:320],
        degraded_sources=degraded_sources,
        sections=sections,
        synthesis=synthesis,
        markdown="",
    )
    return base_brief.model_copy(update={"markdown": _render_markdown(base_brief)})


__all__ = [
    "BriefSectionKind",
    "BriefSourceStatus",
    "MorningBrief",
    "MorningBriefItem",
    "MorningBriefSection",
    "MorningBriefSynthesis",
    "MorningBriefSynthesisStatus",
    "MorningBriefSynthesizer",
    "generate_morning_sovereign_brief",
]
