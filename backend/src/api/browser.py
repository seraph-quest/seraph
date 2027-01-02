"""Browser provider inventory and live-control API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.agent.session import session_manager
from src.approval.runtime import get_current_session_id, reset_runtime_context, set_runtime_context
from src.api.capabilities import _require_authenticated_capability_operator
from src.api.chat import _begin_rest_revocation_watch, _end_rest_revocation_watch, _ensure_rest_authorized
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.auth.service import auth_enabled, bind_operator_principal, local_no_login_active
from src.browser.sessions import browser_session_runtime
from src.nodes.mesh import BrowserEdgeRelayDispatchRequest
from src.extensions.browser_providers import list_browser_provider_inventory
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.state import connector_enabled_overrides, load_extension_state_payload
from src.observer.manager import context_manager
from src.tools.browser_session_tool import _resolve_browser_provider
from src.tools.browser_tool import browse_webpage, redact_browser_error

router = APIRouter()

# V2 uses the canonical authenticated Root/Goal, not caller conversation IDs.
from src.browser.interaction_contracts import (
    InteractionPrepare, InteractionActionRequest, InteractionClose, InteractionCleanup, InteractionError,
)
from src.browser.sessions import profiled_interaction_sessions
from src.work_board.contracts import WorkBoardOwner


class InteractionOwner(WorkBoardOwner):
    authenticated_token_hash: str | None = Field(default=None, exclude=True, repr=False)


def _interaction_owner(request: Request):
    from src.api.work_board import _operator, _owner
    from src.security.trust_contract import AuthorityGrant
    operator = _operator(request)
    grants = {getattr(v, "value", v) for v in operator.principal.grants}
    if AuthorityGrant.CAPABILITY_EXECUTE.value not in grants:
        raise HTTPException(403, detail={"code": "browser_current_operator_grant_required"})
    bound = _owner(operator)
    return InteractionOwner(principal_id=bound.principal_id, session_id=bound.session_id,
        authenticated_token_hash=getattr(operator, "_token_hash", None))


async def _interaction_response(call):
    from src.work_board.repository import BoardError
    from src.workflows.job_runtime import DurableJobError
    try:
        return await call
    except InteractionError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None
    except BoardError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None
    except DurableJobError:
        raise HTTPException(409, detail={"code": "browser_durable_job_conflict"}) from None
    except asyncio.TimeoutError:
        raise HTTPException(409, detail={"code": "browser_original_deadline_expired"}) from None


class BrowserDownloadRequest(BaseModel):
    """Exact operator-granted public file URLs (C5.3); uploads are never accepted."""
    model_config = ConfigDict(extra="forbid")
    request_key: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    urls: list[str] = Field(min_length=1, max_length=2)
    redirect_urls: list[str] = Field(default_factory=list, max_length=6)


def _download_owner(request: Request) -> dict:
    owner = _interaction_owner(request)
    return {"principal_id": owner.principal_id, "session_id": owner.session_id}


_DOWNLOAD_STATUS = {"download_not_found": 404, "browser_native_boot_proof_unavailable": 503,
                    "browser_interaction_runtime_unavailable": 503, "browser_cleanup_witness_unavailable": 503,
                    "browser_capability_unavailable": 503}


@router.post("/browser/downloads")
async def start_browser_downloads(request: Request, body: BrowserDownloadRequest):
    from src.browser.downloads import DownloadError, DownloadGrant, run_download_request
    from src.browser.interaction_contracts import digest
    owner = _download_owner(request)
    try:
        grant = DownloadGrant(urls=body.urls, redirect_urls=body.redirect_urls)
    except ValueError:
        raise HTTPException(422, detail={"code": "download_grant_invalid"}) from None
    job_id = "browser-download-" + digest([owner["principal_id"], owner["session_id"], body.request_key])[:32]
    try:
        return await run_download_request(grant, job_id=job_id, owner=owner)
    except DownloadError as exc:
        raise HTTPException(_DOWNLOAD_STATUS.get(exc.code, 409), detail={"code": exc.code}) from None


@router.get("/browser/downloads/{artifact_id}")
async def inspect_browser_download(request: Request, artifact_id: str):
    from src.browser.downloads import DownloadError, DownloadQuarantine
    try:
        return DownloadQuarantine().inspect(artifact_id, owner=_download_owner(request))
    except DownloadError as exc:
        raise HTTPException(404 if exc.code == "download_not_found" else 409, detail={"code": exc.code}) from None


@router.delete("/browser/downloads/{artifact_id}")
async def revoke_browser_download(request: Request, artifact_id: str):
    from src.browser.downloads import DownloadError, DownloadQuarantine
    try:
        return {"revoked": DownloadQuarantine().revoke(artifact_id, owner=_download_owner(request))}
    except DownloadError as exc:
        raise HTTPException(404, detail={"code": exc.code}) from None


@router.get("/capabilities/browser-interactions/profiles")
async def interaction_profiles(request: Request):
    owner = _interaction_owner(request)
    from src.browser.task_lane import browser_task_lane_wait_reason
    from src.browser.task_runner import _playwright_browser_executable_present
    from src.db import engine
    from src.browser.task_lane import native_boot_session
    continuity_reason = None
    async with engine.get_session() as db:
        try:
            await profiled_interaction_sessions._stable_root(db, owner)
        except InteractionError as exc:
            continuity_reason = exc.code
    continuity_reason = continuity_reason or ("browser_native_boot_proof_unavailable" if native_boot_session() is None else None)
    ready = profiled_interaction_sessions.started and (
        profiled_interaction_sessions.browser_launcher is not None or _playwright_browser_executable_present()) and not continuity_reason
    return {"capability_id": "browser.interact.v2",
        "runtime_state": "active" if ready else "inactive",
        "blocked_reason": continuity_reason or browser_task_lane_wait_reason(settings.workspace_dir) or (
            "browser_interaction_runtime_unavailable" if profiled_interaction_sessions.started and not ready else None), "profiles": [{
        "id": "httpbin.forms.v1", "url": "https://httpbin.org/forms/post",
        "name": "HTTPBin public form preview", "authenticated": False,
        "read_effect": "One public document contact and site access logging",
        "preparation": "offline", "submission": "blocked_exact_effect_authority_required",
        "max_actions": 20, "max_origins": 1, "max_runtime_seconds": 180,
        "private_field_max_bytes": 2048, "no_learning": True}]}


@router.post("/capabilities/browser-interactions/jobs")
async def open_interaction(request: Request, body: InteractionPrepare):
    return await _interaction_response(profiled_interaction_sessions.open(_interaction_owner(request), body))


@router.get("/capabilities/browser-interactions/jobs")
async def list_interactions(request: Request):
    return await _interaction_response(profiled_interaction_sessions.list_jobs(_interaction_owner(request)))


@router.get("/capabilities/browser-interactions/jobs/cleanup-candidates")
async def browser_cleanup_candidates(request: Request):
    return await _interaction_response(profiled_interaction_sessions.cleanup_candidates(_interaction_owner(request)))


@router.post("/capabilities/browser-interactions/jobs/{job_id}/cleanup")
async def reconcile_browser_cleanup(request: Request, job_id: str, body: InteractionCleanup):
    return await _interaction_response(profiled_interaction_sessions.reconcile_cleanup(_interaction_owner(request), job_id))


@router.get("/capabilities/browser-interactions/jobs/{job_id}")
async def inspect_interaction(request: Request, job_id: str):
    return await _interaction_response(profiled_interaction_sessions.inspect(_interaction_owner(request), job_id))


@router.get("/capabilities/browser-interactions/requests/{request_key}")
async def inspect_interaction_request(request: Request, request_key: str):
    import uuid
    from src.browser.interaction_contracts import digest
    try:
        if str(uuid.UUID(request_key)) != request_key:
            raise ValueError()
    except ValueError:
        raise HTTPException(422, detail={"code": "browser_request_key_invalid"}) from None
    owner = _interaction_owner(request)
    job_id = "browser-interact-" + digest([owner.principal_id, owner.session_id, request_key])[:32]
    return await _interaction_response(profiled_interaction_sessions.inspect(owner, job_id))


@router.post("/capabilities/browser-interactions/jobs/{job_id}/actions")
async def action_interaction(request: Request, job_id: str, body: InteractionActionRequest):
    return await _interaction_response(profiled_interaction_sessions.action(_interaction_owner(request), job_id, body))


@router.post("/capabilities/browser-interactions/jobs/{job_id}/close")
async def close_interaction(request: Request, job_id: str, body: InteractionClose):
    return await _interaction_response(profiled_interaction_sessions.close(_interaction_owner(request), job_id, body))


@router.post("/capabilities/browser-interactions/jobs/{job_id}/snapshot")
async def refresh_interaction(request: Request, job_id: str, body: InteractionClose):
    return await _interaction_response(profiled_interaction_sessions.refresh(_interaction_owner(request), job_id, body))


class BrowserSessionOpenRequest(BaseModel):
    owner_session_id: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    provider: str = ""
    capture: Literal["extract", "html", "screenshot"] = "extract"


class BrowserSessionSnapshotRequest(BaseModel):
    owner_session_id: str = Field(..., min_length=1)
    capture: Literal["extract", "html", "screenshot"] = "extract"


class BrowserSessionControlRequest(BaseModel):
    owner_session_id: str = Field(..., min_length=1)
    action: Literal["quarantine", "recover", "reset_partition", "replay_snapshot", "close"]
    reason: str = ""
    acknowledge_degraded_fallback: bool = False


class BrowserComputerUseControlActionRequest(BrowserSessionControlRequest):
    session_id: str = Field(..., min_length=1)


async def _capture_or_raise(url: str, capture: str) -> str:
    assert_runtime_not_revoked()
    content = await asyncio.to_thread(browse_webpage, url.strip(), action=capture)
    if str(content or "").startswith("Error:"):
        raise HTTPException(status_code=400, detail=redact_browser_error(content))
    return content


def _metadata_only_session_payload(payload: dict[str, object] | None) -> dict[str, object] | None:
    if payload is None:
        return None
    metadata = dict(payload)
    metadata.pop("content", None)
    return metadata


async def _bind_browser_operator(request: Request, owner_session_id: str | None):
    """Bind browser authority to the authenticated operator's conversation.

    The authentication cookie session is the revocation handle for the
    operator. Chat and WebSocket ingress then bind that operator principal to
    the server-created conversation session, which is the owner persisted by
    the browser runtime and sent by the cockpit. Browser routes use that same
    conversation identity; the caller-supplied value is never authority on its
    own. If an execution context is already active, the request owner must
    match it so a nested request cannot switch to another browser owner.

    The current operator authentication model has one authenticated operator
    principal, so the middleware-bound principal is the server-side relation
    for every conversation session it creates. A future multi-operator owner
    relation must be added at the session boundary before that model changes.
    """
    operator = _require_authenticated_capability_operator(request)
    if owner_session_id is not None and not str(owner_session_id).strip():
        raise HTTPException(
            status_code=422,
            detail={"code": "browser_owner_session_required"},
        )
    requested_session_id = str(owner_session_id or "").strip()
    active_runtime_session_id = get_current_session_id()
    if (
        active_runtime_session_id
        and requested_session_id
        and requested_session_id != active_runtime_session_id
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "browser_owner_session_mismatch"},
        )
    canonical_owner_session_id = requested_session_id or active_runtime_session_id or None
    if canonical_owner_session_id and not active_runtime_session_id and (auth_enabled() or local_no_login_active()):
        conversation = await session_manager.get(canonical_owner_session_id)
        if (
            conversation is None
            or conversation.owner_principal_id != operator.principal.principal_id
        ):
            raise HTTPException(
                status_code=403,
                detail={"code": "browser_owner_session_forbidden"},
            )
    context_session_id = canonical_owner_session_id or operator.session_id
    tokens = set_runtime_context(
        context_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, context_session_id),
    )
    return canonical_owner_session_id, tokens


async def _bind_browser_read_operator(request: Request, owner_session_id: str | None):
    """Keep read routes on the same canonical authority path as mutators."""

    return await _bind_browser_operator(request, owner_session_id)


@asynccontextmanager
async def _browser_request_authority(
    request: Request,
    owner_session_id: str | None,
) -> AsyncIterator[str | None]:
    """Authorize, watch, and clean up one browser request."""

    bound_owner_session_id, tokens = await _bind_browser_operator(request, owner_session_id)
    revocation_scope = None
    try:
        revocation_scope = _begin_rest_revocation_watch(request)
        assert_runtime_not_revoked()
        yield bound_owner_session_id
        await _ensure_rest_authorized(request, revocation_scope)
        assert_runtime_not_revoked()
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked."},
        ) from exc
    finally:
        await _end_rest_revocation_watch(revocation_scope)
        reset_runtime_context(tokens)


def _browser_provider_inventory_payload() -> dict[str, object]:
    state_payload = load_extension_state_payload()
    state_by_id = state_payload.get("extensions")
    snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    inventory = list_browser_provider_inventory(
        snapshot.list_contributions("browser_providers"),
        state_by_id=state_by_id if isinstance(state_by_id, dict) else None,
        enabled_overrides=connector_enabled_overrides(state_by_id if isinstance(state_by_id, dict) else None),
    )
    return {
        "providers": [
            {
                "extension_id": item.extension_id,
                "name": item.name,
                "provider_kind": item.provider_kind,
                "description": item.description,
                "enabled": item.enabled,
                "configured": item.configured,
                "selected": item.selected,
                "execution_mode": item.execution_mode,
                "runtime_state": item.runtime_state,
                "config_keys": list(item.config_keys),
                "requires_network": item.requires_network,
                "requires_daemon": item.requires_daemon,
                "capabilities": list(item.capabilities),
                "reference": item.reference,
                "credential_surface": item.credential_surface,
                "cookie_scope": item.cookie_scope,
                "profile_persistence": item.profile_persistence,
                "owner_scope": item.owner_scope,
                "remote_transport": item.remote_transport,
                "fallback_policy": item.fallback_policy,
            }
            for item in inventory
        ]
    }


@router.get("/browser/providers")
async def list_browser_providers(
    http_request: Request,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id):
        payload = _browser_provider_inventory_payload()
        return payload


async def _browser_provider_payload() -> dict[str, object]:
    return _browser_provider_inventory_payload()


@router.get("/browser/sessions")
async def list_browser_sessions(
    http_request: Request,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id) as bound_owner_session_id:
        sessions = browser_session_runtime.list_sessions(owner_session_id=bound_owner_session_id)
        journal = browser_session_runtime.list_journal(owner_session_id=bound_owner_session_id)
        return {
            "owner_session_id": bound_owner_session_id,
            "sessions": sessions,
            "journal": journal,
        }


@router.post("/browser/sessions")
async def open_browser_session(request: BrowserSessionOpenRequest, http_request: Request):
    async with _browser_request_authority(http_request, request.owner_session_id) as owner_session_id:
        provider_info, provider_error = _resolve_browser_provider(request.provider)
        if provider_error:
            raise HTTPException(status_code=400, detail=provider_error)
        assert_runtime_not_revoked()
        content = await _capture_or_raise(request.url, request.capture)
        assert_runtime_not_revoked()
        payload = browser_session_runtime.open_session(
            owner_session_id=owner_session_id,
            url=request.url.strip(),
            provider_name=provider_info["provider_name"],
            provider_kind=provider_info["provider_kind"],
            execution_mode=provider_info["execution_mode"],
            capture=request.capture,
            content=content,
        )
        return {"session": _metadata_only_session_payload(payload)}


@router.get("/browser/sessions/{session_id}")
async def get_browser_session(
    session_id: str,
    http_request: Request,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id) as bound_owner_session_id:
        payload = browser_session_runtime.get_session(
            session_id,
            owner_session_id=bound_owner_session_id,
        )
        if payload is None:
            raise HTTPException(status_code=404, detail="browser_session_not_found")
        metadata = _metadata_only_session_payload(payload)
        return {"session": metadata}


@router.post("/browser/sessions/{session_id}/snapshot")
async def snapshot_browser_session(
    session_id: str,
    request: BrowserSessionSnapshotRequest,
    http_request: Request,
):
    async with _browser_request_authority(http_request, request.owner_session_id) as owner_session_id:
        session = browser_session_runtime.get_session(
            session_id,
            owner_session_id=owner_session_id,
        )
        if session is None:
            raise HTTPException(status_code=404, detail="browser_session_not_found")
        if session.get("replayable") is False:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "session_replay_unavailable_after_reload",
                    "session": session,
                },
            )
        capture_url = browser_session_runtime.get_session_capture_url(
            session_id,
            owner_session_id=owner_session_id,
        )
        if capture_url is None:
            raise HTTPException(status_code=404, detail="browser_session_not_found")
        assert_runtime_not_revoked()
        content = await _capture_or_raise(capture_url, request.capture)
        assert_runtime_not_revoked()
        payload = browser_session_runtime.snapshot_session(
            owner_session_id=owner_session_id,
            session_id=session_id,
            capture=request.capture,
            content=content,
        )
        if isinstance(payload, dict) and payload.get("error") == "session_quarantined":
            raise HTTPException(status_code=409, detail=payload)
        return {"session": _metadata_only_session_payload(payload)}


@router.get("/browser/sessions/{session_id}/journal")
async def get_browser_session_journal(
    session_id: str,
    http_request: Request,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id) as bound_owner_session_id:
        if browser_session_runtime.get_session(
            session_id,
            owner_session_id=bound_owner_session_id,
        ) is None:
            raise HTTPException(status_code=404, detail="browser_session_not_found")
        journal = browser_session_runtime.list_journal(
            owner_session_id=bound_owner_session_id,
            session_id=session_id,
        )
        return {
            "owner_session_id": bound_owner_session_id,
            "session_id": session_id,
            "journal": journal,
        }


@router.get("/browser/refs/{ref:path}")
async def read_browser_ref(
    ref: str,
    http_request: Request,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id) as bound_owner_session_id:
        payload = browser_session_runtime.read_ref(ref, owner_session_id=bound_owner_session_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="browser_ref_not_found")
        return {"ref": payload}


@router.post("/browser/sessions/{session_id}/control")
async def control_browser_session(
    session_id: str,
    request: BrowserSessionControlRequest,
    http_request: Request,
):
    async with _browser_request_authority(http_request, request.owner_session_id) as owner_session_id:
        if request.action == "replay_snapshot":
            replay_state = browser_session_runtime.validate_replay_session(
                session_id,
                owner_session_id=owner_session_id,
                acknowledge_degraded_fallback=request.acknowledge_degraded_fallback,
            )
            if replay_state is None:
                raise HTTPException(status_code=404, detail="browser_session_not_found")
            if isinstance(replay_state, dict) and replay_state.get("error"):
                raise HTTPException(status_code=409, detail=replay_state)
            session = replay_state["session"]
            capture = str(session.get("latest_capture") or "extract")
            assert_runtime_not_revoked()
            capture_url = browser_session_runtime.get_session_capture_url(
                session_id,
                owner_session_id=owner_session_id,
            )
            if capture_url is None:
                raise HTTPException(status_code=404, detail="browser_session_not_found")
            assert_runtime_not_revoked()
            content = await _capture_or_raise(capture_url, capture)
            assert_runtime_not_revoked()
            payload = browser_session_runtime.snapshot_session(
                owner_session_id=owner_session_id,
                session_id=session_id,
                capture=capture,
                content=content,
            )
            if isinstance(payload, dict) and payload.get("error") == "session_quarantined":
                raise HTTPException(status_code=409, detail=payload)
            assert_runtime_not_revoked()
            result = browser_session_runtime.control_session(
                session_id,
                owner_session_id=owner_session_id,
                action=request.action,
                reason=request.reason,
                acknowledge_degraded_fallback=request.acknowledge_degraded_fallback,
            )
            if result is None:
                raise HTTPException(status_code=404, detail="browser_session_not_found")
            if isinstance(result, dict) and result.get("error"):
                raise HTTPException(status_code=409, detail=result)
            refreshed = browser_session_runtime.get_session(
                session_id,
                owner_session_id=owner_session_id,
            )
            result["session"] = refreshed or payload
            return result

        assert_runtime_not_revoked()
        if request.action.strip().lower() == "close" and owner_session_id:
            from src.browser.live_runtime import live_browser_runtime
            try:
                await asyncio.to_thread(
                    live_browser_runtime.close_session,
                    owner_session_id=owner_session_id,
                    session_id=session_id,
                )
            except Exception:
                pass
        result = browser_session_runtime.control_session(
            session_id,
            owner_session_id=owner_session_id,
            action=request.action,
            reason=request.reason,
            acknowledge_degraded_fallback=request.acknowledge_degraded_fallback,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="browser_session_not_found")
        if isinstance(result, dict) and result.get("error"):
            raise HTTPException(status_code=409, detail=result)
        return result


@router.delete("/browser/sessions/{session_id}")
async def close_browser_session(
    http_request: Request,
    session_id: str,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id) as owner_session_id:
        from src.browser.live_runtime import live_browser_runtime
        try:
            await asyncio.to_thread(
                live_browser_runtime.close_session,
                owner_session_id=owner_session_id,
                session_id=session_id,
            )
        except Exception:
            pass
        payload = browser_session_runtime.close_session(session_id, owner_session_id=owner_session_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="browser_session_not_found")
        return {"session": payload}


@router.get("/operator/browser-computer-use-control")
async def browser_computer_use_control(
    http_request: Request,
    owner_session_id: str = Query(..., min_length=1),
):
    async with _browser_request_authority(http_request, owner_session_id) as bound_owner_session_id:
        provider_payload = await _browser_provider_payload()
        sessions = browser_session_runtime.list_sessions(owner_session_id=bound_owner_session_id)
        journal = browser_session_runtime.list_journal(owner_session_id=bound_owner_session_id)
        return {
            "owner_session_id": bound_owner_session_id,
            "providers": provider_payload["providers"],
            "sessions": sessions,
            "journal": journal,
            "blocked_claims": [
                "safe_browser_automation",
                "safe_autonomous_computer_use",
                "full_browser_parity",
                "arbitrary_credentialed_browsing_safety",
                "production_browser_automation_readiness",
            ],
        }


@router.post("/operator/browser-computer-use-control/actions")
async def browser_computer_use_control_action(
    request: BrowserComputerUseControlActionRequest,
    http_request: Request,
):
    return await control_browser_session(request.session_id, request, http_request)


# ─── Dedicated operator-owned Chrome profile (#1316) ────────────────────────


class DedicatedProfileConfigureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    profile_slug: str = Field(min_length=1, max_length=48)
    allowed_origins: list[str] = Field(default_factory=list, max_length=16)
    acknowledge_dedicated_only: bool
    profile_path_hint: str | None = Field(default=None, max_length=512)
    expected_revision: int | None = Field(default=None, ge=1)


class DedicatedProfileRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=1)


def _call_dedicated_profile(fn):
    from src.browser.dedicated_profile import DedicatedProfileError

    try:
        return fn()
    except DedicatedProfileError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None


@router.get("/browser/dedicated-profile")
async def get_dedicated_browser_profile(request: Request):
    from src.browser.dedicated_profile import dedicated_browser_profile_service

    owner = _interaction_owner(request)
    return _call_dedicated_profile(
        lambda: dedicated_browser_profile_service.inspect(owner.principal_id, owner.session_id)
    )


@router.post("/browser/dedicated-profile/configure")
async def configure_dedicated_browser_profile(request: Request, body: DedicatedProfileConfigureRequest):
    from src.browser.dedicated_profile import dedicated_browser_profile_service

    owner = _interaction_owner(request)
    return _call_dedicated_profile(
        lambda: dedicated_browser_profile_service.configure(
            owner.principal_id,
            owner.session_id,
            profile_slug=body.profile_slug,
            allowed_origins=body.allowed_origins,
            acknowledge_dedicated_only=body.acknowledge_dedicated_only,
            profile_path_hint=body.profile_path_hint,
            expected_revision=body.expected_revision,
        )
    )


@router.post("/browser/dedicated-profile/session/open")
async def open_dedicated_browser_profile_session(request: Request):
    from src.browser.dedicated_profile import dedicated_browser_profile_service

    owner = _interaction_owner(request)
    return await asyncio.to_thread(
        _call_dedicated_profile,
        lambda: dedicated_browser_profile_service.open_session(owner.principal_id, owner.session_id),
    )


@router.post("/browser/dedicated-profile/kill-switch")
async def kill_switch_dedicated_browser_profile(request: Request, body: DedicatedProfileRevisionRequest):
    from src.browser.dedicated_profile import dedicated_browser_profile_service

    owner = _interaction_owner(request)
    return await asyncio.to_thread(
        _call_dedicated_profile,
        lambda: dedicated_browser_profile_service.activate_kill_switch(
            owner.principal_id,
            owner.session_id,
            expected_revision=body.expected_revision,
        ),
    )


@router.post("/browser/dedicated-profile/reset-kill-switch")
async def reset_kill_switch_dedicated_browser_profile(request: Request, body: DedicatedProfileRevisionRequest):
    from src.browser.dedicated_profile import dedicated_browser_profile_service

    owner = _interaction_owner(request)
    return _call_dedicated_profile(
        lambda: dedicated_browser_profile_service.reset_kill_switch(
            owner.principal_id,
            owner.session_id,
            expected_revision=body.expected_revision,
        )
    )


@router.post("/browser/dedicated-profile/revoke")
async def revoke_dedicated_browser_profile(request: Request, body: DedicatedProfileRevisionRequest):
    from src.browser.dedicated_profile import dedicated_browser_profile_service

    owner = _interaction_owner(request)
    return await asyncio.to_thread(
        _call_dedicated_profile,
        lambda: dedicated_browser_profile_service.revoke(
            owner.principal_id,
            owner.session_id,
            expected_revision=body.expected_revision,
        ),
    )


# ─── Paired-phone 2FA / CAPTCHA handoff (#1316) ────────────────────────────

from src.browser.phone_handoff import (
    BrowserPhoneHandoffError,
    HandoffReason,
    HandoffResolution,
    browser_phone_handoff_service,
)


class DedicatedProfileHandoffCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    origin: str = Field(min_length=1, max_length=256)
    reason: HandoffReason = Field(strict=False)
    challenge_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    challenge_context: str | None = Field(default=None, max_length=256)
    ttl_seconds: int = Field(default=300, ge=30, le=900)
    phone_node_id: str | None = Field(default=None, min_length=1, max_length=128)


class DedicatedProfileHandoffResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    resolution: HandoffResolution = Field(strict=False)
    expected_challenge_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def _dedicated_profile_operator(request: Request):
    from src.api.work_board import _operator
    from src.security.trust_contract import AuthorityGrant

    operator = _operator(request)
    grants = {getattr(v, "value", v) for v in operator.principal.grants}
    if AuthorityGrant.CAPABILITY_EXECUTE.value not in grants:
        raise HTTPException(403, detail={"code": "browser_current_operator_grant_required"})
    return operator


@router.post("/browser/dedicated-profile/handoffs")
async def create_dedicated_browser_profile_handoff(
    request: Request,
    response: Response,
    body: DedicatedProfileHandoffCreateRequest,
):
    operator = _dedicated_profile_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await browser_phone_handoff_service.create_handoff(
            operator,
            origin=body.origin,
            reason=body.reason,
            challenge_digest=body.challenge_digest,
            challenge_context=body.challenge_context,
            ttl_seconds=body.ttl_seconds,
            phone_node_id=body.phone_node_id,
        )
    except BrowserPhoneHandoffError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None


@router.get("/browser/dedicated-profile/handoffs")
async def list_dedicated_browser_profile_handoffs(
    request: Request,
    response: Response,
    include_resolved: bool = Query(default=False),
):
    from src.auth.coach_phone import CoachPhoneOperator, require_current_coach_phone_owner
    from src.auth.service import AuthFailure
    from src.db.engine import get_session

    operator = _dedicated_profile_operator(request)
    if isinstance(operator, CoachPhoneOperator):
        try:
            async with get_session() as db:
                await require_current_coach_phone_owner(db, operator)
        except AuthFailure as exc:
            raise HTTPException(status_code=401, detail={"code": exc.code}) from None
    response.headers["Cache-Control"] = "no-store"
    try:
        handoffs = await asyncio.to_thread(
            browser_phone_handoff_service.list_handoffs,
            operator,
            include_resolved=include_resolved,
        )
    except BrowserPhoneHandoffError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None
    return {"handoffs": handoffs}


@router.post("/browser/dedicated-profile/handoffs/{handoff_id}/resolve")
async def resolve_dedicated_browser_profile_handoff(
    request: Request,
    response: Response,
    handoff_id: str,
    body: DedicatedProfileHandoffResolveRequest,
):
    from sqlalchemy import text

    from src.auth.coach_phone import CoachPhoneOperator, require_current_coach_phone_owner
    from src.auth.service import AuthFailure
    from src.db.engine import get_session

    operator = _dedicated_profile_operator(request)
    response.headers["Cache-Control"] = "no-store"
    if isinstance(operator, CoachPhoneOperator):
        # Phone resolutions always require the exact challenge digest for both cleared and cancelled.
        if not body.expected_challenge_digest:
            raise HTTPException(422, detail={"code": "browser_handoff_digest_required"})
        try:
            async with get_session() as db:
                # Hold BEGIN IMMEDIATE so revoke_coach_phone cannot interleave between
                # pairing verification and persisting the handoff resolution.
                await db.execute(text("BEGIN IMMEDIATE"))
                try:
                    await require_current_coach_phone_owner(db, operator)
                except AuthFailure as exc:
                    raise HTTPException(status_code=401, detail={"code": exc.code}) from None
                return await asyncio.to_thread(
                    browser_phone_handoff_service.resolve_handoff,
                    operator,
                    handoff_id,
                    resolution=body.resolution,
                    expected_challenge_digest=body.expected_challenge_digest,
                )
        except BrowserPhoneHandoffError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code}) from None
    try:
        return await asyncio.to_thread(
            browser_phone_handoff_service.resolve_handoff,
            operator,
            handoff_id,
            resolution=body.resolution,
            expected_challenge_digest=body.expected_challenge_digest,
        )
    except BrowserPhoneHandoffError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None


# ─── Mac Edge Relay (dsh-browser-agent) dispatch (#1316) ────────────────────

_URL_ARG_KEY_PARTS = ("url", "uri", "href", "origin", "endpoint")
_NON_HTTP_SCHEME_PREFIXES = ("file://", "ftp://", "ws://", "wss://", "javascript:", "data:")
_MAX_URL_SCAN_DEPTH = 8
_MAX_URL_SCAN_NODES = 256


def _validate_edge_relay_arguments_urls(
    arguments: object,
    *,
    allowed_origins: tuple[str, ...],
) -> None:
    """Recursively enforce ``site_policy.py`` and profile ``allowed_origins`` on URL-bearing args."""
    from src.security.site_policy import evaluate_site_access
    from src.tools.browser_tool import _normalize_request_origin

    normalized_allowlist = {_normalize_request_origin(origin) for origin in allowed_origins if origin}
    visited_nodes = 0

    def _walk(value: object, *, key_hint: str, depth: int) -> None:
        nonlocal visited_nodes
        visited_nodes += 1
        if depth > _MAX_URL_SCAN_DEPTH or visited_nodes > _MAX_URL_SCAN_NODES:
            raise HTTPException(400, detail={"code": "browser_edge_relay_arguments_too_complex"})
        if isinstance(value, dict):
            for k, v in value.items():
                _walk(v, key_hint=str(k).strip().lower(), depth=depth + 1)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                _walk(item, key_hint=key_hint, depth=depth + 1)
            return
        if not isinstance(value, str):
            return
        stripped = value.strip()
        if not stripped:
            return
        lower = stripped.lower()
        is_url_key = any(part in key_hint for part in _URL_ARG_KEY_PARTS)
        looks_like_url = (
            lower.startswith(("http://", "https://"))
            or lower.startswith(_NON_HTTP_SCHEME_PREFIXES)
            or "://" in lower
        )
        if not (is_url_key or looks_like_url):
            return
        if not lower.startswith(("http://", "https://")):
            raise HTTPException(403, detail={"code": "browser_edge_relay_url_blocked"})
        decision = evaluate_site_access(stripped, resolve_dns=True)
        if not decision.allowed:
            raise HTTPException(403, detail={"code": "browser_edge_relay_url_blocked"})
        origin = _normalize_request_origin(stripped)
        if not origin:
            raise HTTPException(403, detail={"code": "browser_edge_relay_url_blocked"})
        if normalized_allowlist and origin not in normalized_allowlist:
            raise HTTPException(403, detail={"code": "browser_edge_relay_origin_not_allowed"})

    _walk(arguments, key_hint="", depth=0)


@router.get("/browser/edge-relay")
async def get_browser_edge_relay_status(
    request: Request,
    response: Response,
):
    from src.browser.dedicated_profile import (
        DedicatedBrowserProfileState,
        dedicated_browser_profile_service,
    )
    from src.nodes.mesh import build_browser_edge_relay_status

    operator = _dedicated_profile_operator(request)
    response.headers["Cache-Control"] = "no-store"
    profile = dedicated_browser_profile_service.inspect(
        operator.principal.principal_id,
        operator.session_id,
    )
    status = build_browser_edge_relay_status(
        operator,
        kill_switch_active=bool(profile.get("kill_switch_active")),
        profile_revoked=profile.get("state") == DedicatedBrowserProfileState.REVOKED.value,
        profile_state=str(profile.get("state") or DedicatedBrowserProfileState.DISABLED.value),
    )
    return status.model_dump(mode="json")


@router.post("/browser/edge-relay/dispatch")
async def dispatch_browser_edge_relay(
    request: Request,
    response: Response,
    body: BrowserEdgeRelayDispatchRequest,
):
    from src.browser.dedicated_profile import (
        DedicatedBrowserProfileState,
        dedicated_browser_profile_service,
    )
    from src.nodes.mesh import (
        BROWSER_EDGE_RELAY_SERVER,
        MeshDispatchAction,
        MeshError,
        MeshNodeStatus,
        NodeCapabilityState,
        build_browser_edge_relay_status,
        dispatch_to_mesh_node,
    )

    operator = _dedicated_profile_operator(request)
    response.headers["Cache-Control"] = "no-store"

    if body.server_name != BROWSER_EDGE_RELAY_SERVER:
        raise HTTPException(403, detail={"code": "browser_edge_server_forbidden"})

    profile = dedicated_browser_profile_service.inspect(
        operator.principal.principal_id,
        operator.session_id,
    )
    profile_revoked = profile.get("state") == DedicatedBrowserProfileState.REVOKED.value
    kill_switch_active = bool(profile.get("kill_switch_active"))
    if profile_revoked:
        raise HTTPException(409, detail={"code": "browser_profile_revoked"})
    if kill_switch_active:
        raise HTTPException(409, detail={"code": "browser_profile_kill_switch_active"})
    if profile.get("paused_handoff_id"):
        raise HTTPException(409, detail={"code": "browser_profile_paused_for_handoff"})

    relay_status = build_browser_edge_relay_status(
        operator,
        kill_switch_active=kill_switch_active,
        profile_revoked=profile_revoked,
        profile_state=str(profile.get("state") or DedicatedBrowserProfileState.DISABLED.value),
    )
    if not relay_status.paired_browser_nodes:
        raise HTTPException(503, detail={"code": "no_paired_browser_edge_node"})
    matched_node = next(
        (node for node in relay_status.paired_browser_nodes if node.node_id == body.node_id),
        None,
    )
    if matched_node is None:
        raise HTTPException(403, detail={"code": "browser_edge_node_capability_missing"})
    if matched_node.status is not MeshNodeStatus.ONLINE:
        raise HTTPException(409, detail={"code": "browser_edge_node_offline"})
    if not matched_node.can_dispatch:
        raise HTTPException(403, detail={"code": "node_dispatch_forbidden"})
    if matched_node.browser_capability_state is not NodeCapabilityState.READY:
        raise HTTPException(409, detail={"code": "browser_edge_node_capability_not_ready"})
    if not relay_status.available:
        raise HTTPException(
            409,
            detail={"code": relay_status.blocked_reason or "browser_edge_relay_unavailable"},
        )

    allowed_origins = tuple(str(o) for o in (profile.get("allowed_origins") or []) if isinstance(o, str))
    _validate_edge_relay_arguments_urls(body.arguments, allowed_origins=allowed_origins)

    try:
        result = await dispatch_to_mesh_node(
            operator,
            body.node_id,
            action=MeshDispatchAction.MCP_TOOL,
            tool_name=body.tool_name,
            server_name=body.server_name,
            arguments=body.arguments,
            confirmed=body.confirmed,
            idempotency_key=body.idempotency_key,
        )
    except MeshError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code}) from None
    return result.to_dict()
