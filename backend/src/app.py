import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from config.settings import settings
from src.llm_runtime import effective_runtime_model_id, provider_profile_statuses, provider_profiles, resolve_runtime_profile
from src.model_fabric.configuration import (
    effective_workload_policy,
    read_model_fabric_configuration,
)
from src.model_fabric.remote_inference_admission import get_remote_inference_admission_broker
from src.operators.local_codex import ExternalAgentRuntimeRemovedError, reject_legacy_external_agent_model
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


_RUNTIME_INVENTORY_RECOVERY = "Restart Seraph; the runtime inventory is unreadable."


async def _owner_status_or_unavailable(
    awaitable_factory: Callable[[], Awaitable[dict]],
    *,
    reason: str | None = None,
    log_message: str,
    shape_extras: dict[str, object],
    recovery: str | None = None,
    management_only: bool = False,
) -> dict:
    """One owner-status row read that never fails the status read (#1587).

    ``awaitable_factory`` is called inside the guard, so an owner whose lazy
    import fails still answers the fixed unavailable payload. ``shape_extras``
    is the row's fixed key set — the agent-loop rows carry ``loop``, the
    state-shape rows carry ``state`` — and ``reason``/``recovery`` fold in
    after it, keeping the payload's key order. ``management_only`` folds the
    management-only boot block (#1210) into the row like the loop owners.
    """
    try:
        status = await awaitable_factory()
        if management_only:
            status = _management_only_loop(status)
        return status
    except Exception:
        logging.getLogger(__name__).warning(log_message, exc_info=True)
        payload = dict(shape_extras)
        if reason is not None:
            payload["reason"] = reason
        if recovery is not None:
            payload["recovery"] = recovery
        return payload


async def _chat_runtime_or_unavailable() -> dict:
    """Runtime status never fails because the composition inventory is unreadable."""
    return await _owner_status_or_unavailable(
        lambda: chat_runtime_status(_active_runtime_host()),
        reason="chat_runtime_status_unavailable",
        log_message="Chat runtime status unavailable",
        shape_extras={"loop": "blocked", "route": "chat_agent", "owner_epoch": None, "owner_kind": None},
        recovery=_RUNTIME_INVENTORY_RECOVERY,
        management_only=True,
    )
from src.runtime_plugins.guardian_turns import guardian_runtime_status, runtime_domains_status
from src.runtime_plugins.board_worker_turns import board_worker_runtime_status
from src.runtime_plugins.management_only import management_only_status


async def _guardian_runtime_or_unavailable() -> dict:
    """Runtime status never fails because guardian routing cannot read its owner rows (#1020)."""
    return await _owner_status_or_unavailable(
        lambda: guardian_runtime_status(_active_runtime_host()),
        reason="guardian_runtime_status_unavailable",
        log_message="Guardian runtime status unavailable",
        shape_extras={"loop": "blocked", "owner_epoch": None},
        recovery=_RUNTIME_INVENTORY_RECOVERY,
        management_only=True,
    )


async def _board_worker_runtime_or_unavailable() -> dict:
    """Runtime status never fails because draft routing cannot read its owner rows (#1144)."""
    return await _owner_status_or_unavailable(
        lambda: board_worker_runtime_status(_active_runtime_host()),
        reason="board_worker_runtime_status_unavailable",
        log_message="Board worker runtime status unavailable",
        shape_extras={"loop": "blocked", "owner_epoch": None},
        recovery=_RUNTIME_INVENTORY_RECOVERY,
        management_only=True,
    )


async def _legacy_retirement_status() -> dict:
    from src.runtime_plugins.cutover import current_legacy_retirement
    return await current_legacy_retirement()


async def _runtime_domains_or_unavailable() -> list[dict]:
    """Every runtime domain owner row; the fallback stays a per-domain list (#1587)."""
    try:
        return await runtime_domains_status(_active_runtime_host())
    except Exception:
        logging.getLogger(__name__).warning("Runtime domain status unavailable", exc_info=True)
        from src.runtime_plugins.ownership import DOMAINS
        return [{"domain": domain, "owner_kind": None, "epoch": None, "state": "unavailable",
                 "reason": "runtime_domains_status_unavailable",
                 "recovery": _RUNTIME_INVENTORY_RECOVERY} for domain in DOMAINS]
from src.runtime_plugins.bridge import canonical_cordis_host, cordis_host, select_composition_host

_IMPORTED_CORDIS_HOST = cordis_host


def _active_runtime_host():
    # If src.app was first imported while bridge.cordis_host was patched,
    # use bridge's canonical singleton rather than that stale patch, while
    # preserving explicit src.app.cordis_host overrides and never adopting
    # a proof-only bridge.cordis_host stub in /api/runtime/status.
    override = cordis_host if cordis_host is not _IMPORTED_CORDIS_HOST else canonical_cordis_host()
    return select_composition_host(override=override)


