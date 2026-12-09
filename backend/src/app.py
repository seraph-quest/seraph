import asyncio
import os
import logging
import sys
from pathlib import Path
from contextlib import asynccontextmanager
from urllib.parse import urlparse, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from config.settings import settings
from src.extensions.registry import default_manifest_roots_for_workspace
from src.llm_logger import init_llm_logging
from src.llm_runtime import effective_runtime_model_id, provider_profile_statuses, provider_profiles, resolve_runtime_profile
from src.memory.soul import ensure_soul_exists
from src.model_fabric.configuration import (
    OPENROUTER_VAULT_CREDENTIAL_REF,
    effective_workload_policy,
    read_model_fabric_configuration,
)
from src.model_fabric.remote_inference_admission import get_remote_inference_admission_broker
from src.operators.local_codex import ExternalAgentRuntimeRemovedError, reject_legacy_external_agent_model
from src.runbooks.manager import runbook_manager
from src.scheduler.engine import init_scheduler, shutdown_scheduler, sync_scheduled_jobs
from src.skills.manager import skill_manager
from src.starter_packs.manager import starter_pack_manager
from src.tools.mcp_manager import mcp_manager
from src.utils.background import drain_tracked_tasks, join_tracked_threads
from src.vlm_runtime import deferred_vlm_live_probe, effective_vlm_status
from src.runtime_plugins.agent_turns import chat_runtime_status


async def _provider_readiness(app) -> dict | None:
    worker = getattr(app.state, "provider_worker", None)
    return None if worker is None else await worker.readiness()


def _management_only_loop(status: dict) -> dict:
    """No agent loop runs in a management-only boot (#1210), whichever owner its row names."""
    management = management_only_status()
    if not management["active"]:
        return status
    return {**status, "loop": "blocked", "reason": management["reason"], "recovery": management["recovery"]}


async def _chat_runtime_or_unavailable() -> dict:
    """Runtime status never fails because the composition inventory is unreadable."""
    try:
        return _management_only_loop(await chat_runtime_status(cordis_host))
    except Exception:
        logging.getLogger(__name__).warning("Chat runtime status unavailable", exc_info=True)
        return {"loop": "blocked", "route": "chat_agent", "owner_epoch": None, "owner_kind": None,
                "reason": "chat_runtime_status_unavailable", "recovery": "Restart Seraph; the runtime inventory is unreadable."}
from src.runtime_plugins.guardian_turns import guardian_runtime_status, runtime_domains_status
from src.runtime_plugins.board_worker_turns import board_worker_runtime_status
from src.runtime_plugins.management_only import management_only_status


async def _guardian_runtime_or_unavailable() -> dict:
    """Runtime status never fails because guardian routing cannot read its owner rows (#1020)."""
    try:
        return _management_only_loop(await guardian_runtime_status(cordis_host))
    except Exception:
        logging.getLogger(__name__).warning("Guardian runtime status unavailable", exc_info=True)
        return {"loop": "blocked", "owner_epoch": None, "reason": "guardian_runtime_status_unavailable",
                "recovery": "Restart Seraph; the runtime inventory is unreadable."}


async def _board_worker_runtime_or_unavailable() -> dict:
    """Runtime status never fails because draft routing cannot read its owner rows (#1144)."""
    try:
        return _management_only_loop(await board_worker_runtime_status(cordis_host))
    except Exception:
        logging.getLogger(__name__).warning("Board worker runtime status unavailable", exc_info=True)
        return {"loop": "blocked", "owner_epoch": None, "reason": "board_worker_runtime_status_unavailable",
                "recovery": "Restart Seraph; the runtime inventory is unreadable."}


async def _runtime_domains_or_unavailable() -> list[dict]:
    try:
        return await runtime_domains_status(cordis_host)
    except Exception:
        logging.getLogger(__name__).warning("Runtime domain status unavailable", exc_info=True)
        from src.runtime_plugins.ownership import DOMAINS
        return [{"domain": domain, "owner_kind": None, "epoch": None, "state": "unavailable",
                 "reason": "runtime_domains_status_unavailable",
                 "recovery": "Restart Seraph; the runtime inventory is unreadable."} for domain in DOMAINS]
from src.runtime_plugins.bridge import cordis_host


async def _composition_dump_or_unavailable() -> dict:
    """The read-only, secret-free composition dump (ADR-036, #1198); never fails the status read."""
    try:
        from src.runtime_plugins.composition_dump import live_composition_dump
        return await live_composition_dump(cordis_host)
    except Exception:
        logging.getLogger(__name__).warning("Composition dump unavailable", exc_info=True)
        return {"schema": "seraph-composition-dump.v1", "source": "live",
                "inventory": {"state": "unavailable", "reason": "composition_dump_unavailable"}}


async def _lifecycle_runtime_or_unavailable(domain: str) -> dict:
    """Scheduler/dispatch lifecycle owner and state (#1025); never fails the status read."""
    try:
        from src.runtime_plugins.lifecycle import lifecycle_runtime_status
        return await lifecycle_runtime_status(domain)
    except Exception:
        logging.getLogger(__name__).warning("Lifecycle runtime status unavailable", exc_info=True)
        return {"domain": domain, "state": "unavailable", "owner": None, "owner_epoch": None,
                "reason": "lifecycle_runtime_status_unavailable",
                "recovery": "Restart Seraph; the runtime inventory is unreadable."}
from src.workflows.manager import workflow_manager
from src.security.trust_contract import EgressClass
from src.auth.middleware import OperatorAuthMiddleware, auth_failure_handler
from src.auth.service import AuthFailure, auth_mode_status, validate_auth_configuration

limiter = Limiter(key_func=get_remote_address, default_limits=["60/minute"])


def _safe_runtime_endpoint(value: object) -> str:
    """Return a credential-free absolute HTTP(S) endpoint or blank unsafe legacy input."""
    raw = str(value or "").strip()
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return ""
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path, "", ""))


