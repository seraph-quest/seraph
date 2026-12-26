"""Skills API — list, toggle, reload, validate, and save SKILL.md skills."""

import contextlib
import errno
import hashlib
import hmac
import logging
import os
from pathlib import Path
import re
import stat

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.audit.runtime import log_integration_event
from src.agent.factory import get_base_tools_and_active_skills
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.auth.service import bind_operator_principal
from src.evolution.engine import (
    SKILL_MAX_IMPORT_BYTES,
    SkillDraftError,
    SkillDraftSourceKind,
    SkillDraftStatus,
    TraceStepInput,
    activate_skill_draft,
    draft_skill_from_trace,
    find_suspicious_skill_context,
    get_skill_draft,
    import_skill_draft,
    list_skill_drafts,
    reject_skill_draft,
    validate_skill_draft_for_activation,
)
from src.extensions.layout import expected_layout_prefixes
from src.extensions.pack_scanner import TrustDiffReport, scan_pack_trust_diff
from src.extensions.permissions import LIFECYCLE_APPROVAL_BOUNDARIES, evaluate_tool_permissions
from src.extensions.registry import default_manifest_roots_for_workspace
from src.extensions.skill_package_installer import (
    MAX_PACKAGE_JSON_BYTES,
    SkillPackageInspectRequest,
    SkillPackageInspectionReport,
    SkillPackageInstallError,
    SkillPackageInstallRequest,
    SkillPackageInstallResult,
    inspect_skill_package,
    install_skill_package,
)
from src.extensions.workspace_package import (
    EVOLUTION_CANDIDATE_FILE_NAME_ERROR,
    _atomic_write_text_0600,
    save_workspace_contribution,
    workspace_capability_package_root,
)
from src.observer.manager import context_manager
from src.skills.loader import MAX_SKILL_FILE_BYTES, parse_skill_content, read_skill_file_safely
from src.skills.manager import skill_manager

logger = logging.getLogger(__name__)
router = APIRouter()

_SKILL_FILENAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


class UpdateSkillRequest(BaseModel):
    enabled: bool


class SkillDraftRequest(BaseModel):
    content: str
    file_name: str | None = None


class SkillTrustDiffRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=262_144)
    previous_content: str | None = Field(default=None, max_length=262_144)
    previous_content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    approved_content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    allowed_hosts: list[str] = Field(default_factory=list, max_length=64)
    enforce_freeze: bool = False


class TraceStepRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_name: str = Field(default="", max_length=128)
    summary: str = Field(min_length=1, max_length=500)
    outcome: str = Field(default="succeeded", max_length=32)
    step_number: int = Field(default=1, ge=1, le=200)


class TraceSkillDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(min_length=1, max_length=96)
    skill_name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=400)
    steps: list[TraceStepRequest] = Field(min_length=1, max_length=32)
    existing_skill_name: str | None = Field(default=None, max_length=120)
    required_permissions: list[str] | None = None
    guardrails: list[str] = Field(default_factory=list, max_length=8)
    file_name: str | None = Field(default=None, max_length=128)


class SkillImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=16_384)
    file_name: str | None = Field(default=None, max_length=128)


class SkillDraftActivateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = Field(default=None, ge=1)
    expected_digest: str = Field(min_length=1, max_length=128)
    edited_content: str | None = Field(default=None, max_length=16_384)


class SkillDraftRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int | None = Field(default=None, ge=1)
    reason: str = Field(default="", max_length=200)


def _safe_markdown_filename(name: str) -> str:
    value = _SKILL_FILENAME_RE.sub("-", name.strip()).strip("-_").lower()
    return f"{value or 'skill'}.md"


def _resolve_skill_file_name(file_name: str | None, *, default_name: str) -> str:
    if not file_name:
        return default_name
    candidate = file_name.strip()
    normalized = os.path.normpath(candidate)
    if (
        not candidate
        or os.path.isabs(candidate)
        or normalized.startswith("..")
        or os.path.basename(normalized) != normalized
    ):
        raise HTTPException(status_code=400, detail="Skill file name must stay within the managed workspace package")
    stem, _ = os.path.splitext(normalized)
    return _safe_markdown_filename(stem or normalized)


