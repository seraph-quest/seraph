"""Native tool for governed self-evolution proposals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from smolagents import tool

from src.approval.runtime import get_current_session_id
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.evolution.engine import (
    TraceStepInput,
    create_evolution_proposal,
    draft_skill_from_trace,
    get_skill_draft,
    require_evolution_operator_authority,
)


@tool
def propose_capability_evolution(
    target_type: str,
    source_path: str,
    objective: str = "",
    observations: str = "",
) -> str:
    """Generate a governed review candidate for a declarative capability asset.

    This direct native-tool entry point has the same human-operator policy as
    the REST route. Service and scheduled principals are denied because an
    evolution proposal changes the future capability surface and must remain
    review-gated.

    Args:
        target_type: One of skill, runbook, starter_pack, or prompt_pack.
        source_path: Existing asset path inside the repo or workspace.
        objective: What the variant should improve.
        observations: Newline-separated friction points or trace observations.

    Returns:
        A short metadata-only proposal receipt with constraint status.
    """
    require_evolution_operator_authority()
    assert_runtime_not_revoked()
    try:
        proposal = create_evolution_proposal(
            target_type,  # type: ignore[arg-type]
            source_path=source_path,
            objective=objective,
            observations=[line.strip() for line in observations.splitlines() if line.strip()],
            authority_check=assert_runtime_not_revoked,
        )
    except RuntimeRevokedError as exc:
        raise RuntimeRevokedError("Operator session was revoked.") from exc
    except ValueError as exc:
        raise ValueError(
            "Evolution candidate is invalid; inspect the authenticated operator receipt."
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            "Evolution operation failed; inspect the authenticated operator receipt."
        ) from exc
    receipt = proposal["receipt"]
    lines = [
        f"status: {proposal['status']}",
        f"target_type: {target_type}",
        f"score: {receipt['score']}",
        f"quality_state: {receipt['quality_state']}",
    ]
    proposal_id = str(receipt.get("proposal_id") or "").strip()
    if proposal_id:
        lines.append(f"proposal_id: {proposal_id}")
    lines.append("constraints:")
    for item in receipt.get("constraints", []):
        lines.append(f"- {item['name']}: {item['status']} ({bool(item.get('blocked'))})")
    lines.append("candidate_content: withheld")
    lines.append("operator_input: withheld")
    lines.append("operator_review_surface: /api/skills/drafts")
    return "\n".join(lines)


def propose_skill_draft_from_trace(
    *,
    trace_id: str,
    skill_name: str,
    description: str,
    steps: Sequence[TraceStepInput | Mapping[str, Any]],
    existing_skill_name: str | None = None,
    required_permissions: Sequence[str] | None = None,
    guardrails: Sequence[str] = (),
    file_name: str | None = None,
) -> dict[str, Any]:
    """Create an authenticated operator-reviewable SKILL.md draft from a completed trace.

    Returns the real ``draft_content``, ``unified_diff``, ``declared_permissions``,
    and ``provenance_trace_id`` strictly to an authenticated human operator
    session, and never auto-activates the skill.
    """
    require_evolution_operator_authority()
    assert_runtime_not_revoked()
    return draft_skill_from_trace(
        trace_id=trace_id,
        skill_name=skill_name,
        description=description,
        steps=steps,
        existing_skill_name=existing_skill_name,
        required_permissions=required_permissions,
        guardrails=guardrails,
        file_name=file_name,
        authority_check=assert_runtime_not_revoked,
    )


def get_authenticated_operator_review_draft(draft_id: str) -> dict[str, Any]:
    """Return the full review payload for one owner-scoped SKILL.md draft."""
    principal = require_evolution_operator_authority()
    assert_runtime_not_revoked()
    session_id = str(get_current_session_id() or principal.session_id or "")
    return get_skill_draft(
        draft_id,
        owner_principal_id=str(principal.principal_id),
        owner_session_id=session_id,
    )
