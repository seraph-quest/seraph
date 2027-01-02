"""Scheduled daily proactive research dossier job (#1752, #1835).

Evaluates all enabled research blueprint instances deterministically with zero
LLM inference (`allow_model_inference=False`, `synthesizer=None`), persists the
daily Markdown + JSON dossier under the canonical workspace `artifacts/` root,
idempotently materializes ``DossierActionCard`` outputs as local unsent drafts
and inbox dispositions under an opted-in per-owner read-only schedule grant,
and sends a concise idempotent Telegram summary keyed by `dossier_date` when
Telegram is paired (fail-safe when unpaired).

Scheduled runs iterate strictly over active per-owner delegated grants and
NEVER execute with ``owner_principal_id=None``.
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
    reset_runtime_operator,
    set_runtime_context,
    set_runtime_operator,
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

DEFAULT_DOSSIER_CONNECTORS: frozenset[str] = frozenset({"github", "gmail", "calendar", "slack", "m365"})
ALLOWED_DOSSIER_CONNECTORS: frozenset[str] = DEFAULT_DOSSIER_CONNECTORS | frozenset({"repos"})


@dataclass(frozen=True)
class DossierScheduleGrant:
    """Explicit per-owner delegated read-only grant for scheduled dossier runs."""

    owner_principal_id: str
    operator_session_id: str
    granted_at: datetime
    expires_at: datetime | None = None
    allowed_connectors: frozenset[str] = DEFAULT_DOSSIER_CONNECTORS

    def is_expired(self, now: datetime) -> bool:
        if self.expires_at is None:
            return False
        if self.expires_at.tzinfo is None:
            return True
        exp = self.expires_at.astimezone(timezone.utc)
        cur = now.astimezone(timezone.utc) if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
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
    if allowed_connectors is not None:
        normalized_connectors = frozenset(c.strip().lower() for c in allowed_connectors if c.strip())
        if not normalized_connectors:
            raise ValueError("allowed_connectors must not be empty when explicitly specified")
        invalid = sorted(normalized_connectors - ALLOWED_DOSSIER_CONNECTORS)
        if invalid:
            raise ValueError(f"Unsupported dossier schedule connector(s): {', '.join(invalid)}")
    else:
        normalized_connectors = DEFAULT_DOSSIER_CONNECTORS
    now_utc = get_clock().now(timezone.utc)
    if expires_at is not None:
        if expires_at.tzinfo is None:
            raise ValueError("expires_at must include a timezone offset")
        if expires_at.astimezone(timezone.utc) <= now_utc:
            raise ValueError("expires_at must be in the future")
    grant = DossierScheduleGrant(
        owner_principal_id=clean_principal,
        operator_session_id=clean_session,
        granted_at=now_utc,
        expires_at=expires_at.astimezone(timezone.utc) if expires_at is not None else None,
        allowed_connectors=normalized_connectors,
    )
    with _GRANT_LOCK:
        _DELEGATED_GRANTS[clean_principal] = grant
    return grant


def get_dossier_schedule_grant(owner_principal_id: str) -> DossierScheduleGrant | None:
    """Return the raw registered grant for one owner, or ``None`` if absent."""
    clean_principal = str(owner_principal_id or "").strip()
    if not clean_principal:
        return None
    with _GRANT_LOCK:
        return _DELEGATED_GRANTS.get(clean_principal)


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


def _is_authenticated_operator_principal(principal: TrustPrincipal | None) -> bool:
    if principal is None:
        return False
    return (
        principal.principal_type is PrincipalType.OPERATOR
        and bool(principal.authenticated)
        and not bool(principal.revoked)
        and bool(str(principal.principal_id or "").strip())
        and bool(str(principal.operator_session_id or "").strip())
    )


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
        for grant in sorted(candidates, key=lambda g: g.owner_principal_id):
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


def _skipped_summary(
    *,
    effective_date: str,
    reason: str,
    owner_principal_id: str | None = None,
) -> dict[str, Any]:
    return {
        "status": "skipped",
        "reason": reason,
        "owner_principal_id": owner_principal_id,
        "owner_runs": [],
        "dossier_id": None,
        "dossier_date": effective_date,
        "evaluated_instance_count": 0,
        "skipped_instance_count": 0,
        "failed_instance_count": 0,
        "changed_signal_count": 0,
        "action_card_count": 0,
        "materialized_draft_count": 0,
        "materialized_inbox_count": 0,
        "delegated_grant_used": False,
        "telegram_status": "skipped_disabled",
        "telegram_reason": reason,
        "allow_model_inference": False,
    }


async def _run_dossier_for_single_owner(
    *,
    effective_workspace: Path,
    effective_date: str,
    now: datetime,
    owner_principal_id: str,
    owner_session_id: str,
    allowed_connectors: frozenset[str] | None,
    delegated_grant_used: bool,
    telegram_adapter: Any | None,
) -> dict[str, Any]:
    """Execute one owner-scoped deterministic dossier build and notification."""
    started_at = get_clock().perf_counter()
    if current_tick() is not None:
        async with get_session() as fence_db:
            await assert_tick_fence(fence_db)

    with fenced_step():
        run_result = await run_enabled_research_blueprints_and_build_dossier_async(
            workspace_dir=effective_workspace,
            dossier_date=effective_date,
            include_inbox_captures=True,
            allowed_connectors=allowed_connectors,
            owner_principal_id=owner_principal_id,
        )

    if delegated_grant_used:
        rechecked = await resolve_active_dossier_schedule_grant(
            get_clock().now(timezone.utc),
            owner_principal_id=owner_principal_id,
        )
        if rechecked is None:
            recheck_summary = _skipped_summary(
                effective_date=effective_date,
                reason="dossier_schedule_grant_revoked_mid_run",
                owner_principal_id=owner_principal_id,
            )
            await log_scheduler_job_event(
                job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
                outcome="skipped",
                details=recheck_summary,
            )
            return recheck_summary

    materialized_draft_count = 0
    materialized_inbox_count = 0
    with fenced_step():
        materialized_draft_count, materialized_inbox_count = await materialize_dossier_action_cards(
            run_result.dossier,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            workspace_dir=effective_workspace,
            now=now,
        )

    if current_tick() is not None:
        async with get_session() as fence_db:
            await assert_tick_fence(fence_db)

    if delegated_grant_used:
        rechecked = await resolve_active_dossier_schedule_grant(
            get_clock().now(timezone.utc),
            owner_principal_id=owner_principal_id,
        )
        if rechecked is None:
            recheck_summary = _skipped_summary(
                effective_date=effective_date,
                reason="dossier_schedule_grant_revoked_mid_run",
                owner_principal_id=owner_principal_id,
            )
            await log_scheduler_job_event(
                job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
                outcome="skipped",
                details=recheck_summary,
            )
            return recheck_summary

    telegram_receipt = await send_dossier_telegram_summary(
        run_result.dossier,
        workspace_dir=effective_workspace,
        telegram_adapter=telegram_adapter,
        expected_owner_principal_id=owner_principal_id,
    )

    duration_ms = int((get_clock().perf_counter() - started_at) * 1000)
    summary: dict[str, Any] = {
        "status": "succeeded",
        "owner_principal_id": owner_principal_id,
        "dossier_id": run_result.dossier.dossier_id,
        "dossier_date": run_result.dossier.dossier_date,
        "evaluated_instance_count": run_result.evaluated_instance_count,
        "skipped_instance_count": run_result.skipped_instance_count,
        "failed_instance_count": len(run_result.failed_instances),
        "changed_signal_count": run_result.dossier.changed_signal_count,
        "action_card_count": len(run_result.dossier.action_cards),
        "materialized_draft_count": materialized_draft_count,
        "materialized_inbox_count": materialized_inbox_count,
        "delegated_grant_used": delegated_grant_used,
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
        "%s finished: owner=%s dossier_id=%s date=%s evaluated=%d changed=%d drafts=%d inbox=%d telegram=%s",
        RESEARCH_DOSSIER_DAILY_JOB_ID,
        owner_principal_id,
        run_result.dossier.dossier_id,
        run_result.dossier.dossier_date,
        run_result.evaluated_instance_count,
        run_result.dossier.changed_signal_count,
        materialized_draft_count,
        materialized_inbox_count,
        telegram_receipt.status.value,
    )
    return summary


async def _run_with_grant(
    grant: DossierScheduleGrant,
    *,
    effective_workspace: Path,
    effective_date: str,
    now: datetime,
    telegram_adapter: Any | None,
) -> dict[str, Any]:
    context_tokens = set_runtime_context(
        grant.operator_session_id,
        "safe",
        trust_principal=grant.to_read_only_principal(),
    )
    op_token = set_runtime_operator(None)
    try:
        return await _run_dossier_for_single_owner(
            effective_workspace=effective_workspace,
            effective_date=effective_date,
            now=now,
            owner_principal_id=grant.owner_principal_id,
            owner_session_id=grant.operator_session_id,
            allowed_connectors=grant.allowed_connectors,
            delegated_grant_used=True,
            telegram_adapter=telegram_adapter,
        )
    finally:
        reset_runtime_operator(op_token)
        reset_runtime_context(context_tokens)


async def run_research_dossier_daily(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    telegram_adapter: Any | None = None,
    owner_principal_id: str | None = None,
) -> dict[str, Any]:
    """Build today's deterministic proactive research dossier for active opted-in owners.

    Scheduled invocations (``owner_principal_id=None`` with no bound operator
    principal) iterate strictly over live per-owner ``DossierScheduleGrant``
    entries and skip fail-closed when none are active — never running with
    ``owner_principal_id=None``.
    """
    logger.info("%s started", RESEARCH_DOSSIER_DAILY_JOB_ID)
    started_at = get_clock().perf_counter()
    now = get_clock().now(timezone.utc)
    effective_date = (dossier_date or now.strftime("%Y-%m-%d")).strip()
    effective_workspace = Path(workspace_dir or settings.workspace_dir)

    try:
        bound_principal = get_current_trust_principal()
        operator_bound = _is_authenticated_operator_principal(bound_principal)

        if owner_principal_id is not None:
            clean_owner = str(owner_principal_id).strip()
            if not clean_owner:
                summary = _skipped_summary(
                    effective_date=effective_date,
                    reason="invalid_owner_principal_id",
                    owner_principal_id=None,
                )
                await log_scheduler_job_event(
                    job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
                    outcome="skipped",
                    details=summary,
                )
                return summary
            if operator_bound and bound_principal is not None and bound_principal.principal_id == clean_owner:
                return await _run_dossier_for_single_owner(
                    effective_workspace=effective_workspace,
                    effective_date=effective_date,
                    now=now,
                    owner_principal_id=bound_principal.principal_id,
                    owner_session_id=str(bound_principal.operator_session_id),
                    allowed_connectors=None,
                    delegated_grant_used=False,
                    telegram_adapter=telegram_adapter,
                )
            grant = await resolve_active_dossier_schedule_grant(now, owner_principal_id=clean_owner)
            if grant is None:
                summary = _skipped_summary(
                    effective_date=effective_date,
                    reason="no_active_dossier_schedule_grant",
                    owner_principal_id=clean_owner,
                )
                await log_scheduler_job_event(
                    job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
                    outcome="skipped",
                    details=summary,
                )
                logger.info(
                    "%s skipped: owner=%s has no active delegated grant",
                    RESEARCH_DOSSIER_DAILY_JOB_ID,
                    clean_owner,
                )
                return summary
            return await _run_with_grant(
                grant,
                effective_workspace=effective_workspace,
                effective_date=effective_date,
                now=now,
                telegram_adapter=telegram_adapter,
            )

        # Direct call inside an authenticated operator context is explicitly owner-scoped.
        if operator_bound and bound_principal is not None:
            return await _run_dossier_for_single_owner(
                effective_workspace=effective_workspace,
                effective_date=effective_date,
                now=now,
                owner_principal_id=bound_principal.principal_id,
                owner_session_id=str(bound_principal.operator_session_id),
                allowed_connectors=None,
                delegated_grant_used=False,
                telegram_adapter=telegram_adapter,
            )

        # Scheduled/service run: iterate strictly over active per-owner grants.
        active_grants = await list_active_dossier_schedule_grants(now)
        if not active_grants:
            summary = _skipped_summary(
                effective_date=effective_date,
                reason="no_active_dossier_schedule_grants",
                owner_principal_id=None,
            )
            await log_scheduler_job_event(
                job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
                outcome="skipped",
                details=summary,
            )
            logger.info("%s skipped: no active delegated grants", RESEARCH_DOSSIER_DAILY_JOB_ID)
            return summary

        if len(active_grants) == 1:
            return await _run_with_grant(
                active_grants[0],
                effective_workspace=effective_workspace,
                effective_date=effective_date,
                now=now,
                telegram_adapter=telegram_adapter,
            )

        owner_runs: list[dict[str, Any]] = []
        failed_owners = 0
        for grant in active_grants:
            try:
                owner_summary = await _run_with_grant(
                    grant,
                    effective_workspace=effective_workspace,
                    effective_date=effective_date,
                    now=now,
                    telegram_adapter=telegram_adapter,
                )
            except LifecycleBlocked:
                raise
            except Exception as exc:
                failed_owners += 1
                error_code = exc.code if isinstance(exc, ProactiveResearchError) else None
                owner_summary = {
                    "status": "failed",
                    "owner_principal_id": grant.owner_principal_id,
                    "dossier_id": None,
                    "dossier_date": effective_date,
                    "evaluated_instance_count": 0,
                    "skipped_instance_count": 0,
                    "failed_instance_count": 0,
                    "changed_signal_count": 0,
                    "action_card_count": 0,
                    "materialized_draft_count": 0,
                    "materialized_inbox_count": 0,
                    "delegated_grant_used": True,
                    "telegram_status": "failed",
                    "telegram_reason": error_code or type(exc).__name__,
                    "allow_model_inference": False,
                }
                await log_scheduler_job_event(
                    job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
                    outcome="failed",
                    details=owner_summary,
                )
                logger.exception(
                    "%s failed for owner=%s",
                    RESEARCH_DOSSIER_DAILY_JOB_ID,
                    grant.owner_principal_id,
                )
            owner_runs.append(owner_summary)

        any_failed = failed_owners > 0 or any(r.get("status") == "failed" for r in owner_runs)
        all_failed = failed_owners == len(owner_runs)
        any_tg_failed = any(r.get("telegram_status") == "failed" for r in owner_runs)
        tg_statuses = {str(r.get("telegram_status") or "") for r in owner_runs}
        if any_tg_failed:
            agg_telegram_status = "failed"
            agg_telegram_reason = next(
                (r.get("telegram_reason") for r in owner_runs if r.get("telegram_status") == "failed"),
                "owner_telegram_failed",
            )
        elif len(tg_statuses) == 1:
            agg_telegram_status = next(iter(tg_statuses))
            agg_telegram_reason = owner_runs[0].get("telegram_reason")
        else:
            agg_telegram_status = "degraded"
            agg_telegram_reason = "mixed_owner_delivery_status"
        if all_failed:
            agg_status = "failed"
        elif any_failed or agg_telegram_status == "failed":
            agg_status = "degraded"
        else:
            agg_status = "succeeded"
        first_succeeded = next(
            (item for item in owner_runs if item.get("status") == "succeeded"),
            owner_runs[0],
        )
        duration_ms = int((get_clock().perf_counter() - started_at) * 1000)
        return {
            "status": agg_status,
            "owner_principal_id": None,
            "owner_count": len(owner_runs),
            "failed_owner_count": failed_owners,
            "owner_runs": owner_runs,
            "dossier_id": None if all_failed else first_succeeded.get("dossier_id"),
            "dossier_date": effective_date,
            "evaluated_instance_count": sum(int(r.get("evaluated_instance_count", 0)) for r in owner_runs),
            "skipped_instance_count": sum(int(r.get("skipped_instance_count", 0)) for r in owner_runs),
            "failed_instance_count": sum(int(r.get("failed_instance_count", 0)) for r in owner_runs),
            "changed_signal_count": sum(int(r.get("changed_signal_count", 0)) for r in owner_runs),
            "action_card_count": sum(int(r.get("action_card_count", 0)) for r in owner_runs),
            "materialized_draft_count": sum(int(r.get("materialized_draft_count", 0)) for r in owner_runs),
            "materialized_inbox_count": sum(int(r.get("materialized_inbox_count", 0)) for r in owner_runs),
            "delegated_grant_used": True,
            "telegram_status": agg_telegram_status,
            "telegram_reason": agg_telegram_reason,
            "allow_model_inference": False,
            "duration_ms": duration_ms,
        }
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
            "status": "failed",
            "owner_principal_id": owner_principal_id,
            "owner_runs": [],
            "dossier_id": None,
            "dossier_date": effective_date,
            "evaluated_instance_count": 0,
            "skipped_instance_count": 0,
            "failed_instance_count": 0,
            "changed_signal_count": 0,
            "action_card_count": 0,
            "materialized_draft_count": 0,
            "materialized_inbox_count": 0,
            "delegated_grant_used": False,
            "telegram_status": "failed",
            "telegram_reason": error_code or type(exc).__name__,
            "allow_model_inference": False,
        }


__all__ = [
    "ALLOWED_DOSSIER_CONNECTORS",
    "DEFAULT_DOSSIER_CONNECTORS",
    "DossierScheduleGrant",
    "RESEARCH_DOSSIER_DAILY_JOB_ID",
    "get_dossier_schedule_grant",
    "list_active_dossier_schedule_grants",
    "materialize_dossier_action_cards",
    "register_dossier_schedule_grant",
    "reset_dossier_schedule_grants",
    "resolve_active_dossier_schedule_grant",
    "revoke_dossier_schedule_grant",
    "run_research_dossier_daily",
]