def _ensure_skill_manager_workspace_extensions_loaded() -> None:
    skills_dir = skill_manager._skills_dir or os.path.join(settings.workspace_dir, "skills")
    manifest_roots = list(skill_manager._manifest_roots or [])
    changed = not bool(skill_manager._skills_dir)
    for root in default_manifest_roots_for_workspace(settings.workspace_dir):
        if root not in manifest_roots:
            manifest_roots.append(root)
            changed = True
    if changed:
        skill_manager.init(skills_dir, manifest_roots=manifest_roots)


def _validate_skill_content(content: str, *, path: str = "<draft>") -> dict[str, object]:
    errors: list[dict[str, str]] = []
    skill = parse_skill_content(content, path=path, errors=errors)
    if skill is None:
        return {
            "valid": False,
            "errors": errors,
            "skill": None,
            "runtime_ready": False,
            "missing_tools": [],
        }

    base_tools, _, _ = get_base_tools_and_active_skills()
    available_tool_names = {tool.name for tool in base_tools}
    missing_tools = [
        tool_name for tool_name in skill.requires_tools
        if tool_name not in available_tool_names
    ]
    return {
        "valid": True,
        "errors": [],
        "skill": {
            "name": skill.name,
            "description": skill.description,
            "requires_tools": skill.requires_tools,
            "user_invocable": skill.user_invocable,
            "enabled": skill.enabled,
            "file_path": skill.file_path,
        },
        "runtime_ready": not missing_tools and skill.enabled,
        "missing_tools": missing_tools,
    }


def _require_authenticated_capability_operator(request: Request):
    """Load the shared capability operator gate without an API import cycle."""
    from src.api.capabilities import _require_authenticated_capability_operator

    return _require_authenticated_capability_operator(request)


async def _require_skill_activation_lifecycle_approval(
    *,
    draft_id: str,
    draft_digest: str,
    effective_digest: str,
    revision: int,
    skill_name: str,
    file_name: str,
    requires_tools: list[str],
    declared_permissions: list[str],
    elevated_permissions: list[str],
    session_id: str,
) -> None:
    tool_profile = evaluate_tool_permissions(None, tool_names=requires_tools)
    lifecycle_boundaries = sorted(
        {
            *(str(b) for b in tool_profile.get("lifecycle_approval_boundaries", ())),
            *(str(p) for p in declared_permissions if str(p) in LIFECYCLE_APPROVAL_BOUNDARIES),
            *(str(p) for p in elevated_permissions if str(p) in LIFECYCLE_APPROVAL_BOUNDARIES),
            *(str(p) for p in elevated_permissions if str(p).strip()),
        }
    )
    if not lifecycle_boundaries:
        return

    from src.api.extensions import _require_extension_lifecycle_approval

    preview = {
        "id": "seraph.skills",
        "display_name": "Skills",
        "target_type": "skill",
        "target_name": skill_name,
        "target_reference": file_name,
        "package_digest": effective_digest,
        "permissions": {
            "tools": requires_tools,
            "execution_boundaries": lifecycle_boundaries,
        },
        "approval_profile": {
            "requires_lifecycle_approval": True,
            "lifecycle_boundaries": lifecycle_boundaries,
            "risk_level": "high",
        },
    }
    await _require_extension_lifecycle_approval(
        "activate_skill",
        preview,
        consume=True,
        session_id=session_id,
        owner_operator_session_id=session_id,
        fingerprint_context={
            "draft_id": draft_id,
            "draft_digest": draft_digest,
            "effective_digest": effective_digest,
            "revision": revision,
        },
        redact_paths=True,
    )


