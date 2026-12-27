"""Scheduled daily proactive research dossier job (#1752).

Evaluates all enabled research blueprint instances deterministically with zero
LLM inference (`allow_model_inference=False`, `synthesizer=None`), persists the
daily Markdown + JSON dossier under the canonical workspace `artifacts/` root,
idempotently materializes ``DossierActionCard`` outputs as local unsent drafts
and inbox dispositions when an opted-in read-only schedule grant is bound, and
sends a concise idempotent Telegram summary keyed by `dossier_date` when
Telegram is paired (fail-safe when unpaired).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from pathlib import Path
import threading
from typing import Any

from sqlmodel import col, select

from config.settings import settings
from src.api.local_drafts import LocalDraftChannel, persist_local_draft_for_principal
from src.approval.runtime import (
    get_current_trust_principal,
    reset_runtime_context,
    set_runtime_context,
)
from src.audit.runtime import log_scheduler_job_event
from src.db.engine import get_session
from src.db.models import GuardianInboxDisposition, OperatorIdentity, OperatorSession
from src.guardian.inbox import CONNECTOR_TRIAGE_SOURCE_KIND
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.security.trust_contract import PrincipalType, TrustPrincipal
from src.utils.clock import get_clock
from src.workflows.proactive_research import (
    DailyResearchDossier,
    ProactiveResearchError,
    run_enabled_research_blueprints_and_build_dossier_async,
    send_dossier_telegram_summary,
)

logger = logging.getLogger(__name__)

RESEARCH_DOSSIER_DAILY_JOB_ID = "research_dossier_daily"
_DOSSIER_INBOX_TTL_DAYS = 7


@dataclass(frozen=True)
class DossierScheduleGrant:
    """Explicit per-owner delegated read-only grant for scheduled dossier runs."""

    owner_principal_id: str
    operator_session_id: str
    granted_at: datetime
    expires_at: datetime | None = None
    allowed_connectors: frozenset[str] = frozenset({"github", "gmail", "calendar", "slack", "m365"})

    def is_expired(self, now: datetime) -> bool:
        if self.expires_at is None:
            return False
        exp = self.expires_at if self.expires_at.tzinfo is not None else self.expires_at.replace(tzinfo=timezone.utc)
        cur = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return exp <= cur

    def to_read_only_principal(self) -> TrustPrincipal:
        """Build a strictly read-only TrustPrincipal with zero mutation/execute grants."""
        return TrustPrincipal(
            principal_id=self.owner_principal_id,
            principal_type=PrincipalType.OPERATOR,
            authenticated=True,
            revoked=False,
            grants=(),
            session_id=self.operator_session_id,
            operator_session_id=self.operator_session_id,
        )


_GRANT_LOCK = threading.Lock()
_DELEGATED_GRANTS: dict[str, DossierScheduleGrant] = {}


def register_dossier_schedule_grant(
    *,
    owner_principal_id: str,
    operator_session_id: str,
    expires_at: datetime | None = None,
    allowed_connectors: frozenset[str] | None = None,
) -> DossierScheduleGrant:
    """Opt one operator owner into delegated read-only scheduled dossier runs."""
    clean_principal = str(owner_principal_id or "").strip()
    clean_session = str(operator_session_id or "").strip()
    if not clean_principal or not clean_session:
        raise ValueError("owner_principal_id and operator_session_id are required")
    grant = DossierScheduleGrant(
        owner_principal_id=clean_principal,
        operator_session_id=clean_session,
        granted_at=get_clock().now(timezone.utc),
        expires_at=expires_at,
        allowed_connectors=(
            frozenset(c.strip().lower() for c in allowed_connectors if c.strip())
            if allowed_connectors is not None
            else frozenset({"github", "gmail", "calendar", "slack", "m365"})
        ),
    )
    with _GRANT_LOCK:
        _DELEGATED_GRANTS[clean_principal] = grant
    return grant


def revoke_dossier_schedule_grant(owner_principal_id: str) -> bool:
    """Revoke one owner's delegated scheduled dossier grant."""
    clean_principal = str(owner_principal_id or "").strip()
    with _GRANT_LOCK:
        return _DELEGATED_GRANTS.pop(clean_principal, None) is not None


