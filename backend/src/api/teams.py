"""Operator-gated specialist team roster & validation API (#1322)."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlmodel import desc, select

from src.agent.team_manifest import (
    MAX_TEAM_CHILDREN,
    TeamManifest,
    default_team_manifest,
    validate_team_manifest,
)
from src.agent.team_runner import (
    TeamExecutionError,
    TeamRunRequest,
    team_run_manager,
)
from src.auth.service import require_authenticated_operator
from src.db.engine import get_session
from src.db.models import WorkflowRunState
from src.runtime_plugins.agent_turns import CHILD_TURN_JOB_KIND

logger = logging.getLogger(__name__)
router = APIRouter()

_MAX_LINEAGE_ITEMS = 20


def _extract_child_meta(arguments_json: str | None) -> tuple[str, str]:
    """Read specialist name and preset id from persisted child-turn arguments JSON."""
    if not arguments_json:
        return "", ""
    try:
        parsed = json.loads(arguments_json)
    except (ValueError, TypeError):
        return "", ""
    if not isinstance(parsed, dict):
        return "", ""
    specialist = parsed.get("specialist")
    preset_id = parsed.get("preset_id")
    safe_spec = specialist[:64] if type(specialist) is str else ""
    safe_preset = preset_id[:64] if type(preset_id) is str else ""
    return safe_spec, safe_preset


@router.get("/agent/teams/roster")
async def get_specialist_team_roster(request: Request, response: Response):
    """Return the validated default specialist team, active descriptors, and recent child-turn lineage."""
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    from src.runtime_plugins.profiles import delegation_enabled

    manifest = default_team_manifest()
    validation = validate_team_manifest(manifest)

    enabled = False
    try:
        enabled = bool(delegation_enabled())
    except Exception:
        logger.warning("Could not read delegation_enabled state for team roster", exc_info=True)
        enabled = False

    mcp_descriptors: list[dict[str, str]] = []
    if enabled:
        from src.agent.specialists import list_specialist_descriptors

        try:
            for item in list_specialist_descriptors([]):
                name = str(item.get("name", ""))
                if name.startswith("mcp_"):
                    mcp_descriptors.append(
                        {"name": name[:64], "description": str(item.get("description", ""))[:200]}
                    )
        except Exception:
            logger.warning("Could not enumerate MCP specialist descriptors", exc_info=True)
            mcp_descriptors = []

    lineage: list[dict[str, object]] = []
    async with get_session() as db:
        rows = (
            await db.execute(
                select(WorkflowRunState)
                .where(
                    WorkflowRunState.job_kind == CHILD_TURN_JOB_KIND,
                    WorkflowRunState.owner_principal_id == operator.principal.principal_id,
                    WorkflowRunState.operator_session_id == operator.session_id,
                )
                .order_by(desc(WorkflowRunState.started_at))
                .limit(_MAX_LINEAGE_ITEMS)
            )
        ).scalars().all()
        for row in rows:
            specialist, preset_id = _extract_child_meta(row.arguments_json)
            lineage.append(
                {
                    "run_identity": row.run_identity,
                    "parent_job_id": row.parent_job_id,
                    "specialist": specialist or row.workflow_name[:64],
                    "preset_id": preset_id,
                    "workflow_name": (specialist or row.workflow_name)[:120],
                    "tool_name": (preset_id or row.tool_name or "")[:120],
                    "status": row.status,
                    "started_at": row.started_at.isoformat() if row.started_at else None,
                    "finished_at": row.finished_at.isoformat() if row.finished_at else None,
                }
            )

    return {
        "delegation_enabled": enabled,
        "max_children": MAX_TEAM_CHILDREN,
        "manifest": manifest.model_dump(mode="json"),
        "validation": {
            "valid": validation.valid,
            "issues": list(validation.issues),
            "role_digests": dict(validation.role_digests),
        },
        "mcp_specialists": mcp_descriptors,
        "lineage": lineage,
    }


@router.post("/agent/teams/validate")
async def post_validate_team_manifest(request: Request, body: TeamManifest):
    """Dry-run validate a candidate TeamManifest; persists nothing and grants no authority."""
    require_authenticated_operator(request)
    result = validate_team_manifest(body)
    return {
        "valid": result.valid,
        "issues": list(result.issues),
        "role_digests": dict(result.role_digests),
    }


@router.post("/teams/{team_id}/runs")
async def post_start_specialist_team_run(
    team_id: str,
    body: TeamRunRequest,
    request: Request,
    response: Response,
):
    """Start a bounded, owner-scoped specialist team run on top of P9's manifest (#1322)."""
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await team_run_manager.start_run(
            operator=operator,
            team_id=team_id,
            request=body,
        )
        return result.model_dump(mode="json")
    except TeamExecutionError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, "issues": list(exc.issues)},
        ) from exc


@router.get("/teams/runs")
async def get_list_specialist_team_runs(
    request: Request,
    response: Response,
    limit: int = Query(default=20, ge=1, le=50),
):
    """List recent specialist team runs owned by the authenticated operator."""
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    runs = await team_run_manager.list_runs(operator=operator, limit=limit)
    return {"runs": [run.model_dump(mode="json") for run in runs]}


@router.get("/teams/runs/{run_id}")
async def get_specialist_team_run(
    run_id: str,
    request: Request,
    response: Response,
):
    """Inspect a specialist team run's status, role artifacts, and handoff trace (owner-scoped)."""
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await team_run_manager.get_run(operator=operator, run_id=run_id)
        return result.model_dump(mode="json")
    except TeamExecutionError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc


@router.post("/teams/runs/{run_id}/cancel")
async def post_cancel_specialist_team_run(
    run_id: str,
    request: Request,
    response: Response,
):
    """Cancel an active specialist team run cleanly (owner-scoped)."""
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        result = await team_run_manager.cancel_run(operator=operator, run_id=run_id)
        return result.model_dump(mode="json")
    except TeamExecutionError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message},
        ) from exc