@router.get("/skills")
async def list_skills():
    """List all loaded skills with status."""
    return {"skills": skill_manager.list_skills()}


@router.get("/skills/diagnostics")
async def get_skill_diagnostics():
    return skill_manager.get_diagnostics()


@router.post("/skills/import", status_code=201)
async def import_skill_draft_route(
    req: SkillImportRequest,
    request: Request,
    response: Response,
):
    """Stage pasted or uploaded SKILL.md content inertly as a PENDING_REVIEW draft."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        if len(req.content.encode("utf-8")) > SKILL_MAX_IMPORT_BYTES:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "skill_content_too_large",
                    "message": "Skill content exceeds maximum byte size.",
                },
            )
        _ensure_skill_manager_workspace_extensions_loaded()
        draft = import_skill_draft(
            content=req.content,
            file_name=req.file_name,
            authority_check=assert_runtime_not_revoked,
        )
        response.headers["Cache-Control"] = "no-store"
        await log_integration_event(
            integration_type="skill_draft",
            name=str(draft["skill_name"]),
            outcome="succeeded",
            session_id=active_session_id,
            actor=str(operator.principal.principal_id),
            principal_id=str(operator.principal.principal_id),
            details={
                "action": "import",
                "draft_id": draft["draft_id"],
                "draft_digest": draft["draft_digest"],
                "source_kind": draft["source_kind"],
                "declared_permissions": draft["declared_permissions"],
                "elevated_permissions": draft["elevated_permissions"],
                "status": draft["status"],
                "auto_activated": False,
            },
        )
        return {"draft": draft}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "skill_operator_required", "message": str(exc)}) from exc
    except SkillDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "skill_import_invalid", "message": str(exc)}) from exc
    finally:
        reset_runtime_context(tokens)


@router.get("/skills/drafts")
async def get_skill_drafts_route(
    request: Request,
    response: Response,
    status: str | None = Query(default=None, pattern="^(pending_review|activated|rejected)$"),
):
    """List owner-scoped SKILL.md drafts with real content, diffs, and permissions (#1321)."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        parsed_status = SkillDraftStatus(status) if status is not None else None
        drafts = list_skill_drafts(
            owner_principal_id=str(operator.principal.principal_id),
            owner_session_id=active_session_id,
            status=parsed_status,
        )
        response.headers["Cache-Control"] = "no-store"
        return {"drafts": drafts}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/skills/drafts/from-trace", status_code=201)
async def create_skill_draft_from_trace_route(req: TraceSkillDraftRequest, request: Request):
    """Draft an agentskills.io-compatible SKILL.md from a completed task/tool trace (inert until activated)."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        _ensure_skill_manager_workspace_extensions_loaded()
        draft = draft_skill_from_trace(
            trace_id=req.trace_id,
            skill_name=req.skill_name,
            description=req.description,
            steps=[
                TraceStepInput(
                    tool_name=step.tool_name,
                    summary=step.summary,
                    outcome=step.outcome,
                    step_number=step.step_number,
                )
                for step in req.steps
            ],
            existing_skill_name=req.existing_skill_name,
            required_permissions=req.required_permissions,
            guardrails=req.guardrails,
            file_name=req.file_name,
            authority_check=assert_runtime_not_revoked,
        )
        await log_integration_event(
            integration_type="skill_draft",
            name=str(draft["skill_name"]),
            outcome="succeeded",
            session_id=active_session_id,
            actor=str(operator.principal.principal_id),
            principal_id=str(operator.principal.principal_id),
            details={
                "draft_id": draft["draft_id"],
                "provenance_trace_id": draft["provenance_trace_id"],
                "declared_permissions": draft["declared_permissions"],
                "status": draft["status"],
                "auto_activated": False,
            },
        )
        return {"draft": draft}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "skill_operator_required", "message": str(exc)}) from exc
    except SkillDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "skill_draft_invalid", "message": str(exc)}) from exc
    finally:
        reset_runtime_context(tokens)


@router.get("/skills/drafts/{draft_id}")
async def get_skill_draft_route(draft_id: str, request: Request, response: Response):
    """Inspect one owner-scoped SKILL.md draft with real content, diff, and declared permissions."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        draft = get_skill_draft(
            draft_id,
            owner_principal_id=str(operator.principal.principal_id),
            owner_session_id=active_session_id,
        )
        response.headers["Cache-Control"] = "no-store"
        return {"draft": draft}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except SkillDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/skills/drafts/{draft_id}/activate")