def _sanitize_runtime_endpoints(value: object, *, key: str = "") -> object:
    if isinstance(value, dict):
        return {
            item_key: _sanitize_runtime_endpoints(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_runtime_endpoints(item, key=key) for item in value]
    endpoint_key = key in {"api_base", "base_url", "backend_url", "default_api_base"} or key.endswith(
        ("_endpoint", "_api_base", "_base_url", "_backend_url")
    )
    return _safe_runtime_endpoint(value) if endpoint_key else value


def _runtime_provider_label(
    model: str | None = None,
    *,
    profile: str | None = None,
    api_base: str | None = None,
) -> str:
    normalized_profile = (profile or "").strip()
    if normalized_profile.startswith("local-gemma-"):
        return "local-gemma"
    model = (model or settings.default_model).strip()
    api_base = (api_base if api_base is not None else settings.llm_api_base).strip()
    if model.startswith("openrouter/") or "openrouter" in api_base:
        return "openrouter"
    if normalized_profile == "local" or model.startswith("ollama/") or settings.local_model.strip().startswith("ollama/"):
        return "local"
    if "127.0.0.1" in api_base or "localhost" in api_base:
        return "local"
    if api_base:
        parsed = urlparse(api_base)
        if parsed.netloc:
            return parsed.netloc
    if "/" in model:
        return model.split("/", 1)[0]
    return "unknown"


def _runtime_model_label(model: str) -> str:
    normalized = model.strip()
    if not normalized:
        return "unknown"
    return normalized.split("/")[-1]


def _active_chat_runtime_status() -> dict[str, str]:
    default_model = settings.default_model.strip()
    active_profile = resolve_runtime_profile(runtime_path="chat_agent")
    profile = provider_profiles().get(active_profile)
    effective_model = effective_runtime_model_id(runtime_path="chat_agent", profile=active_profile).strip()
    reject_legacy_external_agent_model(effective_model)
    model = effective_model
    if profile is not None and effective_model == (profile.routing_model or profile.model):
        model = profile.model.strip()
    api_base = _safe_runtime_endpoint(profile.api_base if profile is not None else settings.llm_api_base)
    return {
        "provider": _runtime_provider_label(model, profile=active_profile, api_base=api_base),
        "model": model,
        "model_label": _runtime_model_label(model),
        "api_base": api_base,
        "active_profile": active_profile,
    }


def _effective_runtime_route_status(runtime: dict[str, str], vlm_status: dict[str, object]) -> dict[str, object]:
    provider = runtime.get("provider", "")
    model = runtime.get("model", "")
    model_label = runtime.get("model_label", "")
    profile = runtime.get("active_profile", "")
    if provider == "local-gemma":
        mode = str(vlm_status.get("mode") or "not_configured")
        text_api_base = _safe_runtime_endpoint(runtime.get("api_base", ""))
        wrapper_base_url = _safe_runtime_endpoint(vlm_status.get("base_url", ""))
        advertised_backend_url = _safe_runtime_endpoint(vlm_status.get("backend_url", ""))
        wrapper_chat_api_base = (
            wrapper_base_url
            if wrapper_base_url.rstrip("/").endswith("/v1")
            else f"{wrapper_base_url.rstrip('/')}/v1" if wrapper_base_url else ""
        )
        uses_wrapper_chat = bool(
            text_api_base and wrapper_chat_api_base and text_api_base == wrapper_chat_api_base
        )
        text_hostname = urlparse(text_api_base).hostname if text_api_base else ""
        uses_direct_gpu_text = bool(
            mode == "gpu-server"
            and text_api_base
            and advertised_backend_url
            and text_api_base == advertised_backend_url
            and text_hostname not in {"localhost", "127.0.0.1", "::1"}
            and not uses_wrapper_chat
        )
        if uses_direct_gpu_text:
            route_label = "GPU text"
            provider_label = "local-gemma/gpu-text"
        elif uses_wrapper_chat and mode == "gpu-server":
            route_label = "GPU wrapper chat"
            provider_label = "local-gemma/gpu-wrapper-chat"
        elif uses_wrapper_chat and mode == "mac-wrapper":
            route_label = "Mac wrapper chat"
            provider_label = "local-gemma/mac-wrapper-chat"
        else:
            route_label = "local Gemma"
            provider_label = "local-gemma"
        return {
            "runtime_path": "chat_agent",
            "active_profile": profile,
            "provider": provider,
            "provider_label": provider_label,
            "model": model,
            "model_label": model_label,
            "mode": mode,
            "route_label": route_label,
            "summary_label": f"{route_label} · {model_label or model or 'unknown'}",
            "api_base": runtime.get("api_base", ""),
            "vlm_base_url": str(vlm_status.get("base_url") or ""),
            "vlm_backend_url": str(vlm_status.get("backend_url") or ""),
            "vlm_configured": bool(vlm_status.get("configured")),
            "queue_status_endpoint": str(vlm_status.get("queue_status_endpoint") or ""),
            "health_endpoint": str(vlm_status.get("health_endpoint") or ""),
            "backend_health_endpoint": str(vlm_status.get("backend_health_endpoint") or ""),
        }

    from src.model_fabric.own_server import own_server_chat_route_status  # ADR-040: text slot on own server
    if (own_server_route := own_server_chat_route_status(vlm_status)) is not None:
        return own_server_route
    near_tee_route = _near_tee_chat_route_status(vlm_status)
    if near_tee_route is not None:
        return near_tee_route
    provider_label = provider or "unknown"
    policy = effective_workload_policy("chat_agent")
    persisted = read_model_fabric_configuration()
    setup = persisted.openrouter_setup if persisted.status == "ready" else None
    # Once the operator has saved the canonical setup, its controls own the
    # readiness receipt.  Legacy environment/settings values remain useful for
    # historical readback but cannot make an active persisted route appear
    # ready or blocked.
    provider_only = True if setup is not None else bool(
        getattr(settings, "openrouter_provider_only", True)
    )
    configured_key = (
        str(settings.openrouter_api_key or "").strip()
        if setup is not None and setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF
        else str(settings.openrouter_api_key or os.getenv("OPENROUTER_API_KEY", "") or "").strip()
    )
    allowed_upstreams = (
        (tuple(setup.routes["text"].allowed_upstreams) if setup.routes and setup.routes.get("text") else tuple(setup.allowed_upstreams))
        if setup is not None
        else tuple(
            item.strip()
            for item in str(getattr(settings, "openrouter_allowed_upstreams", "") or "").split(",")
            if item.strip()
        )
    )
    allow_fallbacks = (
        bool(setup.allow_fallbacks)
        if setup is not None
        else bool(getattr(settings, "openrouter_allow_fallbacks", False))
    )
    require_parameters = (
        bool(setup.require_parameters)
        if setup is not None
        else bool(getattr(settings, "openrouter_require_parameters", True))
    )
    data_collection = (
        setup.data_collection
        if setup is not None
        else str(getattr(settings, "openrouter_data_collection", "deny") or "deny")
    )
    data_retention_policy = (
        setup.data_retention_policy
        if setup is not None
        else str(getattr(settings, "openrouter_data_retention_policy", "deny") or "deny")
    )
    readiness_reasons: list[str] = []
    from src.model_fabric.retirement import NO_ACTIVE_PROVIDER_REASON, OPENROUTER_RETIRED_REASON, openrouter_retired
    retired = openrouter_retired()
    if retired:
        # ADR-035: OpenRouter is retired and NEAR TEE slots are not yet
        # implemented, so no canonical route has an active provider.
        readiness_reasons.extend((OPENROUTER_RETIRED_REASON, NO_ACTIVE_PROVIDER_REASON))
    if not provider_only:
        readiness_reasons.append("openrouter_only_mode_disabled")
    if provider != "openrouter":
        readiness_reasons.append("openrouter_profile_not_active")
    if str(runtime.get("api_base") or "").rstrip("/") != "https://openrouter.ai/api/v1":
        readiness_reasons.append("openrouter_api_base_not_canonical")
    if not configured_key:
        readiness_reasons.append("openrouter_api_key_missing")
    if not allowed_upstreams:
        readiness_reasons.append("openrouter_upstream_allowlist_missing")
    if allow_fallbacks:
        readiness_reasons.append("openrouter_fallbacks_enabled")
    if not require_parameters:
        readiness_reasons.append("openrouter_parameter_requirement_disabled")
    if data_collection != "deny":
        readiness_reasons.append("openrouter_data_policy_not_deny")
    if data_retention_policy != "deny":
        readiness_reasons.append("openrouter_retention_policy_not_deny")
    if policy.egress_class is EgressClass.LOCAL_ONLY:
        readiness_reasons.append("chat_cloud_egress_not_allowed")
    if not policy.cloud_egress_acknowledged:
        readiness_reasons.append("chat_cloud_consent_missing")
    if set(policy.allowed_provider_kinds) != {"openrouter"}:
        readiness_reasons.append("chat_provider_policy_missing")
    inference_ready = not readiness_reasons
    return {
        "runtime_path": "chat_agent",
        "active_profile": profile,
        "provider": provider,
        "provider_label": provider_label,
        "model": model,
        "model_label": model_label,
        "mode": "remote_provider" if provider != "local" else provider,
        "route_label": provider_label,
        "summary_label": f"{provider_label} · {model_label or model or 'unknown'}",
        "api_base": runtime.get("api_base", ""),
        "vlm_configured": bool(vlm_status.get("configured")),
        "active_provider_policy": "none_openrouter_retired" if retired else "openrouter_only",
        "inference_ready": inference_ready,
        "inference_readiness": {
            "status": "ready" if inference_ready else "blocked" if retired else "configuration_required",
            "reasons": readiness_reasons,
            "provider": None if retired else "openrouter",
            "active_only": provider_only,
            "cloud_egress": policy.egress_class.value,
            "cloud_consent": bool(policy.cloud_egress_acknowledged),
        },
        "legacy_local_route_blocked": provider not in {"openrouter"},
    }


def _near_tee_chat_route_status(vlm_status: dict[str, object]) -> dict[str, object] | None:
    """ADR-035: the chat route when a NEAR TEE text slot is configured.

    Reports the effective route only: the slot's canonical model and the
    dated catalog hosting label when the slot is the active provider of
    ``chat_agent``; otherwise the slot's local blocked reason with no
    provider. Never a "verified" or "confidential" claim. Local only: no
    catalog read or NEAR contact.
    """
    from src.model_fabric.configuration import near_tee_profile_for_slot, near_tee_slot, near_tee_slot_block_reason
    from src.model_fabric.near_tee_catalog import catalog_receipt_block_reason, tee_hosting_label

    configured = read_model_fabric_configuration()
    if configured.status != "ready" or configured.near_tee is None:
        return None
    slot = near_tee_slot(configured, "text")
    if slot is None:
        return None
    profile = near_tee_profile_for_slot("text", slot)
    policy = effective_workload_policy("chat_agent")
    active = tuple(policy.allowed_provider_kinds) == ("near_tee",) and policy.allowed_profile_ids == (profile.id,)
    reasons: list[str] = []
    if not active:
        reasons.append(near_tee_slot_block_reason(configured, "text") or "near_tee_route_inactive")
    if reason := catalog_receipt_block_reason("text", profile, revision=configured.egress_revision):
        reasons.append(reason)
    label = tee_hosting_label("text", profile, revision=configured.egress_revision) if not reasons else None
    # Effective lightweight chat cap: the outer REST/WebSocket turn timeout,
    # the turn's own deadline 2s inside it, and the stream window inside that
    # deadline. No billing window is reserved any more (#1284): the billing
    # lookup is best effort with the time left. A slot timeout above the
    # deadline is refused.
    from src.agent.direct_chat import direct_chat_context_timeout, direct_chat_turn_timeout
    turn_timeout = direct_chat_turn_timeout()
    turn_deadline = max(turn_timeout - 2.0, 0.1)
    chat_cap = {
        "turn_timeout_seconds": turn_timeout,
        "inference_deadline_seconds": direct_chat_context_timeout("chat_agent") if active else turn_deadline,
        "stream_window_seconds": max(min(float(slot.timeout_seconds), turn_deadline), 0.0),
    }
    if float(slot.timeout_seconds) > turn_deadline:
        reasons.append("near_tee_slot_timeout_exceeds_chat_turn")
    elif chat_cap["stream_window_seconds"] < 1:
        reasons.append("near_tee_chat_turn_window_insufficient")
    if reasons:
        label = None
    model = profile.model
    model_label = model.split("/")[-1]
    provider = "near_tee" if active else "none"
    route_label = "NEAR TEE text slot" if active else "blocked"
    return {
        "runtime_path": "chat_agent",
        "active_profile": profile.id if active else "",
        "configured_profile": profile.id,
        "provider": provider,
        "provider_label": provider,
        "model": model if active else "",
        "configured_model": model,
        "model_label": model_label if active else "",
        "mode": "remote_provider" if active else "blocked",
        "route_label": route_label,
        "summary_label": f"{route_label} · {model_label}" if active else "blocked · no active inference provider",
        "api_base": "https://cloud-api.near.ai/v1" if active else "",
        "vlm_configured": bool(vlm_status.get("configured")),
        "active_provider_policy": "near_tee_only",
        "chat_turn_cap": chat_cap,
        # The only TEE statement: NEAR's dated catalog claim, never verified by Seraph.
        "tee_hosting_label": label,
        "tee_verified": False,
        "e2ee": False,
        "provider_receives_plaintext": True,
        "inference_ready": not reasons,
        "inference_readiness": {
            "status": "ready" if not reasons else "blocked",
            "reasons": reasons,
            "provider": "near_tee" if active else None,
            "active_only": True,
            "cloud_egress": policy.egress_class.value,
            "cloud_consent": bool(policy.cloud_egress_acknowledged),
        },
        "legacy_local_route_blocked": True,
    }


NO_ACTIVE_CHAT_MODEL_LABEL = "not configured"


def _adr035_chat_identity(
    runtime: dict[str, str],
    route_status: dict[str, object],
) -> tuple[dict[str, str], dict[str, object]]:
    """ADR-035 (#1189): report the model that actually serves chat.

    Under the NEAR TEE-only policy the top-level ``provider``/``model`` name
    the active NEAR TEE text slot, never the environment default model. With
    OpenRouter retired and no active slot, chat has no model: both the
    top-level identity and the effective route say "not configured" instead
    of the stale retired default. Readiness and reasons are left untouched.
    """
    policy = route_status.get("active_provider_policy")
    if policy not in {"near_tee_only", "own_server_only", "none_openrouter_retired"}:
        return runtime, route_status
    model = str(route_status.get("model") or "") if policy in {"near_tee_only", "own_server_only"} else ""
    if model:
        return {
            **runtime,
            "provider": str(route_status.get("provider") or ""),
            "model": model,
            "model_label": str(route_status.get("model_label") or _runtime_model_label(model)),
            "api_base": str(route_status.get("api_base") or ""),
            "active_profile": str(route_status.get("active_profile") or ""),
        }, route_status
    reported = {
        **runtime,
        "provider": "none",
        "model": "",
        "model_label": NO_ACTIVE_CHAT_MODEL_LABEL,
        "api_base": "",
        "active_profile": "",
    }
    if policy == "none_openrouter_retired":
        route_status = {
            **route_status,
            "active_profile": "",
            "provider": "none",
            "provider_label": "none",
            "model": "",
            "model_label": "",
            "mode": "blocked",
            "route_label": NO_ACTIVE_CHAT_MODEL_LABEL,
            "summary_label": f"{NO_ACTIVE_CHAT_MODEL_LABEL} · no active inference provider",
            "api_base": "",
        }
    return reported, route_status


def _augment_inference_readiness(
    route_status: dict[str, object],
    fabric_status: dict[str, object],
) -> dict[str, object]:
    """Fold model-fabric profile/proof truth into the cheap runtime receipt."""
    if route_status.get("active_provider_policy") == "near_tee_only":
        return _augment_near_tee_readiness(route_status, fabric_status)
    if route_status.get("provider") != "openrouter":
        return route_status
    readiness = dict(route_status.get("inference_readiness") or {})
    reasons = list(readiness.get("reasons") or [])
    active_profile = str(route_status.get("active_profile") or "")
    profiles = fabric_status.get("profiles") if isinstance(fabric_status, dict) else None
    profile = next(
        (
            item for item in profiles or ()
            if isinstance(item, dict) and item.get("id") == active_profile
        ),
        None,
    )
    if profile is None:
        reasons.append("model_fabric_profile_missing")
    else:
        if profile.get("model_fabric_eligible") is not True:
            reasons.append(
                f"model_fabric_profile_ineligible:{profile.get('model_fabric_exclusion_reason') or 'unknown'}"
            )
        if profile.get("routable") is not True:
            non_routable = profile.get("non_routable_reasons")
            if isinstance(non_routable, list) and non_routable:
                reasons.extend(f"model_fabric_{item}" for item in non_routable if isinstance(item, str))
            else:
                reasons.append("model_fabric_profile_not_routable")
    proofs = fabric_status.get("proofs") if isinstance(fabric_status, dict) else None
    for proof in proofs or ():
        if not isinstance(proof, dict) or proof.get("profile_id") != active_profile:
            continue
        if proof.get("status") != "fresh":
            reasons.append(
                f"model_fabric_proof_{proof.get('status') or 'unknown'}:{proof.get('capability') or 'unknown'}"
            )
    deduped_reasons = list(dict.fromkeys(reasons))
    readiness.update(
        {
            "status": "ready" if not deduped_reasons
            else "blocked" if "openrouter_retired" in deduped_reasons else "configuration_required",
            "reasons": deduped_reasons,
            "profile_id": active_profile or None,
        }
    )
    route_status = dict(route_status)
    route_status["inference_ready"] = not deduped_reasons
    route_status["inference_readiness"] = readiness
    return route_status

def _augment_near_tee_readiness(route_status: dict[str, object], fabric_status: dict[str, object]) -> dict[str, object]:
    """Fold the NEAR TEE slot's credential, accounting and proof truth in."""
    near = fabric_status.get("near_tee") if isinstance(fabric_status, dict) else None
    slot = ((near or {}).get("slots") or {}).get("text") if isinstance(near, dict) else None
    readiness = dict(route_status.get("inference_readiness") or {})
    reasons = list(readiness.get("reasons") or [])
    capabilities: dict[str, object] = {}
    if not isinstance(slot, dict):
        reasons.append("near_tee_status_unavailable")
    else:
        if slot.get("status") != "ready":
            reasons.append(str(slot.get("reason_code") or "near_tee_slot_not_ready"))
        capabilities = dict(slot.get("chat_capabilities") or {})
    reasons = list(dict.fromkeys(reasons))
    route_status = dict(route_status)
    readiness.update({"status": "ready" if not reasons else "blocked", "reasons": reasons,
        "profile_id": route_status.get("configured_profile"),
        # Streaming chat and agent tool turns each need their own fresh check.
        "capabilities": capabilities})
    route_status["inference_ready"] = not reasons
    route_status["inference_readiness"] = readiness
    if reasons:
        route_status["tee_hosting_label"] = None
    return route_status


async def _capability_runtime_or_unavailable() -> dict:
    """Capability seam activation (#1327, #1330, #1331, #1333, #1334, #1335, #1309); never fails the status read."""
    try:
        from src.runtime_plugins.browser_seam import browser_seam  # noqa: F401 - registers the seam
        from src.runtime_plugins.documents import documents_seam  # noqa: F401 - registers the seam
        from src.runtime_plugins.sandbox_seam import sandbox_seam  # noqa: F401 - registers the seam (#1329)
        from src.runtime_plugins.repository_seam import repository_seam  # noqa: F401 - #1328
        from src.runtime_plugins.external_adapters import external_adapters_seam  # noqa: F401 - registers the seam
        from src.runtime_plugins.mail_seam import mail_seam  # noqa: F401 - registers the seam (#1333)
        from src.runtime_plugins.calendar_seam import calendar_seam  # noqa: F401 - registers the seam (#1334)
        from src.runtime_plugins.github_seam import github_seam  # noqa: F401 - registers the seam (#1335)
        from src.runtime_plugins.connectors_seam import connectors_seam  # noqa: F401 - registers the seam (#1309)
        from src.runtime_plugins.capability_seams import capability_runtime_status
        return await capability_runtime_status()
    except Exception:
        logging.getLogger(__name__).warning("Capability runtime status unavailable", exc_info=True)
        return {"seams": [], "reason": "capability_runtime_status_unavailable"}


async def _interface_runtime_or_unavailable() -> dict:
    """Interface domain activation (#1208); never fails the status read."""
    try:
        from src.runtime_plugins.interfaces import interface_runtime_status
        return await interface_runtime_status()
    except Exception:
        logging.getLogger(__name__).warning("Interface runtime status unavailable", exc_info=True)
        return {"managed": None, "cockpit_selected": None, "python_host": None, "domains": [],
                "reason": "interface_runtime_status_unavailable"}


async def _adapter_runtime_or_unavailable() -> dict:
    """Optional observer and channel adapter activation (#1209); never fails the status read."""
    try:
        from src.runtime_plugins.adapters import adapter_runtime_status
        return await adapter_runtime_status()
    except Exception:
        logging.getLogger(__name__).warning("Adapter runtime status unavailable", exc_info=True)
        return {"managed": None, "degraded": None, "domains": [], "adapters": [],
                "reason": "adapter_runtime_status_unavailable"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    from src.runtime_plugins.profiles import CompositionProfileInvalid, boot_profile, recovery_text, release_profile

    # ADR-036 §3/§6 (#1204): validate the named profile and its patch layers
    # before any provider activates; a refused composition never boots.
    try:
        boot_profile()
    except CompositionProfileInvalid as exc:
        logging.getLogger(__name__).error(recovery_text(exc))
        raise
    try:
        async with _provider_worker_lifespan(app):
            yield
    finally:
        release_profile()


def _log_agent_command_host() -> None:
    """Say once at startup what agent command tools can do on this host (#1103, ADR-038, #1129).

    Decided without probing: Windows never provides the process sandbox, and
    a container under an AppArmor profile other than seraph-backend cannot
    mount it (#1135), so their typed reason is known. On macOS ``run_command``
    runs in the Seatbelt sandbox and ``start_process`` is always refused. Any
    other Linux host or container, and macOS, is probed at its first command
    and reports its own reason then.
    """
    from src.execution.process_isolation import (
        CONTAINER_APPARMOR_REMEDY, apparmor_label, container_apparmor_blocks, in_container)

    if sys.platform == "darwin":
        logging.getLogger(__name__).info(
            "Agent commands on macOS: run_command runs in the Seatbelt sandbox (checked at the first command); "
            "start_process is refused (process_isolation_unavailable:macos_listeners_not_supported) because the "
            "macOS sandbox cannot keep a server's port on this computer only")
    elif sys.platform != "linux":
        logging.getLogger(__name__).warning(
            "Agent command tools are blocked on this host (process_isolation_unavailable:platform_unsupported): "
            "they need the Linux bubblewrap sandbox or the macOS Seatbelt sandbox")
    elif in_container() and container_apparmor_blocks(apparmor_label()):
        logging.getLogger(__name__).warning(
            "Agent command tools are blocked in this container "
            "(process_isolation_unavailable:container_apparmor_profile_missing): %s", CONTAINER_APPARMOR_REMEDY)


async def _stop_agent_processes() -> None:
    """Stop and reap every sandboxed agent command before the owner lease is released (#1103).

    New launches are refused first, launches already past the fence are
    awaited until registered, then every child is stopped. Sandboxes also
    die with this process (``--die-with-parent``), so none outlives the
    backend; this step makes that happen while the lease is still held, so a
    maintenance command can never observe a live command's writes.
    """
    module = sys.modules.get("src.tools.process_tools")
    if module is None:
        return  # no command was ever started by this process

    def stop_all() -> None:
        manager = module.process_runtime_manager
        with manager.launches_blocked():
            receipt = manager.stop_all_processes()
        if receipt["unknown"] or receipt["failed"] or receipt["conflict"]:
            logging.getLogger(__name__).warning("Agent commands not proven stopped at shutdown: %s", receipt)

    try:
        await asyncio.to_thread(stop_all)
    except Exception:
        logging.getLogger(__name__).exception("Agent command shutdown cleanup failed")


async def _create_workspace_defaults() -> None:
    """Create what every workspace has, also in a management-only start (#1138).

    A backup requires these paths, so that an empty or wrong directory is never
    archived as a workspace.
    """
    import shutil

    defaults = os.path.join(os.path.dirname(__file__), "defaults")
    for name in ("mcp-servers", "stdio-proxies"):
        target = os.path.join(settings.workspace_dir, f"{name}.json")
        source = os.path.join(defaults, f"{name}.default.json")
        if not os.path.exists(target) and os.path.isfile(source):
            os.makedirs(settings.workspace_dir, exist_ok=True)
            shutil.copy2(source, target)
    for name in ("artifacts", "extensions", "skills", "runbooks", "workflows"):
        os.makedirs(os.path.join(settings.workspace_dir, name), exist_ok=True)
    if settings.deployment_environment.strip().lower() not in {"prod", "production"}:
        return
    try:
        from sqlalchemy import select
        from src.db.engine import get_session
        from src.db.models import Secret
        from src.vault.crypto import ensure_vault_key

        async with get_session() as db:
            has_secrets = (await db.execute(select(Secret.id).limit(1))).first() is not None
        # With stored secrets a missing key is lost, not new: backup and the vault report it.
        if not has_secrets:
            ensure_vault_key()
    except Exception:
        logging.getLogger(__name__).warning("The vault key could not be created at startup", exc_info=True)


@asynccontextmanager
async def _provider_worker_lifespan(app: FastAPI):
    # Python hosts the mandatory providers (#1024): the worker takes the
    # workspace owner lease (production: the container preflight proves the
    # /app/data bind, and the same lock inode is held for the whole backend
    # lifetime so host backup/restore cannot observe or replace a live
    # generation), then activates state, authority, audit and tasks or aborts.
    from src.runtime_plugins.managed_serving import managed_listener
    from src.runtime_plugins.management_only import management_only_cause
    from src.runtime_plugins.worker import ProviderWorker, attach

    _log_agent_command_host()
    # #1210: without the reviewed Cordis runtime the launcher asks for the management-only boot.
    cause = management_only_cause()
    # #1210: a backend a managed launcher started owns its workspace in every deployment environment.
    worker = attach(ProviderWorker(hold_workspace_lock=managed_listener() is not None or cause is not None
                                   or settings.deployment_environment.strip().lower() in {"prod", "production"}))
    app.state.provider_worker = worker
    shutdown_error: Exception | None = None
    try:
        worker.acquire_workspace()
    except BaseException:
        worker.detach()
        raise
    # One outer try/finally from here: every failure point releases the lock,
    # disposes the engine and disconnects MCP.
    try:
        await worker.activate()
        await _create_workspace_defaults()
        if cause is None:
            services = _lifespan_services(app)
        else:
            services = _management_only_services(cause)
        async with services:
            try:
                yield
            finally:
                # First teardown step, before the services stop (#1024): a
                # maintenance step still draining is aborted, never turned into
                # a backup by the holders shutdown is about to close.
                worker.begin_shutdown()
    finally:
        try:
            # #1103: sandboxed agent commands stop first, long before the
            # workspace owner lease is released below.
            await _stop_agent_processes()
            mcp_manager.disconnect_all()
        finally:
            try:
                await drain_tracked_tasks(timeout_seconds=5.0)
                # Sync-path audit writers run on their own threads; let them
                # finish before the engine is disposed (#1223).
                await asyncio.to_thread(join_tracked_threads, timeout_seconds=5.0)
            except Exception as exc:
                shutdown_error = exc
            finally:
                try:
                    # A running in-process maintenance step (#1024) ends before the
                    # gate closes and the lease it runs under is released.
                    try:
                        await worker.wait_maintenance()
                    finally:
                        worker.close_gate()
                finally:
                    try:
                        await worker.close_state()
                    finally:
                        try:
                            worker.release_workspace()
                        finally:
                            worker.detach()
    if shutdown_error is not None:
        raise shutdown_error


async def _reconcile_operator_auth_mode() -> None:
    """Ensure or retire the local no-login root and audit the auth mode (#1161)."""
    from src.auth.service import AUTH_MODE_LOCAL_NO_LOGIN, reconcile_local_operator_root

    from src.audit.repository import audit_repository

    status = await reconcile_local_operator_root()
    if status.get("mode") != AUTH_MODE_LOCAL_NO_LOGIN and not status.get("local_root_retired"):
        return
    local = status.get("mode") == AUTH_MODE_LOCAL_NO_LOGIN
    try:
        await audit_repository.log_event(
            event_type="operator_auth_mode",
            actor="system",
            tool_name="operator_auth",
            risk_level="high" if local else "medium",
            policy_mode="full",
            summary=(
                "Local single-operator mode without login is active (loopback only)"
                if local
                else "Local no-login operator root retired because the mode is off"
            ),
            details=status,
        )
    except Exception:
        logging.getLogger(__name__).warning("operator auth mode audit could not be recorded", exc_info=True)


@asynccontextmanager
async def _management_only_services(cause: str):
    """The services of a management-only boot (#1210, #1026 D3): management, settings and retention.

    Nothing of ``_lifespan_services`` starts: no agent service, scheduler or
    dispatch lifecycle, capability seam, adapter or Cordis child. Every seam and
    the adapter gate stay closed for the whole boot.
    """
    from src.runtime_plugins.adapters import adapter_gate
    from src.runtime_plugins.browser_seam import browser_seam
    from src.runtime_plugins.calendar_seam import calendar_seam
    from src.runtime_plugins.connectors_seam import connectors_seam
    from src.runtime_plugins.documents import documents_seam
    from src.runtime_plugins.external_adapters import external_adapters_seam
    from src.runtime_plugins.github_seam import github_seam
    from src.runtime_plugins.interfaces import interface_gate
    from src.runtime_plugins.lifecycle import runtime_lifecycle
    from src.runtime_plugins.mail_seam import mail_seam
    from src.runtime_plugins.management_only import management_only_reason, management_only_recovery
    from src.runtime_plugins.profiles import booted_profile, record_env_base_layer
    from src.runtime_plugins.repository_seam import repository_seam
    from src.runtime_plugins.sandbox_seam import sandbox_seam

    reason = management_only_reason(cause)
    seams = (browser_seam, documents_seam, sandbox_seam, repository_seam, external_adapters_seam, mail_seam,
             calendar_seam, github_seam, connectors_seam)
    adapter_gate.begin(declined=reason)
    for seam in seams:
        seam.begin(reason)
    cordis_host.decline(cause)
    runtime_lifecycle.decline(reason)
    logging.getLogger(__name__).error("%s", management_only_recovery(reason))
    try:
        await _reconcile_operator_auth_mode()
        await record_env_base_layer()
        ensure_soul_exists()
        from src.observer.manager import context_manager
        try:
            # The settings routes show and change the operator's persisted modes, never the defaults.
            from src.api.profile import get_or_create_profile
            profile = await get_or_create_profile()
            context_manager.use_saved_modes(profile)
        except Exception:
            # Nothing saved is not a failure: that read creates a row with the defaults.
            context_manager.use_strictest_modes()
            logging.getLogger(__name__).warning(
                "Failed to load persisted settings; using the strictest modes until they can be read", exc_info=True)
        try:
            # The startup retention pass (#1092) runs here as in a full boot.
            from src.runtime_plugins.bound_adapters import purge_cordis_mail_results
            await purge_cordis_mail_results()
        except Exception:
            logging.getLogger(__name__).warning("Cordis mail result purge deferred at startup", exc_info=True)
        try:
            # Stored reads of disconnected accounts go here as in a full boot: that never depends on Node.
            from src.integrations.disconnected_reads import remove_stored_reads
            remaining_reads = await remove_stored_reads()
            if remaining_reads:
                logging.getLogger(__name__).warning("%d stored read(s) of disconnected accounts could not be deleted", remaining_reads)
        except Exception:
            logging.getLogger(__name__).warning("Removal of disconnected accounts' stored reads deferred at startup", exc_info=True)
        init_scheduler(retention_only=True)
        booted = booted_profile()
        await interface_gate.attach(cordis_host, bundles=None if booted is None else booted.profile.bundles,
                                    management_only=cause)
        yield
    finally:
        interface_gate.detach()
        shutdown_scheduler()
        adapter_gate.detach()
        runtime_lifecycle.decline(None)
        cordis_host.decline(None)
        for seam in seams:
            await seam.detach()


@asynccontextmanager
async def _lifespan_services(app: FastAPI):
    """Start and stop the services; their ``.stop()`` calls run with the gate open."""
    # #1209: from here until the adapter gate is attached, an optional adapter's job is refused
    # in this process (the boot window), never admitted by an undecided gate.
    from src.runtime_plugins.adapters import adapter_gate as _boot_adapter_gate
    _boot_adapter_gate.begin()
    # The provider worker's activation already ran init_db (#1024), so the
    # #1161 auth-mode reconcile runs here, against the open state gate.
    await _reconcile_operator_auth_mode()
    # ADR-036 §6 removal path (#1206): log and audit each deprecated or retired
    # composition env flag this boot still sees set. Best effort; never blocks boot.
    from src.runtime_plugins.profiles import record_env_base_layer
    await record_env_base_layer()
    from src.conversation.task_context import TaskContinuityService
    from src.work_board.repository import WorkBoardRepository
    from src.agent.session import session_manager
    from src.work_board.general_task import current_task_service
    from src.integrations.connection_sync import ConnectionSyncService
    from src.work_board.dispatcher import _dispatcher
    from src.guardian.goal_programmes import goal_programme_service
    from src.memory.task_methods import current_method
    continuity = None
    connection_sync_runtime = None
    try:
        connection_sync_runtime = ConnectionSyncService()
        await connection_sync_runtime.start()
        app.state.connection_sync_runtime = connection_sync_runtime
        _dispatcher.connection_sync_runtime = connection_sync_runtime
        continuity = TaskContinuityService(WorkBoardRepository())
        app.state.task_continuity = continuity
        await continuity.start()
        session_manager.bind_task_continuity(app.state.task_continuity)
        # Hydrate the trusted OpenRouter vault credential before any scheduler or
        # canonical inference path resolves a provider profile.  Failure remains
        # visible as configuration_required through the normal status surfaces;
        # the exception is never allowed to trigger a provider call.
        try:
            from src.model_fabric.configuration import hydrate_openrouter_credential

            await hydrate_openrouter_credential()
        except Exception:
            logging.getLogger(__name__).warning(
                "OpenRouter credential hydration failed; inference remains fail-closed",
                exc_info=True,
            )
        # ADR-035: publish the route-scoped revoke of stored OpenRouter routes
        # once, before any scheduler or inference path runs. Idempotent; a
        # failure is logged and surfaced as degraded, never a startup crash.
        from src.model_fabric.configuration import run_openrouter_route_revoke_at_boot

        run_openrouter_route_revoke_at_boot()
        # Recover expired durable invocation leases before scheduler jobs can
        # observe an old ``running`` occurrence and incorrectly skip it.  Recovery
        # is fail-closed and operator-visible; a failed recovery is not hidden as
        # a healthy startup.
        try:
            # Retention for Cordis-originated Gmail reads (#1092): encrypted owner
            # artifacts of a revoked consent or an ended login are deleted at startup as well.
            from src.runtime_plugins.bound_adapters import purge_cordis_mail_results

            await purge_cordis_mail_results()
        except Exception:
            logging.getLogger(__name__).warning("Cordis mail result purge deferred at startup", exc_info=True)
        try:
            from src.workflows.job_runtime import durable_job_repository

            recovered_jobs = await durable_job_repository.recover_stale_jobs()
            if recovered_jobs:
                logging.getLogger(__name__).warning(
                    "Recovered %d stale durable job(s) during startup",
                    len(recovered_jobs),
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "Durable job restart recovery failed; stale work remains operator-visible"
            )
        try:
            # Reads of a disconnected Google account: left by a crash, by a failed
            # deletion, or by a Disconnect from before it removed them. After job recovery, so the
            # receipts of reads it settled are marked as well.
            from src.integrations.disconnected_reads import remove_stored_reads

            remaining_reads = await remove_stored_reads()
            if remaining_reads:
                logging.getLogger(__name__).warning("%d stored read(s) of disconnected accounts could not be deleted", remaining_reads)
        except Exception:
            logging.getLogger(__name__).warning("Removal of disconnected accounts' stored reads deferred at startup", exc_info=True)
        # Routine installs stage workflow/package bytes outside discoverable roots
        # until their canonical selector transaction commits. Reconcile committed
        # staging, and remove only proven uncommitted staging, before scheduler
        # work can discover a partial procedure after a process crash.
        try:
            from src.workflows.routines import routine_service

            recovered_installs = await routine_service.recover_pending_installs()
            blocked_installs = sum(1 for item in recovered_installs if item.get("status") == "blocked")
            if recovered_installs:
                logging.getLogger(__name__).warning(
                    "Routine install restart recovery inspected %d staging tree(s); %d remain blocked",
                    len(recovered_installs),
                    blocked_installs,
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "Routine install restart recovery failed; partial staging remains non-discoverable"
            )
        # #1179 retired voice input; the audio ingress worker and its restart
        # cleanup are gone. A one-shot best-effort pass removes recordings the
        # retired worker may have left in its fixed default quarantine root.
        from src.guardian.retired_audio_quarantine import cleanup_retired_audio_quarantine_at_startup
        cleanup_retired_audio_quarantine_at_startup()
        # Settled audio documentation staging (a historical liability record,
        # not voice input) is still reconciled here.
        try:
            from src.model_fabric.repository import ModelFabricRepository

            documentary_cleanup = await ModelFabricRepository().cleanup_settled_audio_documentation()
            if documentary_cleanup['inspected']:
                logging.getLogger(__name__).warning(
                    "Audio documentary cleanup inspected %d; deleted %d; unknown charged %d",
                    documentary_cleanup['inspected'], documentary_cleanup['deleted'], documentary_cleanup['unknown'],
                )
        except Exception:
            logging.getLogger(__name__).exception(
                "Audio documentary cleanup failed; private staging remains charged"
            )
        ensure_soul_exists()
        # Finish any forgotten memory's pending lance vector purge (#1119)
        # left by a failed purge or a crash after the forget committed.
        try:
            from src.memory.repository import memory_repository

            startup_purge = await memory_repository.purge_pending_derived_vectors()
            if startup_purge.get("derived_vector_purge") != "covered":
                logging.getLogger(__name__).warning(
                    "Forgotten memory vectors are still pending purge: %s",
                    startup_purge.get("reason_code"),
                )
        except Exception:
            logging.getLogger(__name__).exception("Pending memory vector purge failed at startup")
        init_llm_logging()
        # Load persisted settings before scheduler starts
        from src.observer.manager import context_manager
        try:
            from src.api.profile import get_or_create_profile
            profile = await get_or_create_profile()
            context_manager.use_saved_modes(profile)
        except Exception:
            # Nothing saved is not a failure: that read creates a row with the defaults.
            context_manager.use_strictest_modes()
            logging.getLogger(__name__).warning(
                "Failed to load persisted settings; using the strictest modes until they can be read", exc_info=True)
        mcp_config = os.path.join(settings.workspace_dir, "mcp-servers.json")
        # #1331: the MCP external-adapter seam is closed from here until it attaches
        # below, so loading the config defers every connection (no contact, no audit
        # noise); the seam connects them once it serves.
        from src.runtime_plugins.external_adapters import external_adapters_seam
        external_adapters_seam.begin()
        mcp_manager.load_config(mcp_config)
        manifest_roots = default_manifest_roots_for_workspace(settings.workspace_dir)
        skills_dir = os.path.join(settings.workspace_dir, "skills")
        skill_manager.init(skills_dir, manifest_roots=manifest_roots)
        runbooks_dir = os.path.join(settings.workspace_dir, "runbooks")
        runbook_manager.init(runbooks_dir, manifest_roots=manifest_roots)
        workflows_dir = os.path.join(settings.workspace_dir, "workflows")
        workflow_manager.init(workflows_dir, manifest_roots=manifest_roots)
        starter_pack_manager.init(
            os.path.join(settings.workspace_dir, "starter-packs.json"),
            manifest_roots=manifest_roots,
        )
        await goal_programme_service.start()
        await current_method.start()
        from src.work_board.historical_method import historical_method_service
        await historical_method_service.start()
        from src.operator.home_projection import home_projection
        home_projection.start()
        # ADR-035 amendment #1178: informational background catalog reads;
        # never blocks startup or dispatch.
        from src.model_fabric.near_tee_catalog import near_tee_catalog_refresher
        near_tee_catalog_refresher.start()
        with current_task_service():
            from src.guardian.goal_discovery import current_goal_discovery
            async with current_goal_discovery():
                # #1327: the browser runtime is the seraph.browser.v1 capability seam's
                # provider; the seam activates it below, after the interface domains.
                from src.runtime_plugins.browser_seam import browser_seam
                # #1330: the documents seam gates every new document read, compare and render launch.
                from src.runtime_plugins.documents import documents_seam
                # Closed from here until they attach: nothing browser- or document-shaped runs unmanaged.
                browser_seam.begin()
                documents_seam.begin()
                # #1329: the sandbox seam is closed from here too until it attaches.
                from src.runtime_plugins.sandbox_seam import sandbox_seam
                sandbox_seam.begin()
                # #1328: repository work likewise stays closed until its seam attaches.
                from src.runtime_plugins.repository_seam import repository_seam
                repository_seam.begin()
                # #1333: the mail seam admits every new Gmail read, reply verification, preview and send.
                from src.runtime_plugins.mail_seam import mail_seam
                mail_seam.begin()
                # #1334: the calendar seam admits every new verification, event read, sync and reschedule.
                from src.runtime_plugins.calendar_seam import calendar_seam
                calendar_seam.begin()
                # #1335: the GitHub seam admits every new gh activity read, GitHub source
                # read and follow-through issue or comment publication.
                from src.runtime_plugins.github_seam import github_seam
                github_seam.begin()
                # #1309: the connector SDK seam (no provider and no admission yet).
                from src.runtime_plugins.connectors_seam import connectors_seam
                connectors_seam.begin()
                try:
                    # Optional native owners remain inside the current Python lifecycle.
                    try:
                        if settings.cordis_node_path and cordis_host.node_path is None:
                            cordis_host.node_path = Path(settings.cordis_node_path)
                        # Every (re)start reports what Python hosts to the facades (#1024).
                        cordis_host.provider_reports_source = app.state.provider_worker.current_reports
                        # ... then asks each Cordis-owned facade domain's facade to activate.
                        cordis_host.facade_activation_source = app.state.provider_worker.activate_facades
                        await cordis_host.start()
                    except Exception:
                        logging.getLogger(__name__).exception("Optional Cordis lifecycle host unavailable")
                    try:
                        # Default Cordis owner cutover (#1019): once per workspace and domain,
                        # forward-only; a missing runtime leaves the domain blocked with its fix.
                        from src.runtime_plugins.cutover import run_boot_cutover
                        for receipt in await run_boot_cutover(cordis_host):
                            logging.getLogger(__name__).warning("Cordis owner cutover: %s", receipt)
                    except Exception:
                        logging.getLogger(__name__).exception("Cordis owner cutover deferred")
                    # #1209: the optional observer and channel adapters are decided right after
                    # the boot cutover and before any scheduler tick can run (the screenshot
                    # jobs consult this gate), only where consented; a failure degrades them
                    # and nothing else.
                    from src.runtime_plugins.adapters import adapter_gate
                    from src.runtime_plugins.profiles import booted_profile
                    booted = booted_profile()
                    adapter_status = await adapter_gate.attach(
                        cordis_host, bundles=None if booted is None else booted.profile.bundles)
                    for status in (*adapter_status["domains"], *adapter_status["adapters"]):
                        if status.get("state") == "degraded":
                            logging.getLogger(__name__).warning(
                                "Runtime adapter %s degraded (%s)", status.get("adapter") or status.get("domain"),
                                status.get("reason"))
                    # #1025: the host started and the boot cutover ran first, so gated
                    # timers start only under the post-cutover epoch. The one scheduler
                    # instance runs retention jobs whatever the owner rows say; the
                    # scheduler and dispatch domains activate only on a ready owner.
                    init_scheduler()
                    await sync_scheduled_jobs()
                    from src.runtime_plugins.lifecycle import runtime_lifecycle
                    from src.runtime_plugins.profiles import scheduler_enabled as profile_scheduler_enabled
                    for status in await runtime_lifecycle.start(cordis_host,
                                                                scheduler_enabled=profile_scheduler_enabled()):
                        if status.get("state") != "active":
                            logging.getLogger(__name__).warning("Runtime lifecycle %s: %s (%s)", status["domain"],
                                                                status["state"], status.get("reason"))
                    # #1208: the interface domains activate last (design #1026 §3 step 7),
                    # after the boot cutover, under the booted profile's bundles.
                    from src.runtime_plugins.interfaces import interface_gate
                    for status in await interface_gate.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles):
                        if status.get("state") != "active":
                            logging.getLogger(__name__).warning("Runtime interface %s: %s (%s)", status["domain"],
                                                                status["state"], status.get("reason"))
                    # #1327/#1330 (ADR-036 §5): the optional capability seams (browser,
                    # documents) activate under their owner rows and the booted profile's
                    # bundles. A failure blocks only that capability, never chat, settings
                    # or management.
                    try:
                        seam_status = await browser_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Browser capability seam unavailable")
                    try:
                        seam_status = await documents_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Documents capability seam unavailable")
                    # #1329: the sandbox, process and tool-package seam, the same way.
                    try:
                        seam_status = await sandbox_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Sandbox capability seam unavailable")
                    # #1328 (ADR-036 §5): the optional repository-work seam, the same way.
                    try:
                        seam_status = await repository_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Repository capability seam unavailable")
                    try:
                        # #1331: attaching connects the MCP servers deferred at load. Last of the
                        # capability seams (its begin() precedes load_config, see above).
                        seam_status = await external_adapters_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("MCP external-adapter capability seam unavailable")
                    try:
                        # #1333: the mail seam.
                        seam_status = await mail_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Mail capability seam unavailable")
                    try:
                        # #1334: the calendar seam, after the mail seam.
                        seam_status = await calendar_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Calendar capability seam unavailable")
                    try:
                        # #1335: the GitHub execution seam, last of the capability seams.
                        seam_status = await github_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("GitHub capability seam unavailable")
                    try:
                        # #1309: the connector SDK seam, last of the capability seams.
                        seam_status = await connectors_seam.attach(
                            cordis_host, bundles=None if booted is None else booted.profile.bundles)
                        if seam_status.get("state") != "active":
                            logging.getLogger(__name__).warning(
                                "Capability seam %s: %s (%s)", seam_status["domain"], seam_status["state"],
                                seam_status.get("reason"))
                    except Exception:
                        logging.getLogger(__name__).exception("Connectors capability seam unavailable")
                    # #1360: the initial observer context refresh runs once the adapter gate and
                    # every capability seam have attached, so seraph.observer.v1 (and, for the
                    # calendar context source, seraph.calendar.v1) decide it; it is never
                    # refused by a boot window. A blocked domain records its visible block.
                    try:
                        from src.observer.manager import context_manager
                        await context_manager.refresh()
                    except Exception:
                        logging.getLogger(__name__).warning("Initial context refresh failed", exc_info=True)
                    yield
                finally:
                    from src.runtime_plugins.interfaces import interface_gate
                    interface_gate.detach()
                    session_manager.bind_task_continuity(None)
                    try:
                        from src.runtime_plugins.lifecycle import runtime_lifecycle
                        await runtime_lifecycle.stop()
                    except Exception:
                        logging.getLogger(__name__).exception("Runtime lifecycle shutdown failed")
                    # #1209: only after the lifecycle stopped, so no tick ever meets a detached gate.
                    from src.runtime_plugins.adapters import adapter_gate
                    adapter_gate.detach()
                    cordis_host.provider_reports_source = None
                    cordis_host.facade_activation_source = None
                    try:
                        await cordis_host.stop()
                    finally:
                        try:
                            await browser_seam.detach()
                        finally:
                            try:
                                await documents_seam.detach()
                            finally:
                                try:
                                    # #1329: closes new spawns only; running processes stay stoppable.
                                    await sandbox_seam.detach()
                                finally:
                                    await repository_seam.detach()  # #1328
    finally:
        # #1331: closed before the services stop; it never disconnects a session
        # (the provider-worker shutdown step does), so no admitted call is cut.
        from src.runtime_plugins.external_adapters import external_adapters_seam
        try:
            await external_adapters_seam.detach()
        finally:
            # #1333: the mail seam.
            from src.runtime_plugins.mail_seam import mail_seam
            try:
                await mail_seam.detach()
            finally:
                # #1334: the calendar seam.
                from src.runtime_plugins.calendar_seam import calendar_seam
                try:
                    await calendar_seam.detach()
                finally:
                    # #1335: the GitHub seam; it closes new admission only.
                    from src.runtime_plugins.github_seam import github_seam
                    try:
                        await github_seam.detach()
                    finally:
                        # #1309: the connector SDK seam, attached last, is detached last.
                        from src.runtime_plugins.connectors_seam import connectors_seam
                        await connectors_seam.detach()
        from src.model_fabric.near_tee_catalog import near_tee_catalog_refresher
        await near_tee_catalog_refresher.stop()
        from src.operator.home_projection import home_projection
        home_projection.stop()
        from src.work_board.historical_method import historical_method_service
        await historical_method_service.stop()
        session_manager.bind_task_continuity(None)
        try:
            if continuity is not None:
                await continuity.stop()
        finally:
            try:
                try:
                    await current_method.stop()
                finally:
                    await goal_programme_service.stop()
            finally:
                try:
                    if connection_sync_runtime is not None:
                        await connection_sync_runtime.stop()
                finally:
                    try:
                        if connection_sync_runtime is not None and _dispatcher.connection_sync_runtime is connection_sync_runtime:
                            _dispatcher.connection_sync_runtime = None
                    finally:
                        shutdown_scheduler()


def create_app() -> FastAPI:
    validate_auth_configuration()
    # Production serves no API schema or docs pages: they need no sign-in (#1138).
    production = settings.deployment_environment.strip().lower() in {"prod", "production"}
    schema_routes = {"docs_url": None, "redoc_url": None, "openapi_url": None} if production else {}
    app = FastAPI(
        **schema_routes,
        title="Seraph AI Assistant",
        version="2026.12.2",
        debug=settings.debug,
        lifespan=lifespan,
    )

    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    from src.extensions.state import ExtensionStateBusy
    from fastapi.responses import JSONResponse
    async def extension_state_busy(_request, _error):
        return JSONResponse(status_code=503, content={"detail": {
            "code": "extension_state_busy", "message": "Extension state is busy; explicitly retry after the current operation closes",
            "recovery_action": "explicit_retry", "automatic_retry": False}})
    app.add_exception_handler(ExtensionStateBusy, extension_state_busy)
    from src.workflows.selected_context_contract import SelectedContextError
    async def selected_context_failure(_request, error):
        return JSONResponse(status_code=error.status, content={"detail": {
            "code": error.code, "automatic_retry": False, "recovery_action": "explicit_review_or_discard"}})
    app.add_exception_handler(SelectedContextError, selected_context_failure)
    # A route or service that lets an AuthFailure escape answers its typed
    # 4xx/503 with the reason code, never a bare 500 (#1175).
    app.add_exception_handler(AuthFailure, auth_failure_handler)
    # A closed state gate (maintenance or shutdown, #1024) answers a typed 503.
    from src.db.engine import StateProviderUnavailable

    from src.auth.middleware import state_provider_unavailable_response

    async def state_provider_unavailable(_request, error):
        return state_provider_unavailable_response(error.reason_code)
    app.add_exception_handler(StateProviderUnavailable, state_provider_unavailable)

    # Interface domains (#1208): a route whose HTTP or WebSocket domain is not
    # activated answers the shared typed 503 (WebSocket: accept, then close
    # 1013); settings routes are never closed by their owner row. Inside authentication, so
    # the gate sees whether an operator was admitted: only then does the 503
    # carry the domain, state, reason and fix (non-/api paths and paired-edge
    # ingress reach it unauthenticated and get the bare 503). Inside CORS, so
    # the cockpit can read the body.
    # Optional adapter domains (#1209): an inactive observer or channel domain
    # answers the same typed 503 on its adapter routes; added first, so it sits
    # inside the interface gate (and inside authentication, CORS).
    from src.runtime_plugins.adapters import AdapterDomainMiddleware
    app.add_middleware(AdapterDomainMiddleware)
    # Capability seams (#1327, ADR-036 §5): a route of an inactive seam (browser,
    # documents) answers the same typed 503; added before the interface gate, so it runs inside it.
    from src.runtime_plugins.browser_seam import browser_seam as _browser_seam  # noqa: F401 - registers the seam
    from src.runtime_plugins.documents import documents_seam as _documents_seam  # noqa: F401 - registers the seam
    from src.runtime_plugins.sandbox_seam import sandbox_seam as _sandbox_seam  # noqa: F401 - registers (#1329)
    from src.runtime_plugins.repository_seam import repository_seam as _repository_seam  # noqa: F401 - #1328
    from src.runtime_plugins.external_adapters import external_adapters_seam as _mcp_seam  # noqa: F401 - registers
    from src.runtime_plugins.mail_seam import mail_seam as _mail_seam  # noqa: F401 - registers the seam (#1333)
    from src.runtime_plugins.calendar_seam import calendar_seam as _calendar_seam  # noqa: F401 - registers (#1334)
    from src.runtime_plugins.capability_seams import CapabilitySeamMiddleware
    app.add_middleware(CapabilitySeamMiddleware)
    from src.runtime_plugins.interfaces import InterfaceDomainMiddleware
    app.add_middleware(InterfaceDomainMiddleware)

    # Keep the authentication boundary outside API handlers so model and
    # capability authority cannot depend on model discretion. WebSocket
    # routes perform the equivalent handshake check themselves.
    app.add_middleware(OperatorAuthMiddleware)

    configured_origins = [
        value.strip().rstrip("/")
        for value in settings.operator_auth_allowed_origins.split(",")
        if value.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        # Credentialed browser access is restricted to the operator-declared
        # origins.  Do not add a wildcard-like localhost development set here:
        # the frontend port and host are deployment configuration, and an
        # unconfigured origin must not receive a session cookie.
        allow_origins=list(dict.fromkeys(configured_origins)),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Continuation-Cursor"],
    )
    # Native host production (#1138): outermost, so the built cockpit loads
    # with no login and while the HTTP interface domain is blocked, and an
    # /api or /ws request that bypassed the HTTPS ingress is refused first.
    from src.native_host import install_native_host
    install_native_host(app, host_mode=settings.seraph_host_mode, frontend_dist=settings.seraph_frontend_dist)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/runtime/status")
    async def runtime_status():
        try:
            runtime = _active_chat_runtime_status()
        except ExternalAgentRuntimeRemovedError as exc:
            raise HTTPException(status_code=410, detail=exc.payload()) from exc
        vlm_status = _sanitize_runtime_endpoints(
            effective_vlm_status(live_probe=deferred_vlm_live_probe())
        )
        default_model = settings.default_model.strip()
        from src.api.model_fabric_settings import model_fabric_runtime_status

        fabric_status = await model_fabric_runtime_status(str(runtime.get("active_profile") or ""))
        remote_inference_admission = await get_remote_inference_admission_broker().status()
        setup_status = fabric_status.get("openrouter_setup")
        remote_inference_admission["verification"] = {
            # The contract is covered by local deterministic tests; this
            # endpoint never turns that evidence into a live-provider claim.
            "contract": "contract_tested",
            "configuration": (
                "configured"
                if isinstance(setup_status, dict) and setup_status.get("credential_configured")
                else "configuration_required"
            ),
            "provider": "live_unverified",
        }
        effective_runtime = _augment_inference_readiness(
            _effective_runtime_route_status(runtime, vlm_status),
            fabric_status,
        )
        runtime, effective_runtime = _adr035_chat_identity(runtime, effective_runtime)
        return {
            "version": app.version,
            "build_id": f"SERAPH_PRIME_v{app.version}",
            **runtime,
            "effective_runtime": effective_runtime,
            "default_provider": _runtime_provider_label(
                default_model,
                api_base=_safe_runtime_endpoint(settings.llm_api_base),
            ),
            "default_model": default_model,
            "default_model_label": _runtime_model_label(default_model),
            "default_api_base": _safe_runtime_endpoint(settings.llm_api_base),
            "provider_profiles": _sanitize_runtime_endpoints(provider_profile_statuses()),
            "vlm_runtime": vlm_status,
            "model_fabric": fabric_status,
            "cordis_runtime": await cordis_host.refresh_status(),
            # Python-hosted providers, rechecked now (#1024).
            "providers": await _provider_readiness(app),
            # Which agent loop chat runs on, from the agent-loop owner row (#1019).
            "chat_runtime": await _chat_runtime_or_unavailable(),
            # Scheduled guardian work and every runtime domain owner (#1020).
            "guardian_runtime": await _guardian_runtime_or_unavailable(),
            # Which path the WorkBoard mail and meeting drafts take (#1144).
            "board_worker_runtime": await _board_worker_runtime_or_unavailable(),
            "runtime_domains": await _runtime_domains_or_unavailable(),
            # Which owner runs scheduled work and WorkBoard dispatch, and why not (#1025).
            "scheduler_runtime": await _lifecycle_runtime_or_unavailable("seraph.scheduler.v1"),
            "dispatch_runtime": await _lifecycle_runtime_or_unavailable("seraph.dispatch.v1"),
            # Whether this boot runs only management and settings, and the fix (#1210).
            "management_only": management_only_status(),
            # Which interface domains serve their routes, and why not (#1208).
            "interface_runtime": await _interface_runtime_or_unavailable(),
            # Which optional observer and channel adapters run, and the fix when not (#1209).
            "adapter_runtime": await _adapter_runtime_or_unavailable(),
            # Which capability seams (browser #1327, documents #1330, sandbox #1329, repository #1328,
            # MCP #1331, mail #1333, calendar #1334, GitHub #1335) may run, and why not.
            "capability_runtime": await _capability_runtime_or_unavailable(),
            # Bundles, owners, epochs, provider digests and pins as booted (ADR-036, #1198).
            "composition": await _composition_dump_or_unavailable(),
            # Keep the historical key for API consumers while exposing the
            # active resource class explicitly.  No GPU service is contacted.
            "gpu_admission": remote_inference_admission,
            "remote_inference_admission": remote_inference_admission,
            "timezone": settings.user_timezone,
            "llm_logging_enabled": settings.llm_log_enabled,
            # Which operator authentication mode is in effect (#1161).
            "operator_auth": auth_mode_status(),
        }

    from src.api.router import api_router

    app.include_router(api_router)

    return app
