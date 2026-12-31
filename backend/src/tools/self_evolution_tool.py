"""Native tool for governed self-evolution proposals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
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


@tool
def propose_skill_draft_from_trace_tool(
    trace_id: str,
    skill_name: str,
    description: str,
    steps_json: str,
    existing_skill_name: str = "",
    required_permissions: str = "",
    guardrails: str = "",
    file_name: str = "",
) -> str:
    """Create a PENDING_REVIEW SKILL.md draft from a completed trace (never auto-activates).

    Args:
        trace_id: Safe identifier for the completed trace.
        skill_name: Display name for the drafted skill.
        description: Concise description of what the drafted skill does.
        steps_json: JSON array of step objects (each with tool_name and summary).
        existing_skill_name: Optional name of an existing skill to update.
        required_permissions: Optional comma-separated list of permission names.
        guardrails: Optional newline-separated extra guardrail lines.
        file_name: Optional target skill markdown file name.
    """
    require_evolution_operator_authority()
    assert_runtime_not_revoked()
    try:
        parsed_steps = json.loads(str(steps_json or "[]"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"steps_json must be valid JSON: {exc.msg}") from exc
    if not isinstance(parsed_steps, list):
        raise ValueError("steps_json must decode to a JSON array.")
    perms = [p.strip() for p in str(required_permissions or "").split(",") if p.strip()] or None
    rules = [line.strip() for line in str(guardrails or "").splitlines() if line.strip()]
    draft = draft_skill_from_trace(
        trace_id=str(trace_id or ""),
        skill_name=str(skill_name or ""),
        description=str(description or ""),
        steps=parsed_steps,
        existing_skill_name=str(existing_skill_name or "").strip() or None,
        required_permissions=perms,
        guardrails=rules,
        file_name=str(file_name or "").strip() or None,
        authority_check=assert_runtime_not_revoked,
    )
    return json.dumps(
        {
            "status": draft.get("status", "pending_review"),
            "draft_id": draft.get("draft_id"),
            "skill_name": draft.get("skill_name"),
            "file_name": draft.get("file_name"),
            "provenance_trace_id": draft.get("provenance_trace_id"),
            "declared_permissions": draft.get("declared_permissions", []),
            "auto_activated": False,
            "operator_review_surface": "/api/skills/drafts",
        },
        ensure_ascii=False,
    )


propose_skill_draft_from_trace_tool.name = "propose_skill_draft_from_trace"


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