async def activate_skill_draft_route(
    draft_id: str,
    req: SkillDraftActivateRequest,
    request: Request,
    response: Response,
):
    """Validate fail-closed, require lifecycle approval if elevated, write atomically (0o600, O_NOFOLLOW), pin digest, and reload SkillManager."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    owner_principal_id = str(operator.principal.principal_id)
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        _ensure_skill_manager_workspace_extensions_loaded()

        # Preflight ownership, status, revision, digest, schema, and suspicious-context checks
        # before creating or consuming any lifecycle approval record.
        draft = get_skill_draft(
            draft_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=active_session_id,
        )
        if draft["status"] != SkillDraftStatus.PENDING_REVIEW.value:
            raise SkillDraftError("skill_draft_not_pending", 409)
        if req.expected_revision is not None and int(draft["revision"]) != req.expected_revision:
            raise SkillDraftError("skill_draft_changed", 409)
        base_content = str(draft["draft_content"])
        base_digest = str(draft["draft_digest"] or "").strip().lower()
        computed_base_digest = hashlib.sha256(base_content.encode("utf-8")).hexdigest()
        if not base_digest or not hmac.compare_digest(base_digest, computed_base_digest):
            raise SkillDraftError(
                "skill_draft_digest_mismatch",
                409,
                "Stored draft content does not match its recorded SHA-256 digest",
            )
        clean_expected = req.expected_digest.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", clean_expected) or not hmac.compare_digest(
            base_digest, clean_expected
        ):
            raise SkillDraftError(
                "skill_draft_digest_mismatch",
                409,
                "Draft digest does not match expected_digest",
            )

        final_content = base_content if req.edited_content is None else req.edited_content
        source_kind = SkillDraftSourceKind(
            str(draft.get("source_kind") or SkillDraftSourceKind.TRACE.value)
        )
        validated = validate_skill_draft_for_activation(
            final_content,
            file_name=str(draft["file_name"]),
            expected_declared_permissions=(
                list(draft["declared_permissions"]) if req.edited_content is not None else None
            ),
            required_provenance_trace_id=(
                str(draft["provenance_trace_id"])
                if source_kind is SkillDraftSourceKind.TRACE
                else None
            ),
        )
        effective_digest = hashlib.sha256(final_content.encode("utf-8")).hexdigest()
        await _require_skill_activation_lifecycle_approval(
            draft_id=draft_id,
            draft_digest=base_digest,
            effective_digest=effective_digest,
            revision=int(draft["revision"]),
            skill_name=str(validated["skill_name"]),
            file_name=str(validated["file_name"]),
            requires_tools=list(validated["requires_tools"]),
            declared_permissions=list(validated["declared_permissions"]),
            elevated_permissions=list(validated["elevated_permissions"]),
            session_id=active_session_id,
        )

        result = activate_skill_draft(
            draft_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=active_session_id,
            expected_revision=int(draft["revision"]),
            expected_digest=base_digest,
            edited_content=req.edited_content,
            authority_check=assert_runtime_not_revoked,
        )
        response.headers["Cache-Control"] = "no-store"
        await log_integration_event(
            integration_type="skill_draft",
            name=str(result["draft"]["skill_name"]),
            outcome="succeeded",
            session_id=active_session_id,
            actor=owner_principal_id,
            principal_id=owner_principal_id,
            details={
                "action": "activate",
                "draft_id": draft_id,
                "source_kind": result["draft"].get("source_kind"),
                "draft_digest": result["draft"]["draft_digest"],
                "provenance_trace_id": result["draft"]["provenance_trace_id"],
                "declared_permissions": result["draft"]["declared_permissions"],
                "revision": result["draft"]["revision"],
            },
        )
        return result
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "skill_operator_required", "message": str(exc)}) from exc
    except SkillDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "skill_activation_invalid", "message": str(exc)}) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/skills/drafts/{draft_id}/reject")
async def reject_skill_draft_route(
    draft_id: str,
    req: SkillDraftRejectRequest,
    request: Request,
    response: Response,
):
    """Reject a pending SKILL.md draft without mutating active skills."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        result = reject_skill_draft(
            draft_id,
            owner_principal_id=str(operator.principal.principal_id),
            owner_session_id=active_session_id,
            expected_revision=req.expected_revision,
            reason=req.reason,
            authority_check=assert_runtime_not_revoked,
        )
        response.headers["Cache-Control"] = "no-store"
        await log_integration_event(
            integration_type="skill_draft",
            name=str(result["draft"]["skill_name"]),
            outcome="succeeded",
            session_id=active_session_id,
            actor=str(operator.principal.principal_id),
            principal_id=str(operator.principal.principal_id),
            details={
                "action": "reject",
                "draft_id": draft_id,
                "revision": result["draft"]["revision"],
            },
        )
        return result
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail={"code": "skill_operator_required", "message": str(exc)}) from exc
    except SkillDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    finally:
        reset_runtime_context(tokens)