async def _composition_dump_owner_status() -> dict:
    from src.runtime_plugins.composition_dump import live_composition_dump
    return await live_composition_dump(_active_runtime_host())


async def _composition_dump_or_unavailable() -> dict:
    """The read-only, secret-free composition dump (ADR-036, #1198); never fails the status read."""
    return await _owner_status_or_unavailable(
        _composition_dump_owner_status,
        log_message="Composition dump unavailable",
        shape_extras={"schema": "seraph-composition-dump.v1", "source": "live",
                      "inventory": {"state": "unavailable", "reason": "composition_dump_unavailable"}},
    )


async def _lifecycle_owner_status(domain: str) -> dict:
    from src.runtime_plugins.lifecycle import lifecycle_runtime_status
    return await lifecycle_runtime_status(domain)


async def _lifecycle_runtime_or_unavailable(domain: str) -> dict:
    """Scheduler/dispatch lifecycle owner and state (#1025); never fails the status read."""
    return await _owner_status_or_unavailable(
        lambda: _lifecycle_owner_status(domain),
        reason="lifecycle_runtime_status_unavailable",
        log_message="Lifecycle runtime status unavailable",
        shape_extras={"domain": domain, "state": "unavailable", "owner": None, "owner_epoch": None},
        recovery=_RUNTIME_INVENTORY_RECOVERY,
    )
from src.security.trust_contract import EgressClass
from src.auth.middleware import OperatorAuthMiddleware, auth_failure_handler
from src.auth.service import AuthFailure, auth_mode_status, validate_auth_configuration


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
    api_base: str | None = None,
) -> str:
    model = (model or settings.default_model).strip()
    api_base = (api_base if api_base is not None else settings.llm_api_base).strip()
    if model.startswith("openrouter/") or "openrouter" in api_base:
        return "openrouter"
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
        "provider": _runtime_provider_label(model, api_base=api_base),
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
    # readiness receipt. Legacy persisted/settings values remain useful for
    # historical readback but cannot make an active persisted route appear
    # ready or blocked.
    provider_only = True if setup is not None else bool(
        getattr(settings, "openrouter_provider_only", True)
    )
    # The retired provider's env key is never read (#1484).
    configured_key = str(settings.openrouter_api_key or "").strip()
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


async def _capability_owner_status() -> dict:
    from src.runtime_plugins.browser_seam import browser_seam  # noqa: F401 - registers the seam
    from src.runtime_plugins.documents import documents_seam  # noqa: F401 - registers the seam
    from src.runtime_plugins.sandbox_seam import sandbox_seam  # noqa: F401 - registers the seam (#1329)
    from src.runtime_plugins.repository_seam import repository_seam  # noqa: F401 - #1328
    from src.runtime_plugins.external_adapters import external_adapters_seam  # noqa: F401 - registers the seam
    from src.runtime_plugins.mail_seam import mail_seam  # noqa: F401 - registers the seam (#1333)
    from src.runtime_plugins.calendar_seam import calendar_seam  # noqa: F401 - registers the seam (#1334)
    from src.runtime_plugins.github_seam import github_seam  # noqa: F401 - registers the seam (#1335)
    from src.runtime_plugins.connectors_seam import connectors_seam  # noqa: F401 - registers the seam (#1309)
    from src.runtime_plugins.coach_seam import coach_seam  # noqa: F401 - registers the seam (#1471)
    from src.runtime_plugins.capability_seams import capability_runtime_status
    return await capability_runtime_status()


async def _capability_runtime_or_unavailable() -> dict:
    """Capability seam activation (#1327, #1330, #1331, #1333, #1334, #1335, #1309); never fails the status read."""
    return await _owner_status_or_unavailable(
        _capability_owner_status,
        reason="capability_runtime_status_unavailable",
        log_message="Capability runtime status unavailable",
        shape_extras={"seams": []},
    )


async def _interface_owner_status() -> dict:
    from src.runtime_plugins.interfaces import interface_runtime_status
    return await interface_runtime_status()


async def _interface_runtime_or_unavailable() -> dict:
    """Interface domain activation (#1208); never fails the status read."""
    return await _owner_status_or_unavailable(
        _interface_owner_status,
        reason="interface_runtime_status_unavailable",
        log_message="Interface runtime status unavailable",
        shape_extras={"managed": None, "cockpit_selected": None, "python_host": None, "domains": []},
    )


async def _adapter_owner_status() -> dict:
    from src.runtime_plugins.adapters import adapter_runtime_status
    return await adapter_runtime_status()


