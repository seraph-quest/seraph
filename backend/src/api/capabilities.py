"""Capability overview API — aggregated tools, skills, workflows, MCP, packs, and starter packs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
import tempfile
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel
from sqlmodel import select

from config.settings import settings
from src.agent.factory import get_base_tools_and_active_skills
from src.approval.runtime import (
    get_current_session_id,
    get_current_trust_principal,
    reset_runtime_context,
    set_runtime_context,
)
from src.api.catalog import (
    catalog_skill_by_name,
    install_catalog_item_by_name,
    load_catalog_items,
    require_catalog_install_approval,
)
from src.auth.service import AuthenticatedOperator, bind_operator_principal
from src.audit.runtime import log_integration_event
from src.db.engine import get_session as get_db
from src.db.models import UserProfile
from src.extensions.capability_contract import build_native_tool_contract
from src.extensions.lifecycle import get_extension, list_extensions
from src.extensions.registry import ExtensionRegistry, bundled_manifest_root, default_manifest_roots_for_workspace
from src.extensions.source_capabilities import list_source_capability_inventory
from src.extensions.source_operations import (
    build_source_review_plan,
    build_source_report_plan,
    build_source_mutation_plan,
    collect_source_evidence_bundle,
    list_source_adapter_inventory,
)
from src.extensions.workspace_package import save_workspace_contribution
from src.observer.manager import context_manager
from src.native_tools.registry import TOOL_METADATA, get_tool_metadata
from src.runbooks.manager import runbook_manager
from src.skills.manager import skill_manager
from src.starter_packs.manager import StarterPackManager, starter_pack_manager
from src.runtime_plugins.external_adapters import MCPCapabilityUnavailable, evaluate as external_adapters_block
from src.tools.mcp_manager import mcp_manager
from src.tools.policy import (
    MCP_POLICY_MODES,
    TOOL_POLICY_MODES,
    get_current_mcp_policy_mode,
    get_current_tool_policy_mode,
    get_tool_execution_boundaries,
    get_tool_risk_level,
    is_tool_allowed,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.workflows.manager import workflow_manager
from src.workflows.loader import scan_workflow_paths, scan_workflows, sanitize_workflow_name
from src.guardian.source_watch import source_watch_router
from src.extensions.github_followthrough import github_followthrough_router
from src.integrations.project_source import project_source_router
from src.integrations.github_activity import github_activity_router
from src.workflows.repo_publication import router as repo_publication_router
from src.workflows.routines import routine_router

router = APIRouter()
router.include_router(source_watch_router)
router.include_router(github_followthrough_router)
router.include_router(project_source_router)
router.include_router(github_activity_router)
router.include_router(repo_publication_router)
router.include_router(routine_router)

_DEFAULTS_DIR = os.path.join(os.path.dirname(__file__), "../defaults")
_BUNDLED_CORE_CAPABILITIES_DIR = os.path.join(_DEFAULTS_DIR, "extensions", "core-capabilities")
_LOW_RISK_AUTOREPAIR_ACTION_TYPES = {
    "toggle_skill",
    "toggle_workflow",
}
_BOOTSTRAP_ACTION_PRIORITY = {
    "install_catalog_item": 0,
    "toggle_skill": 1,
    "toggle_workflow": 2,
    "toggle_mcp_server": 3,
    "activate_starter_pack": 4,
    "set_mcp_policy": 5,
    "set_tool_policy": 6,
}


@router.get("/capabilities/source-surfaces")
async def source_surfaces():
    inventory = list_source_capability_inventory()
    adapter_inventory = list_source_adapter_inventory(inventory)
    return {
        **inventory,
        "adapter_summary": adapter_inventory["summary"],
        "adapters": adapter_inventory["adapters"],
        "selection_rules": adapter_inventory["selection_rules"],
    }


@router.get("/capabilities/source-adapters")
async def source_adapters():
    inventory = list_source_capability_inventory()
    return list_source_adapter_inventory(inventory)


def _ensure_workflow_manager_workspace_extensions_loaded() -> None:
    workflows_dir = workflow_manager._workflows_dir or os.path.join(settings.workspace_dir, "workflows")
    manifest_roots = list(workflow_manager._manifest_roots or [])
    changed = not bool(workflow_manager._workflows_dir)
    for root in default_manifest_roots_for_workspace(settings.workspace_dir):
        if root not in manifest_roots:
            manifest_roots.append(root)
            changed = True
    if changed:
        workflow_manager.init(workflows_dir, manifest_roots=manifest_roots)


class CapabilityBootstrapRequest(BaseModel):
    target_type: str
    name: str


class SourceEvidenceRequest(BaseModel):
    contract: str
    source: str = ""
    query: str = ""
    url: str = ""
    ref: str = ""
    session_id: str = ""
    owner_session_id: str = ""
    max_results: int = 5


class SourceReviewPlanRequest(BaseModel):
    intent: str
    focus: str = ""
    goal_context: str = ""
    time_window: str = ""
    source: str = ""
    url: str = ""


class SourceMutationPlanRequest(BaseModel):
    contract: str
    source: str = ""
    action_kind: str = ""
    action_summary: str = ""
    target_reference: str = ""
    fields: list[str] = []


class SourceReportPlanRequest(BaseModel):
    intent: str
    focus: str = ""
    goal_context: str = ""
    time_window: str = ""
    source: str = ""
    target_reference: str = ""
    publish_action_kind: str = ""
    publish_contract: str = ""


class WorkflowDraftRequest(BaseModel):
    content: str


def _require_authenticated_capability_operator(request: Request) -> AuthenticatedOperator:
    """Require middleware-bound operator authority for capability execution."""
    operator = getattr(request.state, "operator", None)
    principal = getattr(operator, "principal", None)
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    session_id = str(getattr(operator, "session_id", "") or "").strip()
    principal_type = getattr(getattr(principal, "principal_type", None), "value", None) or str(
        getattr(principal, "principal_type", "") or ""
    ).strip()
    principal_session_id = str(getattr(principal, "session_id", "") or "").strip()
    grants = {str(getattr(grant, "value", grant)) for grant in getattr(principal, "grants", ())}
    if (
        not isinstance(operator, AuthenticatedOperator)
        or principal is None
        or principal_type != PrincipalType.OPERATOR.value
        or not bool(getattr(principal, "authenticated", False))
        or bool(getattr(principal, "revoked", False))
        or not principal_id
        or not session_id
        or principal_session_id != session_id
        or AuthorityGrant.CAPABILITY_EXECUTE.value not in grants
    ):
        raise HTTPException(status_code=401, detail={"code": "authentication_required"})
    return operator


@router.post("/capabilities/source-evidence")
async def source_evidence(
    req: SourceEvidenceRequest,
    request: Request,
    x_seraph_session_id: str | None = Header(default=None),
):
    operator = _require_authenticated_capability_operator(request)
    authenticated_session_id = operator.session_id
    requested_session_id = (x_seraph_session_id or "").strip()
    active_session_id = authenticated_session_id
    if requested_session_id and requested_session_id != authenticated_session_id:
        return {
            "status": "failed",
            "request": {
                "contract": req.contract,
                "source": req.source,
                "query": req.query,
                "url": req.url,
                "ref": req.ref,
                "session_id": req.session_id,
                "owner_session_id": req.owner_session_id,
                "max_results": req.max_results,
            },
            "adapter": None,
            "items": [],
            "warnings": ["source evidence session header does not match the authenticated operator session."],
            "next_best_sources": [],
            "summary": {"item_count": 0, "contract": req.contract},
        }
    existing_session_id = get_current_session_id()
    if existing_session_id and active_session_id and existing_session_id != active_session_id:
        return {
            "status": "failed",
            "request": {
                "contract": req.contract,
                "source": req.source,
                "query": req.query,
                "url": req.url,
                "ref": req.ref,
                "session_id": req.session_id,
                "owner_session_id": req.owner_session_id,
                "max_results": req.max_results,
            },
            "adapter": None,
            "items": [],
            "warnings": ["source evidence session header does not match the active runtime session."],
            "next_best_sources": [],
            "summary": {"item_count": 0, "contract": req.contract},
        }

    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        try:
            return collect_source_evidence_bundle(
                contract=req.contract,
                source=req.source,
                query=req.query,
                url=req.url,
                ref=req.ref,
                session_id=req.session_id,
                owner_session_id=req.owner_session_id,
                max_results=req.max_results,
            )
        except MCPCapabilityUnavailable as exc:
            # #1331: a managed-connector read while the MCP seam is not active
            # answers the seam's shared typed 503 (before the 403 branch: it is a
            # PermissionError too).
            from src.runtime_plugins.capability_seams import blocked_body
            raise HTTPException(status_code=503,
                                detail=blocked_body(exc.block, authenticated=True)["detail"]) from exc
        except PermissionError as exc:
            raise HTTPException(
                status_code=403,
                detail={"code": "source_evidence_authority_denied", "reason": str(exc)},
            ) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/capabilities/source-review-plan")
async def source_review_plan(req: SourceReviewPlanRequest):
    return build_source_review_plan(
        intent=req.intent,
        focus=req.focus,
        goal_context=req.goal_context,
        time_window=req.time_window,
        source=req.source,
        url=req.url,
    )


@router.post("/capabilities/source-report-plan")
async def source_report_plan(req: SourceReportPlanRequest):
    return build_source_report_plan(
        intent=req.intent,
        focus=req.focus,
        goal_context=req.goal_context,
        time_window=req.time_window,
        source=req.source,
        target_reference=req.target_reference,
        publish_action_kind=req.publish_action_kind,
        publish_contract=req.publish_contract,
    )


@router.post("/capabilities/source-mutation-plan")
async def source_mutation_plan(req: SourceMutationPlanRequest):
    return build_source_mutation_plan(
        contract=req.contract,
        source=req.source,
        action_kind=req.action_kind,
        action_summary=req.action_summary,
        target_reference=req.target_reference,
        fields=req.fields,
    )


def _load_starter_packs() -> list[dict[str, Any]]:
    packs = starter_pack_manager.list_packs()
    if packs or starter_pack_manager.is_initialized():
        return packs
    fallback_manager = StarterPackManager()
    fallback_manager.init(
        os.path.join(settings.workspace_dir, "starter-packs.json"),
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
    )
    bundled_packs = fallback_manager.list_packs()
    return [
        {
            "name": pack["name"],
            "label": pack["label"],
            "description": pack["description"],
            "skills": list(pack.get("skills", [])),
            "workflows": list(pack.get("workflows", [])),
            "install_items": list(pack.get("install_items", [])),
            "sample_prompt": pack.get("sample_prompt", ""),
            "file_path": pack.get("file_path", ""),
            "source": pack.get("source", "manifest"),
            "extension_id": pack.get("extension_id"),
        }
        for pack in bundled_packs
    ]


def _load_explicit_runbooks() -> list[dict[str, Any]]:
    return runbook_manager.list_runbooks()


async def _persist_runtime_mode(column: str, mode: str) -> None:
    async with get_db() as db:
        result = await db.execute(select(UserProfile).where(UserProfile.id == "singleton"))
        profile = result.scalars().first()
        if profile is None:
            profile = UserProfile(id="singleton")
        setattr(profile, column, mode)
        profile.updated_at = datetime.now(timezone.utc)
        db.add(profile)


async def _set_tool_policy_mode(mode: str) -> bool:
    if mode not in TOOL_POLICY_MODES:
        return False
    context_manager.update_tool_policy_mode(mode)
    await _persist_runtime_mode("tool_policy_mode", mode)
    return True


async def _set_mcp_policy_mode(mode: str) -> bool:
    if mode not in MCP_POLICY_MODES:
        return False
    context_manager.update_mcp_policy_mode(mode)
    await _persist_runtime_mode("mcp_policy_mode", mode)
    return True


def _bundled_workflow_source_by_name(name: str) -> str | None:
    registry = ExtensionRegistry(
        manifest_roots=[bundled_manifest_root()],
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    )
    contribution_paths = [
        str(resolved_path)
        for contribution in registry.snapshot().list_contributions("workflows")
        if isinstance((resolved_path := contribution.metadata.get("resolved_path")), str) and resolved_path
    ]
    workflows, _ = scan_workflow_paths(contribution_paths)
    for workflow in workflows:
        if workflow.name == name:
            return workflow.file_path
    return None


def _ensure_bundled_workflow_available(name: str) -> bool:
    if workflow_manager.get_workflow(name) is not None:
        return True
    workflow_manager.reload()
    if workflow_manager.get_workflow(name) is not None:
        return True
    source = _bundled_workflow_source_by_name(name)
    if not source or not os.path.isfile(source):
        return False
    destination_dir = (
        workflow_manager._workflows_dir
        if getattr(workflow_manager, "_workflows_dir", "")
        else os.path.join(settings.workspace_dir, "workflows")
    )
    manifest_roots = list(getattr(workflow_manager, "_manifest_roots", []) or [])
    if not manifest_roots:
        manifest_roots = default_manifest_roots_for_workspace(settings.workspace_dir)
    bundled_root = bundled_manifest_root()
    if bundled_root not in manifest_roots:
        manifest_roots.append(bundled_root)
    os.makedirs(destination_dir, exist_ok=True)
    workflow_manager.init(
        destination_dir,
        manifest_roots=manifest_roots,
    )
    return workflow_manager.get_workflow(name) is not None


def _skill_status_map(available_tool_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    tool_set = set(available_tool_names)
    skills: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for skill in skill_manager.list_skills():
        missing_tools = [
            tool_name
            for tool_name in skill.get("requires_tools", [])
            if tool_name not in tool_set
        ]
        enabled = bool(skill.get("enabled", False))
        if not enabled:
            availability = "disabled"
        elif missing_tools:
            availability = "blocked"
        else:
            availability = "ready"
        enriched = {
            **skill,
            "availability": availability,
            "missing_tools": missing_tools,
        }
        skills.append(enriched)
        by_name[str(skill["name"])] = enriched
    return skills, by_name


def _workflow_draft(workflow: dict[str, Any]) -> str:
    inputs = []
    for input_name, spec in (workflow.get("inputs") or {}).items():
        if not isinstance(spec, dict):
            continue
        default = spec.get("default")
        if input_name == "file_path" and not default:
            default = "notes/output.md"
        if default is None or default == "":
            default = f"<{input_name}>"
        inputs.append(f'{input_name}={json.dumps(default)}')
    if inputs:
        return f'Run workflow "{workflow["name"]}" with {", ".join(inputs)}.'
    return f'Run workflow "{workflow["name"]}".'


def _workflow_blocking_reasons(workflow: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    availability = str(workflow.get("availability") or "unknown")
    if availability == "disabled":
        reasons.append("workflow disabled")
    for skill_name in workflow.get("missing_skills", []) or []:
        reasons.append(f"missing skill: {skill_name}")
    for tool_name in workflow.get("blocked_skill_tools", []) or []:
        reasons.append(f"blocked skill tool: {tool_name}")
    for tool_name in workflow.get("missing_tools", []) or []:
        reasons.append(f"missing tool: {tool_name}")
    return reasons


def _starter_pack_blocking_reasons(pack: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    for item_name in pack.get("missing_install_items", []) or []:
        item = str(item_name or "").strip()
        if item:
            reasons.append(f"missing install item: {item}")
    for blocked in pack.get("blocked_skills", []) or []:
        if not isinstance(blocked, dict):
            continue
        name = str(blocked.get("name") or "unknown")
        availability = str(blocked.get("availability") or "missing")
        if availability == "disabled":
            reasons.append(f"skill disabled: {name}")
        for tool_name in blocked.get("missing_tools", []) or []:
            reasons.append(f"skill {name} missing tool: {tool_name}")
    for blocked in pack.get("blocked_workflows", []) or []:
        if not isinstance(blocked, dict):
            continue
        name = str(blocked.get("name") or "unknown")
        availability = str(blocked.get("availability") or "missing")
        if availability == "disabled":
            reasons.append(f"workflow disabled: {name}")
        for skill_name in blocked.get("missing_skills", []) or []:
            reasons.append(f"workflow {name} missing skill: {skill_name}")
        for tool_name in blocked.get("missing_tools", []) or []:
            reasons.append(f"workflow {name} missing tool: {tool_name}")
    return reasons


def _suggested_tool_policy_mode(blocked_reason: str | None) -> str | None:
    if blocked_reason == "tool_policy_safe":
        return "balanced"
    if blocked_reason == "tool_policy_balanced":
        return "full"
    return None


def _next_tool_policy_mode(current_mode: str) -> str | None:
    if current_mode == "safe":
        return "balanced"
    if current_mode == "balanced":
        return "full"
    return None


def _recommended_tool_policy_mode(*, current_mode: str, blocked_reason: str | None) -> str | None:
    return _suggested_tool_policy_mode(blocked_reason) or _next_tool_policy_mode(current_mode)


def _starter_pack_index() -> dict[str, dict[str, Any]]:
    return {
        str(pack["name"]): pack
        for pack in _load_starter_packs()
        if isinstance(pack, dict) and isinstance(pack.get("name"), str)
    }


def _starter_pack_activation_would_change_state(
    pack: dict[str, Any],
    *,
    skills_by_name: dict[str, dict[str, Any]],
    workflows_by_name: dict[str, dict[str, Any]],
) -> bool:
    for skill_name in pack.get("skills", []):
        skill = skills_by_name.get(str(skill_name))
        if skill is None or not bool(skill.get("enabled", False)):
            return True
    for workflow_name in pack.get("workflows", []):
        workflow = workflows_by_name.get(str(workflow_name))
        if workflow is None or not bool(workflow.get("enabled", False)):
            return True
    return False


def _starter_pack_install_item_statuses(
    pack: dict[str, Any],
    *,
    catalog_skills: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if catalog_skills is None:
        catalog_skills = catalog_skill_by_name()
    mcp_status = {
        str(server["name"]): server
        for server in _mcp_status_list(get_current_mcp_policy_mode())
    }
    statuses: list[dict[str, Any]] = []
    for item_name in [str(item) for item in pack.get("install_items", [])]:
        if item_name in catalog_skills:
            statuses.append({
                "name": item_name,
                "type": "skill",
                "installed": skill_manager.get_skill(item_name) is not None,
                "availability": (
                    "ready"
                    if skill_manager.get_skill(item_name) is not None
                    else "missing"
                ),
            })
            continue
        server = mcp_status.get(item_name)
        statuses.append({
            "name": item_name,
            "type": "mcp_server",
            "installed": server is not None,
            "availability": str(server.get("availability")) if server is not None else "missing",
            "blocked_reason": None if server is None else server.get("blocked_reason"),
        })
    return statuses


def _explicit_runbook_entries(
    explicit_runbooks: list[dict[str, Any]],
    *,
    workflows_by_name: dict[str, dict[str, Any]],
    starter_packs_by_name: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    entries: list[dict[str, Any]] = []
    referenced_workflows: set[str] = set()
    referenced_starter_packs: set[str] = set()

    for runbook in explicit_runbooks:
        runbook_id = str(runbook.get("id") or "").strip()
        title = str(runbook.get("title") or "").strip()
        summary = str(runbook.get("summary") or "").strip()
        if not runbook_id or not title or not summary:
            continue

        workflow_name = str(runbook.get("workflow") or "").strip() or None
        starter_pack_name = str(runbook.get("starter_pack") or "").strip() or None
        command = str(runbook.get("command") or "").strip() or None

        availability = "ready"
        blocking_reasons: list[str] = []
        recommended_actions: list[dict[str, Any]] = []
        parameter_schema: dict[str, Any] = {}
        risk_level = "low"
        execution_boundaries: list[str] = ["advisory"]
        action: dict[str, Any] | None = None

        if workflow_name is not None:
            referenced_workflows.add(workflow_name)
            workflow = workflows_by_name.get(workflow_name)
            if workflow is None:
                availability = "blocked"
                blocking_reasons = [f"missing workflow: {workflow_name}"]
            else:
                availability = str(workflow.get("availability") or "unknown")
                blocking_reasons = _workflow_blocking_reasons(workflow)
                recommended_actions = [
                    item for item in workflow.get("recommended_actions", []) or []
                    if isinstance(item, dict)
                ]
                parameter_schema = workflow.get("inputs", {}) if isinstance(workflow.get("inputs"), dict) else {}
                risk_level = str(workflow.get("risk_level") or "unknown")
                execution_boundaries = [
                    str(value)
                    for value in workflow.get("execution_boundaries", []) or []
                    if isinstance(value, str)
                ]
                action = {"type": "draft_workflow", "label": "Draft workflow", "name": workflow_name}
                if command is None:
                    command = _workflow_draft(workflow)
        elif starter_pack_name is not None:
            referenced_starter_packs.add(starter_pack_name)
            pack = starter_packs_by_name.get(starter_pack_name)
            if pack is None:
                availability = "blocked"
                blocking_reasons = [f"missing starter pack: {starter_pack_name}"]
                risk_level = "medium"
                execution_boundaries = ["capability_activation"]
            else:
                availability = str(pack.get("availability") or "unknown")
                blocking_reasons = _starter_pack_blocking_reasons(pack)
                recommended_actions = [
                    item for item in pack.get("recommended_actions", []) or []
                    if isinstance(item, dict)
                ]
                risk_level = "medium"
                execution_boundaries = ["capability_activation"]
                action = {"type": "activate_starter_pack", "label": "Activate pack", "name": starter_pack_name}
                if command is None:
                    command = str(pack.get("sample_prompt") or "").strip() or None
        else:
            action = (
                {"type": "draft_message", "label": "Use runbook", "content": command}
                if command is not None
                else None
            )

        entries.append({
            "id": runbook_id,
            "name": runbook_id,
            "label": title,
            "description": summary,
            "source": "extension_runbook",
            "starter_pack_name": starter_pack_name,
            "command": command,
            "availability": availability,
            "blocking_reasons": blocking_reasons,
            "recommended_actions": recommended_actions,
            "parameter_schema": parameter_schema,
            "risk_level": risk_level,
            "execution_boundaries": execution_boundaries,
            "action": action,
            "file_path": runbook.get("file_path"),
            "extension_id": runbook.get("extension_id"),
        })

    return entries, referenced_workflows, referenced_starter_packs


def _recommended_actions(
    *,
    skills_by_name: dict[str, dict[str, Any]],
    workflows_by_name: dict[str, dict[str, Any]],
    starter_packs: list[dict[str, Any]],
    explicit_runbooks: list[dict[str, Any]],
    native_tools: list[dict[str, Any]],
    mcp_servers: list[dict[str, Any]],
    tool_mode: str,
    catalog: dict[str, list[dict[str, Any]]] | None = None,
    catalog_skills: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    tool_status = {str(tool["name"]): tool for tool in native_tools}
    starter_pack_index = _starter_pack_index()
    if catalog is None:
        catalog = load_catalog_items()
    if catalog_skills is None:
        catalog_skills = catalog_skill_by_name(catalog)
    catalog_items: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []
    seen_recommendations: set[str] = set()

    def add_recommendation(item: dict[str, Any]) -> None:
        key = str(item.get("id") or item.get("label") or len(recommendations))
        if key in seen_recommendations:
            return
        seen_recommendations.add(key)
        recommendations.append(item)

    for skill in catalog.get("skills", []):
        if not isinstance(skill, dict) or not isinstance(skill.get("name"), str):
            continue
        name = str(skill["name"])
        installed = name in skills_by_name
        missing_tools = [
            tool_name
            for tool_name in skill.get("requires_tools", [])
            if tool_name not in tool_status
        ]
        catalog_items.append({
            "name": name,
            "type": "skill",
            "description": skill.get("description", ""),
            "category": skill.get("category", ""),
            "bundled": bool(skill.get("bundled", False)),
            "installed": installed,
            "missing_tools": missing_tools,
            "recommended_actions": (
                []
                if installed
                else [{"type": "install_catalog_item", "label": "Install skill", "name": name}]
            ),
        })
        if not installed and bool(skill.get("bundled", False)):
            add_recommendation({
                "id": f"catalog-skill:{name}",
                "label": f"Install skill {name}",
                "description": skill.get("description", ""),
                "action": {"type": "install_catalog_item", "label": "Install skill", "name": name},
            })

    mcp_status = {str(server["name"]): server for server in mcp_servers}
    for server in catalog.get("mcp_servers", []):
        if not isinstance(server, dict) or not isinstance(server.get("name"), str):
            continue
        name = str(server["name"])
        installed = name in mcp_status
        catalog_items.append({
            "name": name,
            "type": "mcp_server",
            "description": server.get("description", ""),
            "category": server.get("category", ""),
            "bundled": bool(server.get("bundled", False)),
            "installed": installed,
            "missing_tools": [],
            "recommended_actions": (
                []
                if installed
                else [{"type": "install_catalog_item", "label": "Install MCP server", "name": name}]
            ),
        })
        if not installed:
            add_recommendation({
                "id": f"catalog-mcp:{name}",
                "label": f"Install MCP server {name}",
                "description": server.get("description", ""),
                "action": {"type": "install_catalog_item", "label": "Install MCP server", "name": name},
            })

    for extension in catalog.get("extension_packages", []):
        if not isinstance(extension, dict):
            continue
        catalog_id = str(extension.get("catalog_id") or "").strip()
        display_name = str(extension.get("name") or catalog_id or "extension-pack").strip()
        if not catalog_id:
            continue
        installed = bool(extension.get("installed"))
        update_available = bool(extension.get("update_available"))
        status = str(extension.get("status") or "ready")
        action_label = "Update pack" if installed and update_available else "Install pack"
        recommended_actions = (
            []
            if status != "ready" or (installed and not update_available)
            else [{"type": "install_catalog_item", "label": action_label, "name": catalog_id}]
        )
        catalog_items.append({
            "name": display_name,
            "catalog_id": catalog_id,
            "type": "extension_pack",
            "description": extension.get("description", ""),
            "category": extension.get("category", ""),
            "bundled": bool(extension.get("bundled", False)),
            "installed": installed,
            "update_available": update_available,
            "version": extension.get("version"),
            "version_line": extension.get("version_line"),
            "installed_version": extension.get("installed_version"),
            "compatibility": extension.get("compatibility"),
            "publisher": extension.get("publisher"),
            "trust": extension.get("trust"),
            "contribution_types": list(extension.get("contribution_types") or []),
            "status": status,
            "doctor_ok": bool(extension.get("doctor_ok", status == "ready")),
            "issues": list(extension.get("issues") or []),
            "load_errors": list(extension.get("load_errors") or []),
            "diagnostics_summary": extension.get("diagnostics_summary"),
            "recommended_actions": recommended_actions,
        })
        if status != "ready" or (installed and not update_available):
            continue
        add_recommendation({
            "id": f"catalog-extension:{catalog_id}",
            "label": f"{action_label} {display_name}",
            "description": str(extension.get("description") or ""),
            "action": {
                "type": "install_catalog_item",
                "label": action_label,
                "name": catalog_id,
            },
        })

    for workflow_name, workflow in workflows_by_name.items():
        for missing_skill in workflow.get("missing_skills", []):
            if missing_skill in skills_by_name:
                continue
            catalog_skill = catalog_skills.get(str(missing_skill))
            if catalog_skill is None:
                continue
            add_recommendation({
                "id": f"catalog-skill:{missing_skill}",
                "label": f"Install skill {missing_skill}",
                "description": catalog_skill.get("description", ""),
                "action": {"type": "install_catalog_item", "label": "Install skill", "name": missing_skill},
            })
        pack = next(
            (
                item
                for item in starter_pack_index.values()
                if workflow_name in [str(value) for value in item.get("workflows", [])]
            ),
            None,
        )
        if (
            workflow.get("availability") == "blocked"
            and pack is not None
            and _starter_pack_activation_would_change_state(
                pack,
                skills_by_name=skills_by_name,
                workflows_by_name=workflows_by_name,
            )
        ):
            add_recommendation({
                "id": f"starter-pack:{pack['name']}",
                "label": f"Activate {pack.get('label', pack['name'])}",
                "description": pack.get("description", ""),
                "action": {
                    "type": "activate_starter_pack",
                    "label": "Activate pack",
                    "name": pack["name"],
                },
            })
        for missing_tool in workflow.get("missing_tools", []):
            blocked_tool = tool_status.get(str(missing_tool))
            suggested_mode = _recommended_tool_policy_mode(
                current_mode=tool_mode,
                blocked_reason=None if blocked_tool is None else blocked_tool.get("blocked_reason"),
            )
            if suggested_mode is not None:
                add_recommendation({
                    "id": f"tool-policy:{missing_tool}:{suggested_mode}",
                    "label": f"Allow {missing_tool}",
                    "description": f"Change tool policy to {suggested_mode} so {workflow_name} can run.",
                    "action": {
                        "type": "set_tool_policy",
                        "label": f"Set tool policy to {suggested_mode}",
                        "mode": suggested_mode,
                    },
                })

    packs_by_name = {
        str(pack["name"]): pack
        for pack in starter_packs
        if isinstance(pack, dict) and isinstance(pack.get("name"), str)
    }
    runbooks, explicit_workflow_refs, explicit_starter_pack_refs = _explicit_runbook_entries(
        explicit_runbooks,
        workflows_by_name=workflows_by_name,
        starter_packs_by_name=packs_by_name,
    )
    for pack_name, pack in packs_by_name.items():
        if pack_name in explicit_starter_pack_refs:
            continue
        sample_prompt = str(pack.get("sample_prompt") or "").strip()
        if not sample_prompt:
            continue
        runbooks.append({
            "id": f"starter-pack:{pack_name}",
            "name": pack_name,
            "label": str(pack.get("label") or pack_name),
            "description": pack.get("description", ""),
            "source": "starter_pack",
            "command": sample_prompt,
            "availability": pack.get("availability", "blocked"),
            "blocking_reasons": _starter_pack_blocking_reasons(pack),
            "recommended_actions": pack.get("recommended_actions", []),
            "parameter_schema": {},
            "risk_level": "medium",
            "execution_boundaries": ["capability_activation"],
            "action": {"type": "activate_starter_pack", "label": "Activate pack", "name": pack_name},
        })

    for workflow in workflows_by_name.values():
        if str(workflow["name"]) in explicit_workflow_refs:
            continue
        if not bool(workflow.get("user_invocable", False)):
            continue
        runbooks.append({
            "id": f"workflow:{workflow['name']}",
            "name": workflow["name"],
            "label": f"Run {workflow['name']}",
            "description": workflow.get("description", ""),
            "source": "workflow",
            "command": _workflow_draft(workflow),
            "availability": workflow.get("availability", "blocked"),
            "blocking_reasons": _workflow_blocking_reasons(workflow),
            "recommended_actions": workflow.get("recommended_actions", []),
            "parameter_schema": workflow.get("inputs", {}),
            "risk_level": workflow.get("risk_level", "high"),
            "execution_boundaries": workflow.get("execution_boundaries", []),
            "action": {"type": "draft_workflow", "label": "Draft workflow", "name": workflow["name"]},
        })

    return catalog_items, recommendations, runbooks


def _starter_pack_recommended_actions(
    pack: dict[str, Any],
    *,
    skills_by_name: dict[str, dict[str, Any]],
    native_tools: list[dict[str, Any]],
    tool_mode: str,
    workflows_by_name: dict[str, dict[str, Any]],
    catalog_skills: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    if catalog_skills is None:
        catalog_skills = catalog_skill_by_name()
    seen_install_items: set[str] = set()
    if pack.get("availability") != "ready" and _starter_pack_activation_would_change_state(
        pack,
        skills_by_name=skills_by_name,
        workflows_by_name=workflows_by_name,
    ):
        actions.append({
            "type": "activate_starter_pack",
            "label": "Activate pack",
            "name": pack["name"],
        })
    for install_item in pack.get("install_item_statuses", []) or []:
        if not isinstance(install_item, dict):
            continue
        install_name = str(install_item.get("name") or "")
        if (
            not install_name
            or install_name in seen_install_items
            or bool(install_item.get("installed"))
        ):
            continue
        seen_install_items.add(install_name)
        actions.append({
            "type": "install_catalog_item",
            "label": f"Install {install_name}",
            "name": install_name,
            "target": str(install_item.get("type") or "item"),
        })

    tool_status = {str(tool["name"]): tool for tool in native_tools}
    seen_tool_modes: set[tuple[str, str]] = set()
    for blocked in [*pack.get("blocked_skills", []), *pack.get("blocked_workflows", [])]:
        if not isinstance(blocked, dict):
            continue
        blocked_name = str(blocked.get("name") or "")
        if blocked_name and str(blocked.get("availability") or "missing") == "missing":
            catalog_skill = catalog_skills.get(blocked_name)
            if catalog_skill is not None:
                actions.append({
                    "type": "install_catalog_item",
                    "label": f"Install {blocked_name}",
                    "name": blocked_name,
                })
        for missing_tool in blocked.get("missing_tools", []) or []:
            blocked_tool = tool_status.get(str(missing_tool))
            suggested_mode = _recommended_tool_policy_mode(
                current_mode=tool_mode,
                blocked_reason=None if blocked_tool is None else blocked_tool.get("blocked_reason"),
            )
            if suggested_mode is None:
                continue
            key = (str(missing_tool), suggested_mode)
            if key in seen_tool_modes:
                continue
            seen_tool_modes.add(key)
            actions.append({
                "type": "set_tool_policy",
                "label": f"Allow {missing_tool}",
                "mode": suggested_mode,
            })
    return actions


async def _activate_starter_pack_by_name(
    name: str,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    pack = next((item for item in _load_starter_packs() if item.get("name") == name), None)
    if pack is None:
        raise HTTPException(status_code=404, detail=f"Starter pack '{name}' not found")

    changed_skills: list[str] = []
    changed_workflows: list[str] = []
    installed_catalog_items: list[dict[str, Any]] = []
    missing_entries: list[str] = []

    install_item_names = [str(item) for item in pack.get("install_items", [])]
    approval_session_kwargs = {"session_id": session_id} if session_id else {}
    for item_name in install_item_names:
        await require_catalog_install_approval(
            item_name,
            consume=False,
            **approval_session_kwargs,
        )

    for item_name in install_item_names:
        await require_catalog_install_approval(item_name, **approval_session_kwargs)
        install_result = install_catalog_item_by_name(item_name)
        if install_result["ok"] or install_result["status"] == "already_installed":
            installed_catalog_items.append({
                "name": item_name,
                "type": install_result["type"],
                "status": "installed",
            })
            continue
        if install_result["status"] != "already_installed":
            missing_entries.append(f"{install_result['type']}:{item_name}")

    for skill_name in pack.get("skills", []):
        if skill_manager.get_skill(skill_name) is None:
            install_result = install_catalog_item_by_name(str(skill_name))
            if not install_result["ok"] and install_result["status"] != "already_installed":
                missing_entries.append(f"skill:{skill_name}")
                continue
        if skill_manager.enable(str(skill_name)):
            changed_skills.append(str(skill_name))
        else:
            missing_entries.append(f"skill:{skill_name}")

    for workflow_name in pack.get("workflows", []):
        if workflow_manager.get_workflow(str(workflow_name)) is None:
            if not _ensure_bundled_workflow_available(str(workflow_name)):
                missing_entries.append(f"workflow:{workflow_name}")
                continue
        if workflow_manager.enable(str(workflow_name)):
            changed_workflows.append(str(workflow_name))
        else:
            missing_entries.append(f"workflow:{workflow_name}")

    overview_after = _build_capability_overview()
    pack_after = next(
        (item for item in overview_after.get("starter_packs", []) if item.get("name") == name),
        None,
    )
    post_activation_issues: list[str] = []
    if isinstance(pack_after, dict) and pack_after.get("availability") != "ready":
        post_activation_issues.extend(
            f"install_item:{item_name}"
            for item_name in pack_after.get("missing_install_items", [])
            if f"install_item:{item_name}" not in missing_entries
        )
        post_activation_issues.extend(
            f"skill:{item.get('name')}"
            for item in pack_after.get("blocked_skills", [])
            if isinstance(item, dict)
            and item.get("name")
            and f"skill:{item.get('name')}" not in missing_entries
        )
        post_activation_issues.extend(
            f"workflow:{item.get('name')}"
            for item in pack_after.get("blocked_workflows", [])
            if isinstance(item, dict)
            and item.get("name")
            and f"workflow:{item.get('name')}" not in missing_entries
        )
    missing_entries.extend(post_activation_issues)

    await log_integration_event(
        integration_type="starter_pack",
        name=str(name),
        outcome="succeeded" if not missing_entries else "degraded",
        details={
        "installed_catalog_items": installed_catalog_items,
        "enabled_skills": changed_skills,
        "enabled_workflows": changed_workflows,
        "missing_entries": missing_entries,
        "post_activation_availability": (
            pack_after.get("availability")
            if isinstance(pack_after, dict)
            else "unknown"
        ),
        },
    )
    return {
        "status": "activated" if not missing_entries else "degraded",
        "name": name,
        "installed_catalog_items": installed_catalog_items,
        "enabled_skills": changed_skills,
        "enabled_workflows": changed_workflows,
        "missing_entries": missing_entries,
    }


def _action_key(action: dict[str, Any]) -> tuple[str, str | None, str | None, bool | None, str | None]:
    return (
        str(action.get("type") or ""),
        str(action.get("name")) if action.get("name") is not None else None,
        str(action.get("mode")) if action.get("mode") is not None else None,
        bool(action.get("enabled")) if action.get("enabled") is not None else None,
        str(action.get("target")) if action.get("target") is not None else None,
    )


def _extension_enable_action(extension_id: str | None) -> dict[str, Any] | None:
    if not extension_id:
        return None
    try:
        extension = get_extension(str(extension_id))
    except KeyError:
        return None
    if not bool(extension.get("enable_supported")):
        return None
    display_name = str(extension.get("display_name") or extension_id)
    return {
        "type": "enable_extension",
        "label": f"Enable {display_name}",
        "name": str(extension_id),
        "target": display_name,
    }


def _dedupe_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, str | None, bool | None, str | None]] = set()
    for action in actions:
        key = _action_key(action)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(action)
    return deduped


def _ordered_bootstrap_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        actions,
        key=lambda action: (
            _BOOTSTRAP_ACTION_PRIORITY.get(str(action.get("type") or ""), 99),
            str(action.get("label") or ""),
        ),
    )


async def _apply_safe_capability_action(action: dict[str, Any]) -> dict[str, Any]:
    action_type = str(action.get("type") or "")
    label = str(action.get("label") or action_type or "action")
    name = str(action.get("name") or "") or None
    mode = str(action.get("mode") or "") or None

    if action_type not in _LOW_RISK_AUTOREPAIR_ACTION_TYPES:
        return {"type": action_type, "label": label, "status": "unsupported"}

    principal = get_current_trust_principal()
    owner_operator_session_id = (
        str(getattr(principal, "operator_session_id", "") or "").strip()
        if principal is not None
        and getattr(principal, "principal_type", None) is PrincipalType.OPERATOR
        else ""
    )

    match action_type:
        case "toggle_skill":
            if not name:
                return {"type": action_type, "label": label, "status": "invalid"}
            enabled = bool(action.get("enabled", True))
            ok = skill_manager.enable(name) if enabled else skill_manager.disable(name)
            return {
                "type": action_type,
                "label": label,
                "name": name,
                "enabled": enabled,
                "status": "applied" if ok else "failed",
            }
        case "toggle_workflow":
            if not name:
                return {"type": action_type, "label": label, "status": "invalid"}
            enabled = bool(action.get("enabled", True))
            ok = workflow_manager.enable(name) if enabled else workflow_manager.disable(name)
            return {
                "type": action_type,
                "label": label,
                "name": name,
                "enabled": enabled,
                "status": "applied" if ok else "failed",
            }
        case "toggle_mcp_server":
            if not name:
                return {"type": action_type, "label": label, "status": "invalid"}
            enabled = bool(action.get("enabled", True))
            ok = mcp_manager.update_server(name, enabled=enabled)
            return {
                "type": action_type,
                "label": label,
                "name": name,
                "enabled": enabled,
                "status": "applied" if ok else "failed",
            }
        case "set_tool_policy":
            ok = await _set_tool_policy_mode(str(mode or ""))
            return {
                "type": action_type,
                "label": label,
                "mode": mode,
                "status": "applied" if ok else "failed",
            }
        case "set_mcp_policy":
            ok = await _set_mcp_policy_mode(str(mode or ""))
            return {
                "type": action_type,
                "label": label,
                "mode": mode,
                "status": "applied" if ok else "failed",
            }
        case "install_catalog_item":
            if not name:
                return {"type": action_type, "label": label, "status": "invalid"}
            result = install_catalog_item_by_name(name)
            return {
                "type": action_type,
                "label": label,
                "name": name,
                "status": "applied" if result["ok"] else "noop",
                "detail": result["status"],
                "item_type": result["type"],
            }
        case "activate_starter_pack":
            if not name:
                return {"type": action_type, "label": label, "status": "invalid"}
            if not owner_operator_session_id:
                return {
                    "type": action_type,
                    "label": label,
                    "status": "blocked",
                    "detail": "authenticated operator session required",
                }
            result = await _activate_starter_pack_by_name(
                name,
                session_id=owner_operator_session_id,
            )
            return {
                "type": action_type,
                "label": label,
                "name": name,
                "status": result["status"],
                "detail": {
                    "enabled_skills": result["enabled_skills"],
                    "enabled_workflows": result["enabled_workflows"],
                    "missing_entries": result["missing_entries"],
                },
            }
        case _:
            return {"type": action_type, "label": label, "status": "unsupported"}


def _manual_bootstrap_actions(preflight: dict[str, Any], *, seen: set[tuple[str, str | None, str | None, bool | None, str | None]]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for action in preflight.get("recommended_actions", []) or []:
        if not isinstance(action, dict):
            continue
        if _action_key(action) in seen:
            continue
        if str(action.get("type") or "") in _LOW_RISK_AUTOREPAIR_ACTION_TYPES:
            continue
        results.append(action)
    return results


def _doctor_plan(
    *,
    preflight: dict[str, Any],
    applied_actions: list[dict[str, Any]] | None = None,
    manual_actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    recommended_actions = [
        action for action in preflight.get("recommended_actions", []) or []
        if isinstance(action, dict)
    ]
    autorepair_actions = [
        action for action in preflight.get("autorepair_actions", []) or []
        if isinstance(action, dict)
    ]
    install_actions = [
        action
        for action in recommended_actions
        if str(action.get("type") or "") in {"install_catalog_item", "activate_starter_pack"}
    ]
    repair_actions = [
        action
        for action in recommended_actions
        if str(action.get("type") or "") not in {"install_catalog_item", "activate_starter_pack"}
    ]
    return {
        "ready": bool(preflight.get("ready", False)),
        "availability": preflight.get("availability"),
        "blocking_reasons": list(preflight.get("blocking_reasons", []) or []),
        "install_actions": install_actions,
        "repair_actions": repair_actions,
        "autorepair_actions": autorepair_actions,
        "manual_actions": manual_actions or [],
        "applied_actions": applied_actions or [],
        "command_preview": preflight.get("command"),
        "command_ready": bool(preflight.get("command")) and bool(preflight.get("ready")),
        "parameter_schema": preflight.get("parameter_schema", {}),
        "risk_level": preflight.get("risk_level"),
        "execution_boundaries": list(preflight.get("execution_boundaries", []) or []),
    }


def _action_made_progress(action: dict[str, Any]) -> bool:
    status = str(action.get("status") or "")
    return status in {"applied", "activated", "degraded"}


def _attach_skill_actions(
    skills: list[dict[str, Any]],
    *,
    native_tools: list[dict[str, Any]],
    tool_mode: str,
) -> None:
    tool_status = {str(tool["name"]): tool for tool in native_tools}
    for skill in skills:
        actions: list[dict[str, Any]] = []
        if not skill.get("enabled", False):
            extension_action = _extension_enable_action(
                str(skill.get("extension_id")) if skill.get("extension_id") else None,
            )
            if extension_action is not None:
                actions.append(extension_action)
            else:
                actions.append({
                    "type": "toggle_skill",
                    "label": "Enable skill",
                    "name": skill["name"],
                    "enabled": True,
                })
        for missing_tool in skill.get("missing_tools", []):
            blocked_tool = tool_status.get(str(missing_tool))
            suggested_mode = _recommended_tool_policy_mode(
                current_mode=tool_mode,
                blocked_reason=None if blocked_tool is None else blocked_tool.get("blocked_reason"),
            )
            if suggested_mode is not None:
                actions.append({
                    "type": "set_tool_policy",
                    "label": f"Allow {missing_tool}",
                    "mode": suggested_mode,
                })
        skill["recommended_actions"] = _dedupe_actions(actions)


def _attach_workflow_actions(
    workflows: list[dict[str, Any]],
    *,
    native_tools: list[dict[str, Any]],
    skills_by_name: dict[str, dict[str, Any]],
    tool_mode: str,
    catalog_skills: dict[str, dict[str, Any]] | None = None,
) -> None:
    tool_status = {str(tool["name"]): tool for tool in native_tools}
    if catalog_skills is None:
        catalog_skills = catalog_skill_by_name()
    for workflow in workflows:
        actions: list[dict[str, Any]] = []
        blocked_skill_tools: list[str] = []
        if not workflow.get("enabled", False):
            extension_action = _extension_enable_action(
                str(workflow.get("extension_id")) if workflow.get("extension_id") else None,
            )
            if extension_action is not None:
                actions.append(extension_action)
            else:
                actions.append({
                    "type": "toggle_workflow",
                    "label": "Enable workflow",
                    "name": workflow["name"],
                    "enabled": True,
                })
        for missing_skill in workflow.get("missing_skills", []):
            skill = skills_by_name.get(str(missing_skill))
            if skill is not None:
                if not skill.get("enabled", False):
                    extension_action = _extension_enable_action(
                        str(skill.get("extension_id")) if skill.get("extension_id") else None,
                    )
                    if extension_action is not None:
                        actions.append(extension_action)
                    else:
                        actions.append({
                            "type": "toggle_skill",
                            "label": f"Enable {missing_skill}",
                            "name": missing_skill,
                            "enabled": True,
                        })
                blocked_skill_tools.extend(
                    str(tool_name)
                    for tool_name in skill.get("missing_tools", []) or []
                    if isinstance(tool_name, str)
                )
                continue
            if str(missing_skill) in catalog_skills:
                actions.append({
                    "type": "install_catalog_item",
                    "label": f"Install {missing_skill}",
                    "name": str(missing_skill),
                })
        for missing_tool in [
            *workflow.get("missing_tools", []),
            *blocked_skill_tools,
        ]:
            blocked_tool = tool_status.get(str(missing_tool))
            suggested_mode = _recommended_tool_policy_mode(
                current_mode=tool_mode,
                blocked_reason=None if blocked_tool is None else blocked_tool.get("blocked_reason"),
            )
            if suggested_mode is not None:
                actions.append({
                    "type": "set_tool_policy",
                    "label": f"Allow {missing_tool}",
                    "mode": suggested_mode,
                })
        workflow["blocked_skill_tools"] = sorted(set(blocked_skill_tools))
        if workflow.get("availability") == "ready" and bool(workflow.get("user_invocable", False)):
            actions.append({
                "type": "draft_workflow",
                "label": "Draft workflow",
                "name": workflow["name"],
            })
        workflow["recommended_actions"] = _dedupe_actions(actions)


def _attach_tool_actions(native_tools: list[dict[str, Any]]) -> None:
    for tool in native_tools:
        actions: list[dict[str, Any]] = []
        suggested_mode = _suggested_tool_policy_mode(tool.get("blocked_reason"))
        if suggested_mode is not None:
            actions.append({
                "type": "set_tool_policy",
                "label": f"Set tool policy to {suggested_mode}",
                "mode": suggested_mode,
            })
        tool["recommended_actions"] = actions


def _attach_mcp_actions(mcp_servers: list[dict[str, Any]], *, mcp_mode: str) -> None:
    for server in mcp_servers:
        actions: list[dict[str, Any]] = []
        if not server.get("enabled", False):
            actions.append({
                "type": "toggle_mcp_server",
                "label": "Enable server",
                "name": server["name"],
                "enabled": True,
            })
        if server.get("availability") == "blocked":
            if server.get("blocked_reason") == "mcp_policy_disabled":
                actions.append({
                    "type": "set_mcp_policy",
                    "label": "Allow MCP with approval",
                    "mode": "approval" if mcp_mode == "disabled" else "full",
                })
            elif server.get("blocked_reason") in {"auth_required", "connection_error", "disconnected"}:
                actions.append({
                    "type": "test_mcp_server",
                    "label": "Test connection",
                    "name": server["name"],
                })
                actions.append({
                    "type": "open_settings",
                    "label": "Open settings",
                    "target": "mcp",
                })
        server["recommended_actions"] = actions


def _mcp_toolset_preset_map() -> dict[str, list[dict[str, Any]]]:
    registry = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    )
    preset_map: dict[str, list[dict[str, Any]]] = {}
    for extension in registry.snapshot().extensions:
        for contribution in extension.contributions:
            if contribution.contribution_type != "toolset_presets":
                continue
            preset_name = str(contribution.metadata.get("name") or "").strip()
            servers = [
                server_name
                for server_name in contribution.metadata.get("include_mcp_servers", []) or []
                if isinstance(server_name, str) and server_name.strip()
            ]
            if not preset_name or not servers:
                continue
            summary = {
                "name": preset_name,
                "description": str(contribution.metadata.get("description") or ""),
                "reference": contribution.reference,
                "extension_id": extension.id,
                "extension_display_name": extension.display_name,
            }
            for server_name in servers:
                preset_map.setdefault(server_name, []).append(summary)
    return preset_map


def _workflow_status_map(
    available_tool_names: list[str],
    active_skill_names: list[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    workflows = workflow_manager.list_workflows(
        available_tool_names=available_tool_names,
        active_skill_names=active_skill_names,
    )
    by_name: dict[str, dict[str, Any]] = {}
    for workflow in workflows:
        enabled = bool(workflow.get("enabled", False))
        is_available = bool(workflow.get("is_available", False))
        missing_tools = list(workflow.get("missing_tools", []))
        missing_skills = list(workflow.get("missing_skills", []))
        if not enabled:
            availability = "disabled"
        elif is_available:
            availability = "ready"
        else:
            availability = "blocked"
        workflow["availability"] = availability
        workflow["missing_tools"] = missing_tools
        workflow["missing_skills"] = missing_skills
        by_name[str(workflow["name"])] = workflow
    return workflows, by_name


def _tool_status_list(tool_mode: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tool_name in sorted(TOOL_METADATA.keys()):
        metadata = get_tool_metadata(tool_name) or {}
        allowed = is_tool_allowed(tool_name, tool_mode)
        availability = "ready" if allowed else "blocked"
        blocked_reason = None if allowed else f"tool_policy_{tool_mode}"
        execution_boundaries = get_tool_execution_boundaries(tool_name)
        risk_level = get_tool_risk_level(tool_name)
        result.append({
            "name": tool_name,
            "description": metadata.get("description", ""),
            "policy_modes": metadata.get("policy_modes", []),
            "risk_level": risk_level,
            "execution_boundaries": execution_boundaries,
            "accepts_secret_refs": bool(metadata.get("accepts_secret_refs", False)),
            "availability": availability,
            "blocked_reason": blocked_reason,
            "capability_contract": build_native_tool_contract(
                name=tool_name,
                description=str(metadata.get("description") or ""),
                policy_modes=list(metadata.get("policy_modes", [])),
                risk_level=risk_level,
                execution_boundaries=execution_boundaries,
                availability=availability,
                blocked_reason=blocked_reason,
                execution=metadata.get("execution") if isinstance(metadata.get("execution"), dict) else None,
            ),
        })
    return result


def _mcp_status_list(mcp_mode: str) -> list[dict[str, Any]]:
    servers = []
    preset_map = _mcp_toolset_preset_map()
    for server in mcp_manager.get_config():
        status = server.get("status", "disconnected")
        enabled = bool(server.get("enabled", False))
        if not enabled:
            availability = "disabled"
            blocked_reason = "server_disabled"
        elif mcp_mode == "disabled":
            availability = "blocked"
            blocked_reason = "mcp_policy_disabled"
        elif external_adapters_block() is not None or mcp_manager.is_seam_deferred(str(server.get("name") or "")):
            # #1331: the MCP external-adapter seam is not active, or deferred this server.
            availability = "blocked"
            blocked_reason = "capability_unavailable"
        elif status == "connected":
            availability = "ready"
            blocked_reason = None
        elif status == "auth_required":
            availability = "blocked"
            blocked_reason = "auth_required"
        elif status == "error":
            availability = "blocked"
            blocked_reason = "connection_error"
        else:
            availability = "blocked"
            blocked_reason = "disconnected"
        tool_names = sorted(
            {
                str(getattr(tool, "name", "")).strip()
                for tool in mcp_manager.get_server_tools(str(server.get("name") or ""))
                if str(getattr(tool, "name", "")).strip()
            }
        )
        servers.append({
            **server,
            "availability": availability,
            "blocked_reason": blocked_reason,
            "tool_names": tool_names,
            "toolset_presets": preset_map.get(str(server.get("name") or ""), []),
        })
    return servers


def _starter_pack_statuses(
    *,
    skills_by_name: dict[str, dict[str, Any]],
    workflows_by_name: dict[str, dict[str, Any]],
    native_tools: list[dict[str, Any]],
    tool_mode: str,
    catalog_skills: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    packs: list[dict[str, Any]] = []
    if catalog_skills is None:
        catalog_skills = catalog_skill_by_name()
    for pack in _load_starter_packs():
        skill_names = [str(item) for item in pack.get("skills", [])]
        workflow_names = [str(item) for item in pack.get("workflows", [])]
        install_items = [str(item) for item in pack.get("install_items", [])]
        install_item_statuses = _starter_pack_install_item_statuses(pack, catalog_skills=catalog_skills)

        ready_skills = [name for name in skill_names if skills_by_name.get(name, {}).get("availability") == "ready"]
        ready_workflows = [
            name for name in workflow_names
            if workflows_by_name.get(name, {}).get("availability") == "ready"
        ]
        ready_install_items = [
            str(item.get("name"))
            for item in install_item_statuses
            if bool(item.get("installed"))
        ]
        missing_install_items = [
            str(item.get("name"))
            for item in install_item_statuses
            if not bool(item.get("installed"))
        ]
        blocked_skills = [
            {
                "name": name,
                "availability": skills_by_name.get(name, {}).get("availability", "missing"),
                "missing_tools": skills_by_name.get(name, {}).get("missing_tools", []),
            }
            for name in skill_names
            if name not in ready_skills
        ]
        blocked_workflows = [
            {
                "name": name,
                "availability": workflows_by_name.get(name, {}).get("availability", "missing"),
                "missing_tools": workflows_by_name.get(name, {}).get("missing_tools", []),
                "missing_skills": workflows_by_name.get(name, {}).get("missing_skills", []),
            }
            for name in workflow_names
            if name not in ready_workflows
        ]

        total_required = len(skill_names) + len(workflow_names) + len(install_items)
        total_ready = len(ready_skills) + len(ready_workflows) + len(ready_install_items)
        if total_ready == total_required:
            availability = "ready"
        elif total_ready > 0:
            availability = "partial"
        else:
            availability = "blocked"

        packs.append({
            "name": pack["name"],
            "label": pack.get("label", pack["name"]),
            "description": pack.get("description", ""),
            "sample_prompt": pack.get("sample_prompt", ""),
            "file_path": pack.get("file_path"),
            "source": pack.get("source", "legacy"),
            "extension_id": pack.get("extension_id"),
            "skills": skill_names,
            "workflows": workflow_names,
            "install_items": install_items,
            "ready_skills": ready_skills,
            "ready_workflows": ready_workflows,
            "ready_install_items": ready_install_items,
            "missing_install_items": missing_install_items,
            "install_item_statuses": install_item_statuses,
            "blocked_skills": blocked_skills,
            "blocked_workflows": blocked_workflows,
            "availability": availability,
            "recommended_actions": _starter_pack_recommended_actions(
                {
                    "name": pack["name"],
                    "skills": skill_names,
                    "workflows": workflow_names,
                    "install_items": install_items,
                    "install_item_statuses": install_item_statuses,
                    "availability": availability,
                    "blocked_skills": blocked_skills,
                    "blocked_workflows": blocked_workflows,
                },
                skills_by_name=skills_by_name,
                native_tools=native_tools,
                tool_mode=tool_mode,
                workflows_by_name=workflows_by_name,
                catalog_skills=catalog_skills,
            ),
        })
    return packs


def _runbook_labels_by_starter_pack(runbooks: list[dict[str, Any]]) -> dict[str, list[str]]:
    labels_by_pack: dict[str, list[str]] = {}
    for runbook in runbooks:
        if not isinstance(runbook, dict):
            continue
        starter_pack_name = str(runbook.get("starter_pack_name") or "")
        if not starter_pack_name and str(runbook.get("source") or "") == "starter_pack":
            starter_pack_name = str(runbook.get("name") or "")
        if not starter_pack_name:
            continue
        labels_by_pack.setdefault(starter_pack_name, []).append(
            str(runbook.get("label") or starter_pack_name)
        )
    return labels_by_pack


def _marketplace_flows(
    *,
    starter_packs: list[dict[str, Any]],
    catalog_items: list[dict[str, Any]],
    runbooks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    flows: list[dict[str, Any]] = []
    runbook_labels = _runbook_labels_by_starter_pack(runbooks)

    for pack in starter_packs:
        if not isinstance(pack, dict):
            continue
        ready_count = (
            len(pack.get("ready_skills", []) or [])
            + len(pack.get("ready_workflows", []) or [])
            + len(pack.get("ready_install_items", []) or [])
        )
        total_count = (
            len(pack.get("skills", []) or [])
            + len(pack.get("workflows", []) or [])
            + len(pack.get("install_items", []) or [])
        )
        missing_install_items = [str(item) for item in pack.get("missing_install_items", []) or [] if str(item)]
        blocked_skill_names = [
            str(item.get("name"))
            for item in pack.get("blocked_skills", []) or []
            if isinstance(item, dict) and str(item.get("name") or "")
        ]
        blocked_workflow_names = [
            str(item.get("name"))
            for item in pack.get("blocked_workflows", []) or []
            if isinstance(item, dict) and str(item.get("name") or "")
        ]
        detail_parts = [
            f"{ready_count}/{total_count} ready" if total_count else "no components",
            f"{len(missing_install_items)} install items missing" if missing_install_items else None,
            f"{len(blocked_skill_names)} skills blocked" if blocked_skill_names else None,
            f"{len(blocked_workflow_names)} workflows blocked" if blocked_workflow_names else None,
            f"{len(runbook_labels.get(str(pack.get('name') or ''), []))} runbooks" if runbook_labels.get(str(pack.get("name") or ""), []) else None,
        ]
        flows.append(
            {
                "id": f"starter-pack:{pack['name']}",
                "label": str(pack.get("label") or pack["name"]),
                "kind": "starter_pack",
                "availability": str(pack.get("availability") or "blocked"),
                "summary": str(pack.get("description") or ""),
                "detail": " · ".join(part for part in detail_parts if part),
                "ready_count": ready_count,
                "total_count": total_count,
                "primary_action": {"type": "activate_starter_pack", "label": "Activate pack", "name": pack["name"]},
                "recommended_actions": [item for item in pack.get("recommended_actions", []) or [] if isinstance(item, dict)],
                "draft_command": str(pack.get("sample_prompt") or "") or None,
                "blocking_reasons": _starter_pack_blocking_reasons(pack),
                "install_items": [str(item) for item in pack.get("install_items", []) or [] if str(item)],
                "skills": [str(item) for item in pack.get("skills", []) or [] if str(item)],
                "workflows": [str(item) for item in pack.get("workflows", []) or [] if str(item)],
                "related_runbooks": list(runbook_labels.get(str(pack.get("name") or ""), [])),
            }
        )

    for item in catalog_items:
        if not isinstance(item, dict) or str(item.get("type") or "") != "extension_pack":
            continue
        status = str(item.get("status") or "ready")
        installed = bool(item.get("installed"))
        update_available = bool(item.get("update_available"))
        availability = "attention" if status != "ready" else "ready"
        if installed and not update_available and status == "ready":
            availability = "installed"
        action = None
        if item.get("recommended_actions"):
            first_action = next(
                (candidate for candidate in item.get("recommended_actions", []) if isinstance(candidate, dict)),
                None,
            )
            action = first_action
        detail_parts = [
            str(item.get("version_line") or "") or None,
            (
                f"{item.get('installed_version') or 'installed'} -> {item.get('version') or 'candidate'}"
                if installed and update_available
                else None
            ),
            f"trust {item.get('trust')}" if item.get("trust") else None,
            f"{len(item.get('contribution_types', []) or [])} contribution types" if item.get("contribution_types") else None,
        ]
        diagnostics_summary = item.get("diagnostics_summary")
        if isinstance(diagnostics_summary, dict):
            issue_count = int(diagnostics_summary.get("issue_count") or 0)
            load_error_count = int(diagnostics_summary.get("load_error_count") or 0)
            if issue_count or load_error_count:
                detail_parts.append(f"{issue_count} issues")
        flows.append(
            {
                "id": f"extension-pack:{item.get('catalog_id') or item.get('name')}",
                "label": str(item.get("name") or item.get("catalog_id") or "extension pack"),
                "kind": "extension_pack",
                "availability": availability,
                "summary": str(item.get("description") or ""),
                "detail": " · ".join(part for part in detail_parts if part),
                "ready_count": 1 if status == "ready" else 0,
                "total_count": 1,
                "primary_action": action,
                "recommended_actions": [candidate for candidate in item.get("recommended_actions", []) or [] if isinstance(candidate, dict)],
                "draft_command": None,
                "blocking_reasons": [],
                "install_items": [],
                "skills": [],
                "workflows": [],
                "related_runbooks": [],
                "catalog_id": item.get("catalog_id"),
                "installed": installed,
                "update_available": update_available,
                "version": item.get("version"),
                "version_line": item.get("version_line"),
                "installed_version": item.get("installed_version"),
                "contribution_types": list(item.get("contribution_types") or []),
                "trust": item.get("trust"),
                "publisher": item.get("publisher"),
                "compatibility": item.get("compatibility"),
                "diagnostics_summary": diagnostics_summary,
                "status": status,
            }
        )

    return flows


def _capability_contract_inventory(native_tools: list[dict[str, Any]]) -> dict[str, Any]:
    contracts = [
        tool["capability_contract"]
        for tool in native_tools
        if isinstance(tool.get("capability_contract"), dict)
    ]
    try:
        extension_payload = list_extensions()
    except Exception:
        extension_payload = {"extensions": []}
    for extension in extension_payload.get("extensions", []) or []:
        if not isinstance(extension, dict):
            continue
        for contribution in extension.get("contributions", []) or []:
            if not isinstance(contribution, dict):
                continue
            contract = contribution.get("capability_contract")
            if isinstance(contract, dict):
                contracts.append(contract)
    enforcement_counts: dict[str, int] = {}
    family_counts: dict[str, int] = {}
    for contract in contracts:
        family = str(contract.get("family") or contract.get("contribution_type") or "unknown")
        family_counts[family] = family_counts.get(family, 0) + 1
        enforcement = contract.get("enforcement")
        status = (
            str(enforcement.get("status") or "unknown")
            if isinstance(enforcement, dict)
            else str(contract.get("quarantine", {}).get("state") or "unknown")
        )
        enforcement_counts[status] = enforcement_counts.get(status, 0) + 1
    return {
        "contracts": contracts,
        "summary": {
            "total": len(contracts),
            "families": family_counts,
            "enforcement": enforcement_counts,
        },
    }


def _build_capability_overview() -> dict[str, Any]:
    base_tools, active_skill_names, mcp_mode = get_base_tools_and_active_skills()
    tool_mode = get_current_tool_policy_mode()
    available_tool_names = [tool.name for tool in base_tools]
    source_adapter_inventory = list_source_adapter_inventory()
    native_tools = _tool_status_list(tool_mode)
    skills, skills_by_name = _skill_status_map(available_tool_names)
    workflows, workflows_by_name = _workflow_status_map(available_tool_names, active_skill_names)
    mcp_servers = _mcp_status_list(mcp_mode)
    # Loading the catalog rescans every catalog extension package; one overview
    # must scan it once, not once per starter pack (#702).
    catalog = load_catalog_items()
    catalog_skills = catalog_skill_by_name(catalog)
    starter_packs = _starter_pack_statuses(
        skills_by_name=skills_by_name,
        workflows_by_name=workflows_by_name,
        native_tools=native_tools,
        tool_mode=tool_mode,
        catalog_skills=catalog_skills,
    )
    explicit_runbooks = _load_explicit_runbooks()
    _attach_tool_actions(native_tools)
    _attach_skill_actions(skills, native_tools=native_tools, tool_mode=tool_mode)
    _attach_workflow_actions(
        workflows,
        native_tools=native_tools,
        skills_by_name=skills_by_name,
        tool_mode=tool_mode,
        catalog_skills=catalog_skills,
    )
    _attach_mcp_actions(mcp_servers, mcp_mode=mcp_mode)
    catalog_items, recommendations, runbooks = _recommended_actions(
        skills_by_name=skills_by_name,
        workflows_by_name=workflows_by_name,
        starter_packs=starter_packs,
        explicit_runbooks=explicit_runbooks,
        native_tools=native_tools,
        mcp_servers=mcp_servers,
        tool_mode=tool_mode,
        catalog=catalog,
        catalog_skills=catalog_skills,
    )
    marketplace_flows = _marketplace_flows(
        starter_packs=starter_packs,
        catalog_items=catalog_items,
        runbooks=runbooks,
    )
    capability_contract_inventory = _capability_contract_inventory(native_tools)
    ready_tools = sum(1 for tool in native_tools if tool["availability"] == "ready")
    ready_skills = sum(1 for skill in skills if skill["availability"] == "ready")
    ready_workflows = sum(1 for workflow in workflows if workflow["availability"] == "ready")
    ready_packs = sum(1 for pack in starter_packs if pack["availability"] == "ready")
    return {
        "tool_policy_mode": tool_mode,
        "mcp_policy_mode": mcp_mode,
        "approval_mode": context_manager.get_context().approval_mode,
        "summary": {
            "native_tools_ready": ready_tools,
            "native_tools_total": len(native_tools),
            "skills_ready": ready_skills,
            "skills_total": len(skills),
            "workflows_ready": ready_workflows,
            "workflows_total": len(workflows),
            "starter_packs_ready": ready_packs,
            "starter_packs_total": len(starter_packs),
            "mcp_servers_ready": sum(1 for server in mcp_servers if server["availability"] == "ready"),
            "mcp_servers_total": len(mcp_servers),
            "source_adapters_ready": int(source_adapter_inventory["summary"]["ready_adapter_count"]),
            "source_adapters_total": int(source_adapter_inventory["summary"]["adapter_count"]),
            "marketplace_flows_ready": sum(
                1 for flow in marketplace_flows
                if str(flow.get("availability") or "") in {"ready", "installed"}
            ),
            "marketplace_flows_total": len(marketplace_flows),
            "capability_contracts_total": int(capability_contract_inventory["summary"]["total"]),
            "capability_contract_families": capability_contract_inventory["summary"]["families"],
            "capability_contract_enforcement": capability_contract_inventory["summary"]["enforcement"],
        },
        "native_tools": native_tools,
        "skills": skills,
        "workflows": workflows,
        "mcp_servers": mcp_servers,
        "source_adapters": source_adapter_inventory["adapters"],
        "source_adapter_rules": source_adapter_inventory["selection_rules"],
        "starter_packs": starter_packs,
        "catalog_items": catalog_items,
        "recommendations": recommendations,
        "runbooks": runbooks,
        "marketplace_flows": marketplace_flows,
        "capability_contracts": capability_contract_inventory["contracts"],
    }


@router.get("/capabilities/overview")
async def get_capability_overview():
    return await asyncio.to_thread(_build_capability_overview)


def _capability_preflight_payload(
    *,
    overview: dict[str, Any],
    target_type: str,
    name: str,
) -> dict[str, Any]:
    availability = "unknown"
    label = name
    description = ""
    command: str | None = None
    parameter_schema: dict[str, Any] = {}
    risk_level: str | None = None
    execution_boundaries: list[str] = []
    recommended_actions: list[dict[str, Any]] = []
    blocking_reasons: list[str] = []

    if target_type == "workflow":
        item = next(
            (workflow for workflow in overview["workflows"] if workflow.get("name") == name),
            None,
        )
        if item is None:
            raise HTTPException(status_code=404, detail=f"Workflow '{name}' not found")
        availability = str(item.get("availability") or "unknown")
        label = str(item.get("name") or name)
        description = str(item.get("description") or "")
        command = _workflow_draft(item)
        parameter_schema = (
            item.get("inputs") if isinstance(item.get("inputs"), dict) else {}
        )
        risk_level = str(item.get("risk_level") or "unknown")
        execution_boundaries = [
            str(value)
            for value in item.get("execution_boundaries", []) or []
            if isinstance(value, str)
        ]
        recommended_actions = [
            action for action in item.get("recommended_actions", []) or []
            if isinstance(action, dict)
        ]
        blocking_reasons = _workflow_blocking_reasons(item)
    elif target_type == "starter_pack":
        item = next(
            (pack for pack in overview["starter_packs"] if pack.get("name") == name),
            None,
        )
        if item is None:
            raise HTTPException(status_code=404, detail=f"Starter pack '{name}' not found")
        availability = str(item.get("availability") or "unknown")
        label = str(item.get("label") or name)
        description = str(item.get("description") or "")
        command = str(item.get("sample_prompt") or "") or None
        recommended_actions = [
            action for action in item.get("recommended_actions", []) or []
            if isinstance(action, dict)
        ]
        blocking_reasons = _starter_pack_blocking_reasons(item)
        risk_level = "medium"
        execution_boundaries = ["capability_activation"]
    elif target_type == "runbook":
        item = next(
            (runbook for runbook in overview["runbooks"] if runbook.get("id") == name),
            None,
        )
        if item is None:
            raise HTTPException(status_code=404, detail=f"Runbook '{name}' not found")
        availability = str(item.get("availability") or "unknown")
        label = str(item.get("label") or name)
        description = str(item.get("description") or "")
        command = str(item.get("command") or "") or None
        parameter_schema = (
            item.get("parameter_schema")
            if isinstance(item.get("parameter_schema"), dict)
            else {}
        )
        risk_level = str(item.get("risk_level") or "unknown")
        execution_boundaries = [
            str(value)
            for value in item.get("execution_boundaries", []) or []
            if isinstance(value, str)
        ]
        recommended_actions = [
            action for action in item.get("recommended_actions", []) or []
            if isinstance(action, dict)
        ]
        blocking_reasons = [
            str(value)
            for value in item.get("blocking_reasons", []) or []
            if isinstance(value, str)
        ]
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported target_type '{target_type}'")

    autorepair_actions = [
        action
        for action in recommended_actions
        if isinstance(action.get("type"), str) and action["type"] in _LOW_RISK_AUTOREPAIR_ACTION_TYPES
    ]

    return {
        "target_type": target_type,
        "name": name,
        "label": label,
        "description": description,
        "availability": availability,
        "blocking_reasons": blocking_reasons,
        "recommended_actions": recommended_actions,
        "command": command,
        "parameter_schema": parameter_schema,
        "risk_level": risk_level,
        "execution_boundaries": execution_boundaries,
        "autorepair_actions": autorepair_actions,
        "can_autorepair": bool(autorepair_actions),
        "ready": availability == "ready",
    }


def _validate_workflow_draft(content: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="seraph-workflow-draft-") as temp_dir:
        draft_path = os.path.join(temp_dir, "draft.md")
        with open(draft_path, "w", encoding="utf-8") as handle:
            handle.write(content)
        workflows, errors = scan_workflows(temp_dir)
    workflow = workflows[0] if workflows else None
    return {
        "valid": workflow is not None and not errors,
        "errors": errors,
        "workflow": (
            None
            if workflow is None
            else {
                "name": workflow.name,
                "tool_name": workflow.tool_name,
                "description": workflow.description,
                "requires_tools": workflow.requires_tools,
                "requires_skills": workflow.requires_skills,
                "user_invocable": workflow.user_invocable,
                "step_count": len(workflow.steps),
                "step_tools": workflow.step_tools,
                "inputs": workflow.inputs,
            }
        ),
    }


@router.get("/capabilities/preflight")
async def get_capability_preflight(
    target_type: str = Query(...),
    name: str = Query(...),
):
    overview = _build_capability_overview()
    preflight = _capability_preflight_payload(
        overview=overview,
        target_type=target_type,
        name=name,
    )
    return {
        **preflight,
        "doctor_plan": _doctor_plan(preflight=preflight),
    }


@router.post("/capabilities/workflow-drafts/validate")
async def validate_workflow_draft(body: WorkflowDraftRequest):
    return _validate_workflow_draft(body.content)


@router.post("/capabilities/workflow-drafts/save")
async def save_workflow_draft(body: WorkflowDraftRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        validation = _validate_workflow_draft(body.content)
        if not validation["valid"] or not validation["workflow"]:
            raise HTTPException(status_code=400, detail="Workflow draft is invalid")
        workflow_name = str(validation["workflow"]["name"])
        file_name = f"{sanitize_workflow_name(workflow_name)}.md"
        _ensure_workflow_manager_workspace_extensions_loaded()
        file_path = str(save_workspace_contribution("workflows", file_name=file_name, content=body.content))
        workflow_manager.reload()
        await log_integration_event(
            integration_type="workflow_draft",
            name=workflow_name,
            outcome="succeeded",
            details={
                "status": "saved",
                "file_path": file_path,
                "step_count": validation["workflow"]["step_count"],
                "step_tools": validation["workflow"]["step_tools"],
            },
        )
        return {
            "status": "saved",
            "name": workflow_name,
            "file_path": file_path,
            "workflow": validation["workflow"],
        }
    finally:
        reset_runtime_context(tokens)


@router.post("/capabilities/starter-packs/{name}/activate")
async def activate_starter_pack(name: str, request: Request):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        overview_before = _build_capability_overview()
        preflight_before = _capability_preflight_payload(
            overview=overview_before,
            target_type="starter_pack",
            name=name,
        )
        result = await _activate_starter_pack_by_name(
            name,
            session_id=active_session_id,
        )
        overview = _build_capability_overview()
        preflight_after = _capability_preflight_payload(
            overview=overview,
            target_type="starter_pack",
            name=name,
        )
        return {
            **result,
            "doctor_plan_before": _doctor_plan(preflight=preflight_before),
            "doctor_plan_after": _doctor_plan(preflight=preflight_after),
            "overview": overview,
        }
    finally:
        reset_runtime_context(tokens)


@router.post("/capabilities/bootstrap")
async def bootstrap_capability(body: CapabilityBootstrapRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        overview_before = _build_capability_overview()
        preflight = _capability_preflight_payload(
            overview=overview_before,
            target_type=body.target_type,
            name=body.name,
        )
        seen_actions: set[tuple[str, str | None, str | None, bool | None, str | None]] = set()
        applied_actions: list[dict[str, Any]] = []
        manual_actions: list[dict[str, Any]] = []

        for _ in range(6):
            if preflight["ready"]:
                break
            safe_actions = [
                action
                for action in preflight.get("autorepair_actions", []) or []
                if (
                    isinstance(action, dict)
                    and str(action.get("type") or "") in _LOW_RISK_AUTOREPAIR_ACTION_TYPES
                    and _action_key(action) not in seen_actions
                )
            ]
            if not safe_actions:
                break
            for action in _ordered_bootstrap_actions(safe_actions):
                seen_actions.add(_action_key(action))
                applied_actions.append(await _apply_safe_capability_action(action))
            refreshed = _build_capability_overview()
            preflight = _capability_preflight_payload(
                overview=refreshed,
                target_type=body.target_type,
                name=body.name,
            )

        manual_actions = _manual_bootstrap_actions(preflight, seen=seen_actions)
        outcome = (
            "ready"
            if preflight["ready"]
            else ("partially_repaired" if any(_action_made_progress(action) for action in applied_actions) else "blocked")
        )
        await log_integration_event(
            integration_type="capability_bootstrap",
            name=f"{body.target_type}:{body.name}",
            outcome="succeeded" if preflight["ready"] else "degraded",
            details={
                "target_type": body.target_type,
                "ready_before": overview_before.get("summary", {}),
                "availability_after": preflight["availability"],
                "blocking_reasons_after": preflight["blocking_reasons"],
                "applied_actions": applied_actions,
                "manual_actions": manual_actions,
                "command_ready": bool(preflight.get("command")) and preflight["ready"],
            },
        )
        return {
            "target_type": body.target_type,
            "name": body.name,
            "label": preflight["label"],
            "status": outcome,
            "ready": preflight["ready"],
            "availability": preflight["availability"],
            "blocking_reasons": preflight["blocking_reasons"],
            "applied_actions": applied_actions,
            "manual_actions": manual_actions,
            "command": preflight["command"] if preflight["ready"] else None,
            "parameter_schema": preflight["parameter_schema"],
            "risk_level": preflight["risk_level"],
            "execution_boundaries": preflight["execution_boundaries"],
            "doctor_plan": _doctor_plan(
                preflight=preflight,
                applied_actions=applied_actions,
                manual_actions=manual_actions,
            ),
            "overview": _build_capability_overview(),
        }
    finally:
        reset_runtime_context(tokens)