@router.get("/skills/{name}/source")
async def get_skill_source(name: str, response: Response):
    skill = skill_manager.get_skill(name)
    if skill is None or not skill.file_path:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
    allowed_roots = tuple(
        root
        for root in (skill_manager._skills_dir, *skill_manager._manifest_roots)
        if root
    )
    try:
        content, content_sha256 = read_skill_file_safely(
            skill.file_path,
            max_bytes=MAX_SKILL_FILE_BYTES,
            allowed_roots=allowed_roots or None,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail={"code": "skill_source_forbidden", "message": "Skill source path is outside allowed roots"},
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' source file not found") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise HTTPException(
                status_code=403,
                detail={"code": "skill_symlink_forbidden", "message": "Skill source symlinks are forbidden"},
            ) from exc
        raise HTTPException(status_code=500, detail=f"Failed to read skill source: {exc}") from exc
    except ValueError as exc:
        code = str(exc)
        if code == "skill_file_too_large":
            raise HTTPException(
                status_code=413,
                detail={"code": "skill_file_too_large", "message": "Skill source exceeds maximum allowed size"},
            ) from exc
        raise HTTPException(
            status_code=403,
            detail={"code": "skill_source_forbidden", "message": "Skill source must be a regular UTF-8 file"},
        ) from exc
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "skill_source_invalid_utf8", "message": "Skill source is not valid UTF-8"},
        ) from exc
    response.headers["Cache-Control"] = "no-store"
    validation = _validate_skill_content(content, path=skill.file_path)
    return {
        "name": name,
        "file_path": skill.file_path,
        "content": content,
        "content_sha256": content_sha256,
        **validation,
    }


@router.post("/skills/validate")
async def validate_skill_draft(req: SkillDraftRequest):
    return _validate_skill_content(req.content, path=req.file_name or "<draft>")


@router.post("/skills/scan-trust-diff", response_model=TrustDiffReport)
async def scan_skill_trust_diff(
    req: SkillTrustDiffRequest,
    request: Request,
) -> TrustDiffReport:
    """Run deterministic, zero-LLM static Trust Diff scan on SKILL.md content."""
    _require_authenticated_capability_operator(request)
    report = scan_pack_trust_diff(
        content=req.content,
        previous_content=req.previous_content,
        previous_content_sha256=req.previous_content_sha256,
        approved_content_sha256=req.approved_content_sha256,
        allowed_hosts=req.allowed_hosts,
    )
    if req.enforce_freeze and report.update_frozen:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "skill_update_frozen",
                "message": report.freeze_reason,
                "report": report.model_dump(mode="json"),
            },
        )
    return report