async def _adapter_runtime_or_unavailable() -> dict:
    """Optional observer and channel adapter activation (#1209); never fails the status read."""
    return await _owner_status_or_unavailable(
        _adapter_owner_status,
        reason="adapter_runtime_status_unavailable",
        log_message="Adapter runtime status unavailable",
        shape_extras={"managed": None, "degraded": None, "domains": [], "adapters": []},
    )



_REDACTED_VALIDATION_INPUT = "[REDACTED]"


def _redact_validation_errors(value: Any) -> Any:
    """Recursively replace ``input`` fields in FastAPI/Pydantic 422 errors (#1676)."""
    if isinstance(value, dict):
        return {
            key: (_REDACTED_VALIDATION_INPUT if key == "input" else _redact_validation_errors(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_validation_errors(item) for item in value]
    return value


def create_app() -> FastAPI:
    validate_auth_configuration()
    # Production serves no API schema or docs pages: they need no sign-in (#1138).
    production = settings.deployment_environment.strip().lower() in {"prod", "production"}
    schema_routes = {"docs_url": None, "redoc_url": None, "openapi_url": None} if production else {}
    from src.version import SERAPH_VERSION

    app = FastAPI(
        **schema_routes,
        title="Seraph AI Assistant",
        version=SERAPH_VERSION,
        debug=settings.debug,
    )
    # A pure factory (#1211): building the application starts nothing. Only the worker entry
    # composes it (``runtime_plugins.application.compose_application``); until then it serves nothing.
    app.state.composition = None

    from src.extensions.state import ExtensionStateBusy
    from fastapi.responses import JSONResponse

    async def request_validation_error_handler(_request: Any, error: RequestValidationError) -> JSONResponse:
        redacted = _redact_validation_errors(error.errors())
        safe_detail = jsonable_encoder(redacted, custom_encoder={Exception: str})
        return JSONResponse(
            status_code=422,
            content={"detail": safe_detail},
            headers={"Cache-Control": "no-store"},
        )

    app.add_exception_handler(RequestValidationError, request_validation_error_handler)  # type: ignore[arg-type]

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
    # #1521: retired benchmark callers fail closed with HTTP 410 instead of fake passing summaries.
    from src.operator.retired_benchmark_harness import EvalHarnessRetiredError

    async def eval_harness_retired(_request, error):
        return JSONResponse(
            status_code=error.status_code,
            content={"code": error.code.value, "detail": error.message, "retired": True},
            headers={"Cache-Control": "no-store"},
        )
    app.add_exception_handler(EvalHarnessRetiredError, eval_harness_retired)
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
    from src.runtime_plugins.coach_seam import coach_seam as _coach_seam  # noqa: F401 - #1471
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
        expose_headers=["X-Continuation-Cursor", "X-Coach-Thread-Revision"],
    )
    # Native host production (#1138): outermost, so the built cockpit loads
    # with no login and while the HTTP interface domain is blocked, and an
    # /api or /ws request that bypassed the HTTPS ingress is refused first.
    from src.native_host import install_native_host
    install_native_host(app, host_mode=settings.seraph_host_mode, frontend_dist=settings.seraph_frontend_dist)
    # Outermost of all (#1211): an application served without its composition answers only the typed 503.
    from src.runtime_plugins.application import ApplicationCompositionMiddleware
    app.add_middleware(ApplicationCompositionMiddleware)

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
        if effective_runtime.get("active_provider_policy") in {"near_tee_only", "own_server_only"}:
            # Keep the model-fabric projection on the same chat route as the
            # effective receipt (#1484). The configured profile may be a
            # retired default; the route in use is the NEAR/own-server slot.
            readiness = dict(effective_runtime["inference_readiness"])
            readiness["profile_id"] = effective_runtime.get("configured_profile")
            fabric_status["inference_readiness"] = readiness
            if fabric_status["status"] != "degraded":
                fabric_status["status"] = readiness["status"]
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
            "cordis_runtime": await _active_runtime_host().refresh_status(),
            # Python-hosted providers, rechecked now (#1024).
            "providers": await _provider_readiness(app),
            # Which agent loop chat runs on, from the agent-loop owner row (#1019).
            "chat_runtime": await _chat_runtime_or_unavailable(),
            # Scheduled guardian work and every runtime domain owner (#1020).
            "guardian_runtime": await _guardian_runtime_or_unavailable(),
            # Which path the WorkBoard mail and meeting drafts take (#1144).
            "board_worker_runtime": await _board_worker_runtime_or_unavailable(),
            "runtime_domains": await _runtime_domains_or_unavailable(),
            # Whether legacy is still a rollback target here, what blocks its retirement, and the backup (#1211).
            "legacy_retirement": await _legacy_retirement_status(),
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