def reset_dossier_schedule_grants() -> None:
    """Clear all in-memory delegated dossier grants (for test isolation)."""
    with _GRANT_LOCK:
        _DELEGATED_GRANTS.clear()


def _utc_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def _is_grant_session_live(db: Any, grant: DossierScheduleGrant, cur: datetime) -> bool:
    if grant.is_expired(cur):
        return False
    sess = await db.get(OperatorSession, grant.operator_session_id)
    if (
        sess is None
        or sess.principal_id != grant.owner_principal_id
        or sess.revoked_at is not None
        or sess.replaced_by_id is not None
        or bool(sess.is_bearer_tombstone)
    ):
        return False
    idle_exp = _utc_aware(sess.idle_expires_at)
    abs_exp = _utc_aware(sess.absolute_expires_at)
    if idle_exp is None or abs_exp is None or idle_exp <= cur or abs_exp <= cur:
        return False
    if sess.operator_identity_id:
        identity = await db.get(OperatorIdentity, sess.operator_identity_id)
        if identity is None or identity.revoked_at is not None:
            return False
    return True


async def list_active_dossier_schedule_grants(now: datetime) -> list[DossierScheduleGrant]:
    """Return all non-expired delegated grants backed by live, unexpired OperatorSessions."""
    with _GRANT_LOCK:
        candidates = list(_DELEGATED_GRANTS.values())
    if not candidates:
        return []
    cur = _utc_aware(now) or get_clock().now(timezone.utc)
    live: list[DossierScheduleGrant] = []
    async with get_session() as db:
        for grant in candidates:
            if await _is_grant_session_live(db, grant, cur):
                live.append(grant)
    return live


async def resolve_active_dossier_schedule_grant(
    now: datetime,
    *,
    owner_principal_id: str | None = None,
) -> DossierScheduleGrant | None:
    """Resolve one owner's non-expired delegated grant backed by a live OperatorSession.

    Fails closed (returns ``None``) when ``owner_principal_id`` is omitted or
    absent from ``_DELEGATED_GRANTS`` — never falls through to another owner.
    """
    clean_owner = str(owner_principal_id or "").strip()
    if not clean_owner:
        return None
    with _GRANT_LOCK:
        grant = _DELEGATED_GRANTS.get(clean_owner)
    if grant is None:
        return None
    cur = _utc_aware(now) or get_clock().now(timezone.utc)
    async with get_session() as db:
        if not await _is_grant_session_live(db, grant, cur):
            return None
    return grant


def _deterministic_draft_id(dossier_id: str, card_id: str) -> str:
    digest = hashlib.sha256(f"{dossier_id}:{card_id}".encode("utf-8")).hexdigest()[:32]
    return f"draft_{digest}"


def _deterministic_card_source_id(dossier_id: str, card_id: str) -> str:
    return f"research-dossier:{dossier_id}:{card_id}"