async def _read_bounded_package_body(request: Request, model: type[BaseModel]):
    """Stream-read bounded package JSON before parsing; return Cache-Control: no-store on errors."""
    no_store = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=415,
            detail={"code": "skill_package_json_required", "message": "Content-Type must be application/json."},
            headers=no_store,
        )
    raw = bytearray()
    async with contextlib.aclosing(request.stream()) as body_chunks:
        async for chunk in body_chunks:
            if len(raw) + len(chunk) > MAX_PACKAGE_JSON_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "skill_package_request_too_large",
                        "message": f"Request body exceeds {MAX_PACKAGE_JSON_BYTES} bytes.",
                    },
                    headers=no_store,
                )
            raw.extend(chunk)
    try:
        return model.model_validate_json(bytes(raw))
    except ValidationError as exc:
        errors = [
            {"field": [str(part) for part in err["loc"]], "code": err["type"]}
            for err in exc.errors()[:32]
        ]
        raise HTTPException(
            status_code=422,
            detail={"code": "skill_package_fields_invalid", "errors": errors},
            headers=no_store,
        ) from None


@router.post("/skills/packages/inspect", response_model=SkillPackageInspectionReport)
async def inspect_skill_package_route(
    request: Request,
    response: Response,
) -> SkillPackageInspectionReport:
    """Inspect a local SHA-256/version-pinned skill package with zero disk writes."""
    no_store = {"Cache-Control": "no-store"}
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        req = await _read_bounded_package_body(request, SkillPackageInspectRequest)
        assert isinstance(req, SkillPackageInspectRequest)
        _ensure_skill_manager_workspace_extensions_loaded()
        report = inspect_skill_package(
            req.bundle,
            previous_content_sha256=req.previous_content_sha256,
            allowed_hosts=req.allowed_hosts,
            workspace_dir=settings.workspace_dir,
        )
        response.headers["Cache-Control"] = "no-store"
        return report
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
            headers=no_store,
        ) from exc
    except SkillPackageInstallError as exc:
        detail: dict[str, object] = {"code": exc.code, "message": exc.detail}
        if exc.report is not None:
            detail["report"] = exc.report
        raise HTTPException(status_code=exc.status_code, detail=detail, headers=no_store) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/skills/packages/install", response_model=SkillPackageInstallResult, status_code=201)
async def install_skill_package_route(
    request: Request,
    response: Response,
) -> SkillPackageInstallResult:
    """Install a reviewed SHA-256/version-pinned local skill package with zero ambient authority."""
    no_store = {"Cache-Control": "no-store"}
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    owner_principal_id = str(operator.principal.principal_id)
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        req = await _read_bounded_package_body(request, SkillPackageInstallRequest)
        assert isinstance(req, SkillPackageInstallRequest)
        _ensure_skill_manager_workspace_extensions_loaded()
        result = install_skill_package(req, workspace_dir=settings.workspace_dir)
        response.headers["Cache-Control"] = "no-store"
        audit_ok = await log_integration_event(
            integration_type="skill_package",
            name=f"{result.package_id}@{result.version}",
            outcome="succeeded",
            session_id=active_session_id,
            actor=owner_principal_id,
            principal_id=owner_principal_id,
            details={
                "action": "install_pinned",
                "package_id": result.package_id,
                "version": result.version,
                "package_sha256": result.package_sha256,
                "review_digest": result.review_digest,
                "pinned_skills": result.pinned_skills,
                "highest_severity": result.highest_severity.value,
                "has_critical_findings": result.has_critical_findings,
                "finding_count": result.finding_count,
                "allowed_hosts": list(req.allowed_hosts),
                "auto_update": False,
                "grants_authority": False,
            },
        )
        if not audit_ok:
            logger.warning(
                "Skill package install audit receipt was not persisted immediately for %s@%s",
                result.package_id,
                result.version,
            )
            return result.model_copy(update={"audit_logged": False})
        return result
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
            headers=no_store,
        ) from exc
    except SkillPackageInstallError as exc:
        error_detail: dict[str, object] = {"code": exc.code, "message": exc.detail}
        if exc.report is not None:
            error_detail["report"] = exc.report
        raise HTTPException(status_code=exc.status_code, detail=error_detail, headers=no_store) from exc
    finally:
        reset_runtime_context(tokens)


