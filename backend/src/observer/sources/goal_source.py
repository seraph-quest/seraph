"""Goal context source — reads active goals from the repository."""

import logging
from collections import defaultdict

from src.audit.runtime import log_integration_event
from src.approval.runtime import get_current_trust_principal
from src.observer.context import SOURCE_LEFT_OUT
from src.security.trust_contract import PrincipalType

logger = logging.getLogger(__name__)

STRATEGIST_SERVICE_ID = "service:strategist"
# The principal ``scheduler.engine._async_job_wrapper`` binds for the ``strategist_tick`` job only.
_STRATEGIST_PRINCIPAL_ID = "service:scheduler:strategist_tick"


def _normalized(value: object) -> str | None:
    return str(value or "").strip() or None


def is_scheduled_strategist(service_id: str) -> bool:
    """Whether the strategist's service scope is asked for by the strategist job itself.

    ``service_id`` only names the scope; the bound principal proves the caller.

    This scope reads the goals of every login, and strategist messages may mention any of them.
    That is intended because Seraph has one operator. Revisit this check if that ever changes.
    """
    principal = get_current_trust_principal()
    return (
        service_id == STRATEGIST_SERVICE_ID
        and principal is not None
        and principal.authenticated
        and not principal.revoked
        and principal.principal_type == PrincipalType.SERVICE
        and principal.principal_id == _STRATEGIST_PRINCIPAL_ID
    )


def _resolve_scope(
    *,
    owner_principal_id: str | None,
    owner_session_id: str | None,
    service_id: str | None,
) -> tuple[str, str | None, str | None, str | None] | None:
    """Resolve the requested owner scope or registered service scope; ``None`` if it is refused."""
    owner = _normalized(owner_principal_id)
    session = _normalized(owner_session_id)
    service = _normalized(service_id)
    if (owner is None) != (session is None):
        return None

    principal = get_current_trust_principal()
    principal_type = None
    if principal is not None:
        try:
            principal_type = PrincipalType(principal.principal_type)
        except (TypeError, ValueError):
            principal_type = None
    if owner is not None:
        # When a request/runtime principal is present, explicit scope fields
        # are assertions and cannot switch the observer to another operator.
        if principal is not None and (
            not principal.authenticated
            or principal.revoked
            or principal_type is not PrincipalType.OPERATOR
            or _normalized(principal.principal_id) != owner
            or _normalized(principal.operator_session_id) != session
        ):
            return None
        return "owner", owner, session, None

    if service is not None and is_scheduled_strategist(service):
        return "service", None, None, service
    return None


async def gather_goals(
    *,
    owner_principal_id: str | None = None,
    owner_session_id: str | None = None,
    service_id: str | None = None,
) -> dict:
    """Return active goals only inside an authenticated or registered scope.

    ``observer_source_status`` is ``left_out`` when no scope was asked for
    (expected, #1361) and ``degraded`` when a scope was refused or the read failed.
    """
    try:
        from src.goals.repository import goal_repository

        scope = _resolve_scope(
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            service_id=service_id,
        )
        if not any(map(_normalized, (owner_principal_id, owner_session_id, service_id))):
            # The result goes into the shared snapshot, so it never holds goals, whoever is signed in.
            await log_integration_event(
                integration_type="observer_source",
                name="goals",
                outcome="skipped",
                details={"goal_count": 0, "reason": "no_goal_scope_requested"},
            )
            return {"active_goals_summary": "", "observer_source_status": SOURCE_LEFT_OUT}
        if scope is None:
            await log_integration_event(
                integration_type="observer_source",
                name="goals",
                outcome="degraded",
                details={
                    "goal_count": 0,
                    "reason": "authenticated_owner_or_registered_service_scope_required",
                },
            )
            return {
                "active_goals_summary": "",
                "observer_source_status": "degraded",
                "observer_source_reason": "goal_scope_required",
            }

        scope_kind, scoped_owner, scoped_session, scoped_service = scope
        if scope_kind == "owner":
            goals = await goal_repository.list_goals(
                status="active",
                owner_principal_id=scoped_owner,
                owner_session_id=scoped_session,
            )
        else:
            # This is deliberately the only global read path. It is available
            # only to the scheduled strategist, never to an anonymous or
            # arbitrary service context.
            goals = await goal_repository.list_goals(status="active")

        if not goals:
            await log_integration_event(
                integration_type="observer_source",
                name="goals",
                outcome="empty_result",
                details={
                    "goal_count": 0,
                    "scope": scope_kind,
                    "service_id": scoped_service,
                },
            )
            return {"active_goals_summary": ""}

        by_domain: dict[str, list[str]] = defaultdict(list)
        for g in goals:
            by_domain[g.domain].append(g.title)

        parts = []
        for domain, titles in by_domain.items():
            truncated = titles[:3]
            suffix = f" (+{len(titles) - 3} more)" if len(titles) > 3 else ""
            parts.append(f"{domain}: {', '.join(truncated)}{suffix}")

        await log_integration_event(
            integration_type="observer_source",
            name="goals",
            outcome="succeeded",
            details={
                "goal_count": len(goals),
                "domain_count": len(by_domain),
                "scope": scope_kind,
                "service_id": scoped_service,
            },
        )
        return {"active_goals_summary": "; ".join(parts)}

    except Exception as exc:
        await log_integration_event(
            integration_type="observer_source",
            name="goals",
            outcome="failed",
            details={"error": str(exc)},
        )
        logger.exception("Goal source failed")
        return {
            "active_goals_summary": "",
            "observer_source_status": "degraded",
            "observer_source_reason": "goal_read_failed",
        }