async def materialize_dossier_action_cards(
    dossier: DailyResearchDossier,
    *,
    owner_principal_id: str,
    owner_session_id: str,
    workspace_dir: Path,
    now: datetime,
) -> tuple[int, int]:
    """Idempotently materialize DossierActionCard outputs as local drafts and inbox items."""
    if not dossier.action_cards:
        return 0, 0

    draft_count = 0
    inbox_count = 0
    source_ids = [
        _deterministic_card_source_id(dossier.dossier_id, card.card_id)
        for card in dossier.action_cards
    ]
    async with get_session() as db:
        existing_rows = (
            await db.execute(
                select(col(GuardianInboxDisposition.source_id)).where(
                    col(GuardianInboxDisposition.owner_principal_id) == owner_principal_id,
                    col(GuardianInboxDisposition.source_kind) == CONNECTOR_TRIAGE_SOURCE_KIND,
                    col(GuardianInboxDisposition.source_id).in_(source_ids),
                )
            )
        ).scalars().all()
        existing_ids = {str(item) for item in existing_rows}

        for card in dossier.action_cards:
            draft_id = _deterministic_draft_id(dossier.dossier_id, card.card_id)
            created_draft = persist_local_draft_for_principal(
                owner_principal_id=owner_principal_id,
                target_channel=LocalDraftChannel.NOTE,
                recipient=card.source_ref[:256] or "research-dossier",
                subject=card.title[:256],
                body=f"{card.summary}\n\n(Dossier: {dossier.dossier_id}, date: {dossier.dossier_date}, risk: {card.risk_tier.value})",
                draft_id=draft_id,
                workspace_dir=workspace_dir,
                skip_if_exists=True,
            )
            if created_draft is not None:
                draft_count += 1

            source_id = _deterministic_card_source_id(dossier.dossier_id, card.card_id)
            if source_id in existing_ids:
                continue
            source_digest = hashlib.sha256(
                f"{dossier.dossier_id}:{card.card_id}:{card.title}:{card.summary}".encode("utf-8")
            ).hexdigest()
            db.add(
                GuardianInboxDisposition(
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    source_kind=CONNECTOR_TRIAGE_SOURCE_KIND,
                    source_id=source_id,
                    source_digest=source_digest,
                    goal_id="",
                    goal_revision=1,
                    watch_id=f"research:{dossier.dossier_date}",
                    plan_revision=1,
                    state="pending",
                    revision=1,
                    snoozed_until=None,
                    expires_at=now + timedelta(days=_DOSSIER_INBOX_TTL_DAYS),
                    created_at=now,
                    updated_at=now,
                )
            )
            existing_ids.add(source_id)
            inbox_count += 1

    return draft_count, inbox_count