def _assert_skill_save_allowed(skill_name: str) -> None:
    if skill_manager._config_load_error is not None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "skills_config_unreadable",
                "message": "Skills configuration is unreadable or tampered; resolve skills-config.json before saving.",
            },
        )
    if skill_name in skill_manager._quarantined_skills:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "skill_name_collision",
                "message": f"Skill '{skill_name}' is currently quarantined and cannot be overwritten.",
            },
        )
    if skill_manager.get_pinned_digest(skill_name) is not None:
        existing = skill_manager.get_skill(skill_name)
        if existing is not None and getattr(existing, "source", "legacy") == "manifest":
            message = (
                f"Skill '{skill_name}' is manifest-managed and digest-pinned; "
                "update it in its extension package."
            )
        else:
            message = (
                f"Skill '{skill_name}' is digest-pinned; "
                "update it via the draft import and review flow."
            )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "skill_pinned_read_only",
                "message": message,
            },
        )


def _snapshot_regular_utf8_text(path: Path) -> str | None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, os.O_RDONLY | nofollow)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read().decode("utf-8")
    finally:
        if fd >= 0:
            os.close(fd)


def _restore_workspace_skill_snapshot(
    *,
    manifest_path: Path,
    prior_manifest_text: str | None,
    target_path: Path,
    prior_target_text: str | None,
) -> None:
    if prior_manifest_text is None:
        manifest_path.unlink(missing_ok=True)
    else:
        _atomic_write_text_0600(manifest_path, prior_manifest_text)
    if prior_target_text is None:
        target_path.unlink(missing_ok=True)
    else:
        _atomic_write_text_0600(target_path, prior_target_text)


