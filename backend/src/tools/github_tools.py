"""Bounded read-only GitHub activity tools for chat via the local GitHub integration."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from smolagents import tool  # type: ignore[import-untyped]
from sqlmodel import col, select

from config.settings import settings
from src.approval.runtime import get_current_trust_principal
from src.db import engine as db_engine
from src.db.models import GitHubActivitySource, OperatorIdentity, OperatorSession
from src.integrations.github_activity import (
    GitHubActivityError,
    GitHubActivityService,
    RequestLineage,
)
from src.runtime_plugins.github_seam import available as github_seam_available
from src.security.trust_contract import PrincipalType, TrustPrincipal

_MAX_DAYS = 7
_MAX_ITEMS = 40


def _run(coro):
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def _safe_timezone() -> ZoneInfo:
    try:
        return ZoneInfo(str(getattr(settings, "user_timezone", "UTC") or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _clamp_days(days: Any, *, default: int) -> int:
    try:
        parsed = int(days) if not isinstance(days, bool) else default
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, _MAX_DAYS))


def _operator_principal() -> TrustPrincipal | None:
    principal = get_current_trust_principal()
    if principal is None:
        return None
    principal_type = getattr(principal, "principal_type", None)
    is_operator = (
        principal_type is PrincipalType.OPERATOR
        if isinstance(principal_type, PrincipalType)
        else str(principal_type or "").lower() == PrincipalType.OPERATOR.value
    )
    if (
        not is_operator
        or not bool(getattr(principal, "authenticated", True))
        or bool(getattr(principal, "revoked", False))
        or not str(getattr(principal, "principal_id", "") or "").strip()
    ):
        return None
    return principal


async def _active_operator_source(
    principal: TrustPrincipal | None,
) -> tuple[GitHubActivitySource | None, RequestLineage | None, str | None]:
    """Return the active GitHubActivitySource and lineage for the current operator, or a clear reason."""
    if not github_seam_available():
        return None, None, (
            "GitHub capability seam (seraph.github.v1) is inactive in the runtime. "
            "Enable GitHub support in Settings / Runtime."
        )
    if principal is None:
        return None, None, (
            "GitHub activity is unavailable without an authenticated active operator session. "
            "Connect GitHub Activity in Settings → Accounts → GitHub."
        )
    principal_id = str(principal.principal_id).strip()
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()

    async with db_engine.get_session() as db:
        stmt = (
            select(OperatorSession.id, OperatorSession.operator_identity_id)
            .join(
                OperatorIdentity,
                col(OperatorSession.operator_identity_id) == col(OperatorIdentity.id),
            )
            .where(col(OperatorSession.principal_id) == principal_id)
            .where(col(OperatorSession.revoked_at).is_(None))
            .where(col(OperatorSession.is_bearer_tombstone) == False)  # noqa: E712
            .where(col(OperatorSession.operator_identity_id).is_not(None))
            .where(col(OperatorIdentity.revoked_at).is_(None))
        )
        if operator_session_id:
            stmt = stmt.where(col(OperatorSession.id) == operator_session_id)
        else:
            stmt = stmt.order_by(col(OperatorSession.created_at).desc())
        row = (await db.execute(stmt.limit(1))).first()
        if not row or not row[1]:
            return None, None, (
                "No active enrolled operator identity is bound to this session yet. "
                "Open Settings → Accounts → GitHub to connect GitHub Activity."
            )
        resolved_session_id = str(row[0]).strip()
        identity_id = str(row[1]).strip()
        source = (
            await db.execute(
                select(GitHubActivitySource)
                .where(col(GitHubActivitySource.owner_identity_id) == identity_id)
                .limit(1)
            )
        ).scalars().first()
        if source is None:
            return None, None, (
                "GitHub Activity is not connected yet. Connect it in Settings → Accounts → GitHub "
                "(using your local gh CLI login)."
            )
        db.expunge(source)
    if source.state != "active":
        return None, None, (
            f"GitHub Activity is currently {source.state}. Re-enable it in Settings → Accounts → GitHub."
        )
    if not source.model_context_allowed:
        return None, None, (
            "GitHub Activity is connected, but sharing GitHub items with chat models is disabled. "
            "Enable 'Allow Seraph to include GitHub activity in model context' in Settings → Accounts → GitHub."
        )
    lineage = RequestLineage(
        principal_id=principal_id,
        session_id=resolved_session_id,
        identity_id=identity_id,
    )
    return source, lineage, None


async def _collect_window_items(
    *,
    principal: TrustPrincipal | None,
    days: int,
) -> tuple[GitHubActivitySource | None, str | None, list[dict[str, Any]]]:
    source, lineage, error = await _active_operator_source(principal)
    if error is not None or source is None:
        return None, error, []
    tz = _safe_timezone()
    today = datetime.now(tz).date()
    service = GitHubActivityService()
    collected: list[dict[str, Any]] = []
    for offset in range(days):
        day = today - timedelta(days=offset)
        view = await service.activity_for_day(
            owner_identity_id=source.owner_identity_id,
            report_day=day,
            tz=tz,
        )
        if offset == 0 and view.get("status") == "not_collected":
            try:
                await service.collect_day(
                    owner_identity_id=source.owner_identity_id,
                    report_day=day,
                    tz=tz,
                    trigger="operator",
                    requested_by=lineage,
                )
                view = await service.activity_for_day(
                    owner_identity_id=source.owner_identity_id,
                    report_day=day,
                    tz=tz,
                )
            except GitHubActivityError:
                pass
        for item in view.get("items") or []:
            entry = dict(item)
            entry["_report_date"] = day.isoformat()
            collected.append(entry)
    return source, None, collected


@tool
def github_recent_activity(days: int = 1, repository: str = "") -> str:
    """List your recent GitHub commits, pull requests, reviews, and issues.

    Use this whenever the user asks what they worked on on GitHub, recent PRs/commits,
    or whether their GitHub work aligns with their goals.

    Args:
        days: Number of recent days to inspect (1-7, default 1 for today).
        repository: Optional substring filter (e.g., 'seraph' or 'owner/repo').

    Returns:
        Formatted summary of recent GitHub activity, or setup instructions if not connected.
    """
    clamped_days = _clamp_days(days, default=1)
    repo_filter = (repository or "").strip().lower()
    principal = _operator_principal()
    source, error, items = _run(_collect_window_items(principal=principal, days=clamped_days))
    if error is not None or source is None:
        return error or "GitHub Activity is unavailable."
    if repo_filter:
        items = [
            item for item in items
            if repo_filter in str(item.get("repository") or "").lower()
        ]
    if not items:
        scope_note = f" matching '{repository.strip()}'" if repo_filter else ""
        return (
            f"No GitHub activity recorded for @{source.identity_login} "
            f"over the last {clamped_days} day(s){scope_note}."
        )
    lines = [
        f"GitHub activity for @{source.identity_login} (last {clamped_days} day(s), {len(items)} item(s)):"
    ]
    for item in items[:_MAX_ITEMS]:
        kind = str(item.get("kind") or "activity")
        repo = str(item.get("repository") or "unknown")
        num = f"#{item['number']}" if item.get("number") else ""
        sha = str(item.get("external_id") or "")[:7] if kind == "commit" else ""
        ref = f" ({num or sha})" if (num or sha) else ""
        title = " ".join(str(item.get("title") or "").split())[:140]
        occurred = str(item.get("occurred_at") or item.get("_report_date") or "")[:19]
        lines.append(f"- [{kind}] {repo}{ref}: {title} ({occurred})")
    if len(items) > _MAX_ITEMS:
        lines.append(f"... and {len(items) - _MAX_ITEMS} more item(s).")
    return "\n".join(lines)


@tool
def github_repo_summary(days: int = 7) -> str:
    """Summarize which GitHub repositories had activity recently and the counts per kind.

    Args:
        days: Number of recent days to aggregate across (1-7, default 7).

    Returns:
        Repository-level activity breakdown, or setup instructions if GitHub is not connected.
    """
    clamped_days = _clamp_days(days, default=7)
    principal = _operator_principal()
    source, error, items = _run(_collect_window_items(principal=principal, days=clamped_days))
    if error is not None or source is None:
        return error or "GitHub Activity is unavailable."
    if not items:
        return f"No GitHub repository activity recorded for @{source.identity_login} over the last {clamped_days} day(s)."
    by_repo: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    latest_titles: dict[str, list[str]] = defaultdict(list)
    for item in items:
        repo = str(item.get("repository") or "unknown")
        kind = str(item.get("kind") or "other")
        by_repo[repo][kind] += 1
        title = " ".join(str(item.get("title") or "").split())[:100]
        if title and title not in latest_titles[repo] and len(latest_titles[repo]) < 3:
            latest_titles[repo].append(title)
    sorted_repos = sorted(by_repo.items(), key=lambda pair: sum(pair[1].values()), reverse=True)
    lines = [
        f"GitHub repositories active for @{source.identity_login} over the last {clamped_days} day(s):"
    ]
    for repo, kinds in sorted_repos[:15]:
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(kinds.items()))
        sample = "; ".join(latest_titles[repo])
        lines.append(f"- {repo}: {breakdown}" + (f" — recent: {sample}" if sample else ""))
    return "\n".join(lines)