async def run_research_dossier_daily(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    telegram_adapter: Any | None = None,
    owner_principal_id: str | None = None,
) -> dict[str, Any]:
    """Build today's deterministic proactive research dossier and notify Telegram idempotently."""
    logger.info("%s started", RESEARCH_DOSSIER_DAILY_JOB_ID)
    started_at = get_clock().perf_counter()
    now = get_clock().now(timezone.utc)
    effective_date = (dossier_date or now.strftime("%Y-%m-%d")).strip()
    effective_workspace = Path(workspace_dir or settings.workspace_dir)

    context_tokens: Any | None = None
    delegated_grant: DossierScheduleGrant | None = None
    try:
        if get_current_trust_principal() is None and owner_principal_id is not None:
            delegated_grant = await resolve_active_dossier_schedule_grant(
                now,
                owner_principal_id=owner_principal_id,
            )
            if delegated_grant is not None:
                context_tokens = set_runtime_context(
                    delegated_grant.operator_session_id,
                    "safe",
                    trust_principal=delegated_grant.to_read_only_principal(),
                )

        if current_tick() is not None:
            async with get_session() as fence_db:
                await assert_tick_fence(fence_db)

        with fenced_step():
            run_result = await run_enabled_research_blueprints_and_build_dossier_async(
                workspace_dir=effective_workspace,
                dossier_date=effective_date,
                include_inbox_captures=True,
                allowed_connectors=(
                    delegated_grant.allowed_connectors
                    if delegated_grant is not None
                    else None
                ),
            )

        materialized_draft_count = 0
        materialized_inbox_count = 0
        bound_principal = get_current_trust_principal()
        effective_owner_principal = (
            delegated_grant.owner_principal_id
            if delegated_grant is not None
            else str(getattr(bound_principal, "principal_id", "") or "").strip()
        )
        effective_owner_session = (
            delegated_grant.operator_session_id
            if delegated_grant is not None
            else str(getattr(bound_principal, "operator_session_id", "") or "").strip()
        )
        if effective_owner_principal and effective_owner_session:
            with fenced_step():
                materialized_draft_count, materialized_inbox_count = await materialize_dossier_action_cards(
                    run_result.dossier,
                    owner_principal_id=effective_owner_principal,
                    owner_session_id=effective_owner_session,
                    workspace_dir=effective_workspace,
                    now=now,
                )

        if current_tick() is not None:
            async with get_session() as fence_db:
                await assert_tick_fence(fence_db)

        telegram_receipt = await send_dossier_telegram_summary(
            run_result.dossier,
            workspace_dir=effective_workspace,
            telegram_adapter=telegram_adapter,
            expected_owner_principal_id=effective_owner_principal or None,
        )

        duration_ms = int((get_clock().perf_counter() - started_at) * 1000)
        summary: dict[str, Any] = {
            "dossier_id": run_result.dossier.dossier_id,
            "dossier_date": run_result.dossier.dossier_date,
            "evaluated_instance_count": run_result.evaluated_instance_count,
            "skipped_instance_count": run_result.skipped_instance_count,
            "failed_instance_count": len(run_result.failed_instances),
            "changed_signal_count": run_result.dossier.changed_signal_count,
            "action_card_count": len(run_result.dossier.action_cards),
            "materialized_draft_count": materialized_draft_count,
            "materialized_inbox_count": materialized_inbox_count,
            "delegated_grant_used": delegated_grant is not None,
            "telegram_status": telegram_receipt.status.value,
            "telegram_reason": telegram_receipt.reason,
            "allow_model_inference": False,
            "duration_ms": duration_ms,
        }
        await log_scheduler_job_event(
            job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
            outcome="succeeded",
            details=summary,
        )
        logger.info(
            "%s finished: dossier_id=%s date=%s evaluated=%d changed=%d drafts=%d inbox=%d telegram=%s",
            RESEARCH_DOSSIER_DAILY_JOB_ID,
            run_result.dossier.dossier_id,
            run_result.dossier.dossier_date,
            run_result.evaluated_instance_count,
            run_result.dossier.changed_signal_count,
            materialized_draft_count,
            materialized_inbox_count,
            telegram_receipt.status.value,
        )
        return summary
    except LifecycleBlocked as exc:
        await log_scheduler_job_event(
            job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
            outcome="blocked",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "reason": exc.reason_code,
                "dossier_date": effective_date,
                "allow_model_inference": False,
            },
        )
        raise
    except Exception as exc:
        error_code = exc.code if isinstance(exc, ProactiveResearchError) else None
        await log_scheduler_job_event(
            job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error_type": type(exc).__name__,
                **({"error_code": error_code} if error_code is not None else {}),
                "dossier_date": effective_date,
                "allow_model_inference": False,
            },
        )
        logger.exception("%s failed", RESEARCH_DOSSIER_DAILY_JOB_ID)
        return {
            "dossier_id": None,
            "dossier_date": effective_date,
            "evaluated_instance_count": 0,
            "skipped_instance_count": 0,
            "failed_instance_count": 0,
            "changed_signal_count": 0,
            "action_card_count": 0,
            "materialized_draft_count": 0,
            "materialized_inbox_count": 0,
            "delegated_grant_used": delegated_grant is not None,
            "telegram_status": "failed",
            "telegram_reason": type(exc).__name__,
            "allow_model_inference": False,
        }
    finally:
        if context_tokens is not None:
            reset_runtime_context(context_tokens)


__all__ = [
    "DossierScheduleGrant",
    "RESEARCH_DOSSIER_DAILY_JOB_ID",
    "list_active_dossier_schedule_grants",
    "materialize_dossier_action_cards",
    "register_dossier_schedule_grant",
    "reset_dossier_schedule_grants",
    "resolve_active_dossier_schedule_grant",
    "revoke_dossier_schedule_grant",
    "run_research_dossier_daily",
]