@router.post("/skills/save")
async def save_skill_draft(req: SkillDraftRequest, request: Request, response: Response):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        if len(req.content.encode("utf-8")) > SKILL_MAX_IMPORT_BYTES:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "skill_content_too_large",
                    "message": "Skill content exceeds maximum byte size.",
                },
            )
        validation = _validate_skill_content(req.content, path=req.file_name or "<draft>")
        if not bool(validation["valid"]) or not isinstance(validation["skill"], dict):
            raise HTTPException(status_code=400, detail={"message": "Skill draft is invalid", **validation})
        suspicious_findings = find_suspicious_skill_context(req.content)
        if suspicious_findings:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "skill_suspicious_context_blocked",
                    "message": "Skill content contains suspicious prompt-bearing instructions.",
                    "findings": [
                        {
                            "code": finding.code,
                            "description": finding.description,
                            "excerpt": finding.excerpt,
                        }
                        for finding in suspicious_findings
                    ],
                },
            )
        file_name = _resolve_skill_file_name(
            req.file_name,
            default_name=_safe_markdown_filename(str(validation["skill"]["name"])),
        )
        validated = validate_skill_draft_for_activation(
            req.content,
            file_name=file_name,
            required_provenance_trace_id=None,
        )
        skill_name = str(validated["skill_name"])
        content_digest = hashlib.sha256(req.content.encode("utf-8")).hexdigest()
        _ensure_skill_manager_workspace_extensions_loaded()
        _assert_skill_save_allowed(skill_name)
        await _require_skill_activation_lifecycle_approval(
            draft_id=f"save:{file_name}",
            draft_digest=content_digest,
            effective_digest=content_digest,
            revision=1,
            skill_name=skill_name,
            file_name=file_name,
            requires_tools=list(validated["requires_tools"]),
            declared_permissions=list(validated["declared_permissions"]),
            elevated_permissions=list(validated["elevated_permissions"]),
            session_id=active_session_id,
        )
        assert_runtime_not_revoked()
        _assert_skill_save_allowed(skill_name)
        package_root = workspace_capability_package_root()
        manifest_path = package_root / "manifest.yaml"
        expected_target_path = package_root / expected_layout_prefixes("skills")[0] / file_name
        prior_manifest_text = _snapshot_regular_utf8_text(manifest_path)
        prior_target_text = _snapshot_regular_utf8_text(expected_target_path)
        try:
            target_path = str(save_workspace_contribution("skills", file_name=file_name, content=req.content))
        except ValueError as exc:
            if str(exc) == EVOLUTION_CANDIDATE_FILE_NAME_ERROR:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise
        pinned_here = False
        try:
            skill_manager.pin_skill_digest(skill_name, content_digest)
            pinned_here = True
            skills = skill_manager.reload()
        except Exception as exc:
            if pinned_here:
                try:
                    skill_manager.unpin_skill_digest(skill_name)
                except (OSError, ValueError) as pin_exc:
                    logger.error(
                        "Failed to unpin skill %s during /save rollback: %s",
                        skill_name,
                        pin_exc,
                    )
                    exc.add_note(f"pin_rollback_failed:{skill_name}:{pin_exc}")
            try:
                _restore_workspace_skill_snapshot(
                    manifest_path=manifest_path,
                    prior_manifest_text=prior_manifest_text,
                    target_path=Path(target_path),
                    prior_target_text=prior_target_text,
                )
            except (OSError, ValueError) as restore_exc:
                logger.error(
                    "Failed to roll back workspace files for skill %s during /save rollback: %s",
                    skill_name,
                    restore_exc,
                )
                exc.add_note(f"file_rollback_failed:{skill_name}:{restore_exc}")
            raise
        response.headers["Cache-Control"] = "no-store"
        await log_integration_event(
            integration_type="skill",
            name=skill_name,
            outcome="succeeded",
            details={
                "saved_path": target_path,
                "draft_digest": content_digest,
                "validation": validation,
            },
        )
        return {
            "status": "saved",
            "file_path": target_path,
            "draft_digest": content_digest,
            "skills": skills,
            **_validate_skill_content(req.content, path=target_path),
        }
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    except SkillDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.detail}) from exc
    finally:
        reset_runtime_context(tokens)


@router.put("/skills/{name}")
async def update_skill(name: str, req: UpdateSkillRequest, request: Request):
    """Enable or disable a skill."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        if req.enabled:
            ok = skill_manager.enable(name)
        else:
            ok = skill_manager.disable(name)
        if not ok:
            await log_integration_event(
                integration_type="skill",
                name=name,
                outcome="failed",
                details={
                    "status": "not_found",
                    "enabled": req.enabled,
                },
            )
            raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")
        await log_integration_event(
            integration_type="skill",
            name=name,
            outcome="succeeded",
            details={
                "enabled": req.enabled,
            },
        )
        return {"status": "updated", "name": name, "enabled": req.enabled}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    finally:
        reset_runtime_context(tokens)


@router.post("/skills/reload")
async def reload_skills(request: Request):
    """Re-scan the skills directory."""
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    try:
        assert_runtime_not_revoked()
        skills = skill_manager.reload()
        await log_integration_event(
            integration_type="skills",
            name="reload",
            outcome="succeeded",
            details={
                "count": len(skills),
                "enabled_count": sum(1 for skill in skills if skill.get("enabled", False)),
                "skill_names": [skill["name"] for skill in skills],
            },
        )
        return {"status": "reloaded", "count": len(skills), "skills": skills}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    finally:
        reset_runtime_context(tokens)
