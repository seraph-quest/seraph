"""Shared LLM configuration and fallback helpers."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass, replace
import hashlib
import ipaddress
import json
from decimal import Decimal
import logging
import math
import os
import time
from collections.abc import Callable
from fnmatch import fnmatchcase
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse, urlsplit, urlunsplit
from uuid import uuid4

from smolagents import LiteLLMModel as BaseLiteLLMModel, Tool
from smolagents.models import (
    ChatMessage,
    MessageRole,
    get_clean_message_list,
    get_tool_json_schema,
    tool_role_conversions,
)

from config.settings import settings
from src.agent.prompt_compaction import compact_messages_for_local_runtime
from src.utils.clock import get_clock
from src.utils.http_body import closing_body
from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.audit.repository import audit_repository
from src.local_runtime_profiles import local_runtime_profile
from src.model_fabric.contracts import (
    InferenceRequestContext,
    NoCompliantModelRouteError,
    ProviderProfile,
    SUPPORTED_SECRET_REFS,
    finalized_openai_compatible_body,
    provider_uncertain_on_error,
    transport_model_for_provider,
)
from src.model_fabric.remote_inference_admission import (
    RemoteInferenceAdmissionError as GpuAdmissionError,
    RemoteInferenceAdmissionIdentityError as GpuAdmissionIdentityError,
    RemoteInferenceAdmissionRequest as GpuAdmissionRequest,
    current_remote_inference_receipt_binding,
    prepare_bound_remote_inference,
    bind_accounting_profile,
    get_remote_inference_admission_broker,
    stable_remote_inference_operation_id,
)
from src.operators.local_codex import reject_legacy_external_agent_model
from src.utils.background import track_task
from src.security.trust_contract import (
    DestinationClass,
    TrustDecision,
    TrustDestination,
    evaluate_trust,
    strict_local_inference_request,
)
from src.vlm_runtime import (
    SCREENSHOT_VLM_PROFILE_ID,
    effective_vlm_api_key,
    effective_vlm_chat_api_base,
)

logger = logging.getLogger(__name__)
_runtime_request_lock = Lock()
_runtime_requests: dict[str, bool] = {}
# Monotonic deadlines of registered requests whose caller waits with a timeout.
_runtime_request_deadlines: dict[str, float] = {}
# Request ids whose turn reached a provider transport at least once.
_runtime_request_contacts: set[str] = set()
_target_health_lock = Lock()
_unhealthy_targets: dict[tuple[str, str | None, str | None], float] = {}
_target_feedback_lock = Lock()
_BUILT_IN_RUNTIME_PROFILES = {"default", "local"}
_GUARDRAIL_TIERS = {"low": 0, "medium": 1, "high": 2}
_RECENT_FEEDBACK_WINDOW_SECONDS = 900.0
_FAILURE_KIND_SCORES = {
    "auth": 4.0,
    "rate_limited": 2.5,
    "timeout": 2.0,
    "unavailable": 2.0,
    "server_error": 1.5,
    "validation": 1.0,
    "unknown": 1.0,
}
_runtime_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "llm_runtime_request_id",
    default=None,
)


@dataclass
class _TargetFeedback:
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    recent_success_count: int = 0
    recent_failure_count: int = 0
    last_success_at: float | None = None
    last_failure_at: float | None = None
    last_failure_kind: str | None = None
    last_error: str | None = None


_target_feedback: dict[tuple[str, str | None, str | None], _TargetFeedback] = {}

_model_fabric_streaming_transport: Any = None
_model_fabric_receipt_hooks: Any = None


def configure_model_fabric_streaming(*, transport: Any, receipt_hooks: Any) -> None:
    """Install governed transport/receipt adapters; absent adapters fail closed."""
    global _model_fabric_streaming_transport, _model_fabric_receipt_hooks
    _model_fabric_streaming_transport = transport
    _model_fabric_receipt_hooks = receipt_hooks


class ProviderProfileConfigurationError(RuntimeError):
    """Raised when a selected provider profile is not usable."""


def _redact_text(value: str | None) -> str | None:
    if value is None:
        return None
    redacted = value
    for secret in (
        settings.llm_api_key,
        settings.openrouter_api_key,
        settings.openai_api_key,
        settings.anthropic_api_key,
        settings.local_llm_api_key,
        settings.local_vlm_api_key,
        settings.seraph_vlm_api_key,
        settings.fallback_llm_api_key,
    ):
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
    for env_name in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        env_value = os.getenv(env_name, "")
        if env_value:
            redacted = redacted.replace(env_value, "[redacted]")
    for profile in _configured_provider_profiles().values():
        profile_secret = profile.api_key
        if profile_secret:
            redacted = redacted.replace(profile_secret, "[redacted]")
    return redacted


def _redact_for_status(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, nested_value in value.items():
            normalized_key = _normalize_policy_tag(str(key))
            if any(marker in normalized_key for marker in ("api_key", "authorization", "token", "secret", "password")):
                redacted[str(key)] = "[redacted]"
            else:
                redacted[str(key)] = _redact_for_status(nested_value)
        return redacted
    if isinstance(value, list):
        return [_redact_for_status(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_for_status(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value) or ""
    return value


def _secret_value(env_name: str) -> str:
    if not env_name:
        return ""
    if env_name == "OPENAI_API_KEY":
        return settings.openai_api_key or os.getenv(env_name, "")
    if env_name == "OPENROUTER_API_KEY":
        return settings.openrouter_api_key or os.getenv(env_name, "")
    if env_name == "ANTHROPIC_API_KEY":
        return settings.anthropic_api_key or os.getenv(env_name, "")
    if env_name == "LLM_API_KEY":
        return settings.llm_api_key or os.getenv(env_name, "")
    if env_name == "LOCAL_LLM_API_KEY":
        return settings.local_llm_api_key or os.getenv(env_name, "")
    if env_name == "SERAPH_VLM_API_KEY":
        return settings.seraph_vlm_api_key or settings.local_vlm_api_key or settings.local_llm_api_key or os.getenv(env_name, "")
    raise ProviderProfileConfigurationError("provider profile references an unsupported secret")


def _safe_error(error: Exception | str | None) -> str:
    if error is None:
        return ""
    return _redact_text(str(error)) or ""


def _api_key_fingerprint(api_key: str | None) -> str | None:
    if not api_key:
        return None
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def _primary_api_key() -> str:
    return settings.llm_api_key or settings.openrouter_api_key


def _provider_secret_env(provider_kind: str) -> str:
    if provider_kind in {"openai", "codex"}:
        return "OPENAI_API_KEY"
    if provider_kind == "anthropic":
        return "ANTHROPIC_API_KEY"
    if provider_kind == "openrouter":
        return "OPENROUTER_API_KEY"
    return ""


def _provider_default_api_base(provider_kind: str) -> str:
    if provider_kind in {"openai", "codex", "openai_compatible"}:
        return "https://api.openai.com/v1"
    if provider_kind == "openrouter":
        return "https://openrouter.ai/api/v1"
    if provider_kind in {"local", "ollama"}:
        return "http://localhost:11434/v1"
    return ""


def _normal_profile_id(value: str) -> str:
    return _normalize_policy_tag(value).replace("_", "-")


def _profile_tuple(raw_value: Any) -> tuple[str, ...]:
    if isinstance(raw_value, list | tuple):
        return tuple(
            _normalize_policy_tag(str(item))
            for item in raw_value
            if str(item).strip()
        )
    if isinstance(raw_value, str):
        return tuple(_parse_policy_tags(raw_value))
    return ()


def _profile_models(raw_value: Any) -> tuple[str, ...]:
    if isinstance(raw_value, list | tuple):
        return tuple(str(item).strip() for item in raw_value if str(item).strip())
    if isinstance(raw_value, str):
        return tuple(item.strip() for item in raw_value.split("|") if item.strip())
    return ()


def _profile_bool(raw_value: Any, *, default: bool) -> bool:
    if raw_value is None:
        return default
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, str):
        normalized = raw_value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return bool(raw_value)


def _profile_optional_nonnegative_int(raw_value: Any) -> int | None:
    if raw_value is None or raw_value == "":
        return None
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _profile_optional_float(raw_value: Any) -> float | None:
    if raw_value is None or raw_value == "":
        return None
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        return None


def _sanitized_api_base(raw_value: object) -> str:
    value = str(raw_value or "").strip()
    try:
        parsed = urlsplit(value)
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
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/"), "", ""))


def _profile_from_payload(profile_id: str, payload: Any) -> ProviderProfile | None:
    if not isinstance(payload, dict):
        return None
    provider_kind = _normalize_policy_tag(str(payload.get("provider_kind") or payload.get("provider") or ""))
    model = str(payload.get("model") or payload.get("default_model") or "").strip()
    if not provider_kind or not model:
        return None
    options = payload.get("options")
    if not isinstance(options, dict):
        options = {}
    secret_env = str(
        payload.get("env_secret")
        or payload.get("secret_env")
        or payload.get("env_var")
        or ""
    ).strip()
    resolved_secret_env = secret_env or _provider_secret_env(provider_kind)
    if resolved_secret_env and resolved_secret_env not in SUPPORTED_SECRET_REFS:
        return None
    raw_api_base = payload.get("api_base") or _provider_default_api_base(provider_kind)
    api_base = _sanitized_api_base(raw_api_base)
    if not api_base:
        return None
    cost_microusd = _profile_optional_nonnegative_int(payload.get("cost_microusd"))
    cost_source = str(payload.get("cost_source") or "").strip() or None
    cost_source_updated_at = _profile_optional_float(payload.get("cost_source_updated_at"))
    pricing_fields = (
        cost_microusd is not None,
        cost_source is not None,
        cost_source_updated_at is not None,
    )
    if any(pricing_fields) and not all(pricing_fields):
        return None
    if cost_source is not None:
        from src.model_fabric.receipts import safe_code

        try:
            safe_code(cost_source, field_name="cost source")
        except ValueError:
            return None
    if cost_source_updated_at is not None and (
        not math.isfinite(cost_source_updated_at) or cost_source_updated_at < 0
    ):
        return None
    return ProviderProfile(
        id=_normal_profile_id(profile_id),
        provider_kind=provider_kind,
        model=transport_model_for_provider(provider_kind, model),
        routing_model=model,
        api_base=api_base,
        secret_env=resolved_secret_env,
        options=dict(options),
        capabilities=_profile_tuple(payload.get("capabilities")),
        cost_tier=_normalize_guardrail_tier(str(payload.get("cost") or payload.get("cost_tier") or "")),
        latency_tier=_normalize_guardrail_tier(str(payload.get("latency") or payload.get("latency_tier") or "")),
        task_class=_normalize_policy_tag(str(payload.get("task") or payload.get("task_class") or "")) or None,
        task_classes=_profile_tuple(payload.get("task_classes")),
        budget_class=_normalize_guardrail_tier(str(payload.get("budget") or payload.get("budget_class") or "")),
        fallback_models=_profile_models(payload.get("fallback", payload.get("fallback_models"))),
        enabled=_profile_bool(payload.get("enabled"), default=True),
        keyless=_profile_bool(payload.get("keyless"), default=provider_kind in {"local", "ollama"}),
        safety_notes=str(payload.get("safety_notes") or "").strip(),
        transport_adapter=_normalize_policy_tag(
            str(payload.get("transport_adapter") or "openai_compatible_chat")
        ),
        context_window_tokens=_profile_optional_nonnegative_int(payload.get("context_window_tokens")),
        max_output_tokens=_profile_optional_nonnegative_int(payload.get("max_output_tokens")),
        cost_microusd=cost_microusd,
        cost_source=cost_source,
        cost_source_updated_at=cost_source_updated_at,
        local_resource_ms=_profile_optional_nonnegative_int(payload.get("local_resource_ms")),
        max_latency_ms=_profile_optional_nonnegative_int(payload.get("max_latency_ms")),
        follow_redirects=_profile_bool(payload.get("follow_redirects"), default=False),
    )


def _configured_provider_profiles() -> dict[str, ProviderProfile]:
    raw_profiles = settings.llm_provider_profiles.strip()
    profiles: dict[str, ProviderProfile] = {}
    if raw_profiles:
        try:
            payload = json.loads(raw_profiles)
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict):
            raw_items = payload.get("profiles", payload)
            if isinstance(raw_items, dict):
                for profile_id, raw_profile in raw_items.items():
                    profile = _profile_from_payload(str(profile_id), raw_profile)
                    if profile is not None:
                        profiles[profile.id] = profile
            elif isinstance(raw_items, list):
                for raw_profile in raw_items:
                    if not isinstance(raw_profile, dict):
                        continue
                    profile_id = str(raw_profile.get("id") or raw_profile.get("name") or "").strip()
                    if not profile_id:
                        continue
                    profile = _profile_from_payload(profile_id, raw_profile)
                    if profile is not None:
                        profiles[profile.id] = profile
        elif isinstance(payload, list):
            for raw_profile in payload:
                if not isinstance(raw_profile, dict):
                    continue
                profile_id = str(raw_profile.get("id") or raw_profile.get("name") or "").strip()
                if not profile_id:
                    continue
                profile = _profile_from_payload(profile_id, raw_profile)
                if profile is not None:
                    profiles[profile.id] = profile
    return {
        profile_id: replace(
            profile,
            model=transport_model_for_provider(profile.provider_kind, profile.routing_model or profile.model),
            routing_model=profile.routing_model or profile.model,
        )
        for profile_id, profile in profiles.items()
    }


def _openrouter_policy_options(*, vision: bool = False) -> dict[str, object]:
    """Build the server-side OpenRouter policy attached to a profile.

    The allow-list is intentionally empty until an operator selects approved
    upstreams.  The model-fabric selector treats that as a configuration block
    rather than silently accepting the gateway's default routing.
    """
    upstreams = tuple(
        item.strip()
        for item in str(getattr(settings, "openrouter_allowed_upstreams", "") or "").split(",")
        if item.strip()
    )
    return {
        "provider": {
            "only": list(upstreams),
            "allow_fallbacks": bool(getattr(settings, "openrouter_allow_fallbacks", False)),
            "require_parameters": bool(getattr(settings, "openrouter_require_parameters", True)),
            "data_collection": str(getattr(settings, "openrouter_data_collection", "deny") or "deny"),
            "data_retention_policy": str(
                getattr(settings, "openrouter_data_retention_policy", "deny") or "deny"
            ),
            "zdr": bool(getattr(settings, "openrouter_zero_data_retention", False)) if vision else True,
        }
    }


def _builtin_provider_profiles() -> dict[str, ProviderProfile]:
    configured_default_model = settings.default_model.strip() or "openrouter/anthropic/claude-sonnet-4"
    profiles = {
        "openrouter": ProviderProfile(
            id="openrouter",
            provider_kind="openrouter",
            model=transport_model_for_provider("openrouter", configured_default_model),
            routing_model=configured_default_model,
            api_base="https://openrouter.ai/api/v1",
            secret_env="OPENROUTER_API_KEY",
            capabilities=("text", "reasoning", "tool_use", "streaming"),
            cost_tier="medium",
            latency_tier="medium",
            task_class="general",
            task_classes=(
                "interactive_chat",
                "report_synthesis",
                "memory_synthesis",
                "agent_reasoning",
            ),
            budget_class="medium",
            options=_openrouter_policy_options(),
            safety_notes="OpenRouter-compatible cloud profile; credentials stay provider-scoped.",
        ),
        "openai-compatible": ProviderProfile(
            id="openai-compatible",
            provider_kind="openai_compatible",
            model=settings.default_model.strip() or "openai/gpt-4.1-mini",
            api_base=settings.llm_api_base.strip() or "https://api.openai.com/v1",
            secret_env="LLM_API_KEY",
            capabilities=("reasoning", "tool_use"),
            cost_tier="medium",
            latency_tier="medium",
            task_class="general",
            budget_class="medium",
            safety_notes="Generic OpenAI-compatible profile backed by LLM_API_BASE and LLM_API_KEY.",
        ),
        "codex-openai": ProviderProfile(
            id="codex-openai",
            provider_kind="openai",
            model="openai/gpt-5.5",
            api_base="https://api.openai.com/v1",
            secret_env="OPENAI_API_KEY",
            options={"reasoning_effort": "low"},
            capabilities=("reasoning", "tool_use", "coding"),
            cost_tier="high",
            latency_tier="medium",
            task_class="coding",
            budget_class="high",
            safety_notes="OpenAI GPT-5.5 profile with low reasoning effort configured as a request option; model id uses the LiteLLM provider prefix.",
        ),
        "gpt-5.5-low": ProviderProfile(
            id="gpt-5.5-low",
            provider_kind="openai",
            model="openai/gpt-5.5",
            api_base="https://api.openai.com/v1",
            secret_env="OPENAI_API_KEY",
            options={"reasoning_effort": "low"},
            capabilities=("reasoning", "tool_use", "coding"),
            cost_tier="high",
            latency_tier="medium",
            task_class="coding",
            budget_class="high",
            safety_notes="Compatibility alias for codex-openai; model uses LiteLLM id openai/gpt-5.5 and reasoning_effort stays a request option.",
        ),
        "claude-anthropic": ProviderProfile(
            id="claude-anthropic",
            provider_kind="anthropic",
            model="anthropic/claude-sonnet-4-20250514",
            api_base="",
            secret_env="ANTHROPIC_API_KEY",
            capabilities=("reasoning", "tool_use", "writing"),
            cost_tier="high",
            latency_tier="medium",
            task_class="general",
            budget_class="high",
            safety_notes="Anthropic-keyed Claude profile; operators may pin the exact provider model id in LLM_PROVIDER_PROFILES.",
        ),
    }
    # Embeddings are a separate capability and transport contract.  Do not
    # synthesize a default model here: an operator must explicitly configure
    # an OpenRouter-qualified embedding model before this profile exists.
    configured_embedding_model = str(getattr(settings, "embedding_model", "") or "").strip()
    if (
        configured_embedding_model.startswith("openrouter/")
        and "/" in configured_embedding_model.removeprefix("openrouter/")
        and not any(character.isspace() for character in configured_embedding_model)
    ):
        profiles["memory_embedding"] = ProviderProfile(
            id="memory_embedding",
            provider_kind="openrouter",
            model=transport_model_for_provider("openrouter", configured_embedding_model),
            routing_model=configured_embedding_model,
            api_base="https://openrouter.ai/api/v1",
            secret_env="OPENROUTER_API_KEY",
            capabilities=("embedding",),
            task_class="memory_embedding",
            task_classes=("memory_embedding",),
            budget_class="medium",
            options=_openrouter_policy_options(),
            safety_notes=(
                "Canonical memory embedding profile; requires explicit OpenRouter policy, "
                "capability proofs, and cloud-egress consent."
            ),
            transport_adapter="openai_compatible_embeddings",
            context_window_tokens=int(settings.local_runtime_context_window_tokens),
            max_output_tokens=1,
            max_latency_ms=max(int(settings.consolidation_llm_timeout * 1000), 1),
        )
    from src.observer.screen_analysis_settings import effective_screen_analysis_model

    screenshot_vlm_model = effective_screen_analysis_model()
    if screenshot_vlm_model:
        screenshot_routing_model = screenshot_vlm_model.strip()
        profiles[SCREENSHOT_VLM_PROFILE_ID] = ProviderProfile(
            id=SCREENSHOT_VLM_PROFILE_ID,
            provider_kind="openrouter",
            model=transport_model_for_provider("openrouter", screenshot_routing_model),
            routing_model=screenshot_routing_model,
            api_base="https://openrouter.ai/api/v1",
            secret_env="OPENROUTER_API_KEY",
            capabilities=("text", "vision", "structured_output"),
            cost_tier="medium",
            latency_tier="medium",
            task_class="vision_analysis",
            task_classes=("vision_analysis",),
            budget_class="medium",
            options=_openrouter_policy_options(vision=True),
            safety_notes="Governed OpenRouter screenshot profile; requires explicit vision consent and ZDR policy.",
            transport_adapter="openai_compatible_chat",
            context_window_tokens=int(settings.local_runtime_context_window_tokens),
            max_output_tokens=int(settings.model_max_tokens),
            max_latency_ms=max(int(settings.agent_chat_timeout * 1000), 1),
        )
    if has_local_model_profile():
        local_chat_api_base = effective_vlm_chat_api_base()
        profiles["local-ollama"] = ProviderProfile(
            id="local-ollama",
            provider_kind="local",
            model=settings.local_model.strip(),
            api_base=settings.local_llm_api_base.strip() or "http://localhost:11434/v1",
            capabilities=("text", "streaming", "local", "private"),
            cost_tier="low",
            latency_tier="low",
            task_class="general",
            task_classes=(
                "interactive_chat",
                "report_synthesis",
                "memory_synthesis",
                "agent_reasoning",
            ),
            budget_class="low",
            keyless=True,
            safety_notes="Local Ollama-compatible profile.",
            context_window_tokens=int(settings.local_runtime_context_window_tokens),
            max_output_tokens=int(settings.model_max_tokens),
            local_resource_ms=max(int(settings.agent_chat_timeout * 1000), 1),
            max_latency_ms=max(int(settings.agent_chat_timeout * 1000), 1),
        )
        if local_chat_api_base:
            for profile_id in ("screenshot_fast", "report_thinking", "chat_thinking", "strategist_fast"):
                runtime_profile = local_runtime_profile(profile_id)
                profiles[f"local-gemma-{profile_id.replace('_', '-')}"] = ProviderProfile(
                    id=f"local-gemma-{profile_id.replace('_', '-')}",
                    provider_kind="local",
                    model=settings.local_model.strip(),
                    api_base=local_chat_api_base,
                    capabilities=(
                        "text",
                        "streaming",
                        "structured_output",
                        "local",
                        "private",
                        "reasoning_profile",
                        runtime_profile.reasoning,
                    ),
                    cost_tier="low",
                    latency_tier="low" if runtime_profile.priority != "background" else "medium",
                    task_class=runtime_profile.runtime_path,
                    task_classes=(
                        "vision_analysis"
                        if profile_id == "screenshot_fast"
                        else "interactive_chat"
                        if profile_id == "chat_thinking"
                        else "agent_reasoning"
                        if profile_id == "strategist_fast"
                        else "report_synthesis",
                    ) + (("memory_synthesis",) if profile_id == "report_thinking" else ()),
                    budget_class="low",
                    keyless=not bool(effective_vlm_api_key()),
                    secret_env="SERAPH_VLM_API_KEY",
                    options=_local_gemma_profile_options(profile_id),
                    safety_notes=(
                        "Local Gemma profile contract. Treat as unsafe for production "
                        "profile routing until the local runtime proof receipt says safe."
                    ),
                    context_window_tokens=int(settings.local_runtime_context_window_tokens),
                    max_output_tokens=int(runtime_profile.max_tokens),
                    local_resource_ms=max(int(runtime_profile.timeout_seconds * 1000), 1),
                    max_latency_ms=max(int(runtime_profile.timeout_seconds * 1000), 1),
                )
    return {
        profile_id: replace(
            profile,
            model=transport_model_for_provider(profile.provider_kind, profile.routing_model or profile.model),
            routing_model=profile.routing_model or profile.model,
        )
        for profile_id, profile in profiles.items()
    }


def _local_gemma_profile_options(profile_id: str) -> dict[str, Any]:
    options = dict(local_runtime_profile(profile_id).options)
    options.pop("response_shape", None)
    return options


def _local_gemma_runtime_profile_id(profile: str | None) -> str | None:
    if not profile:
        return None
    normalized = _normal_profile_id(profile)
    prefix = "local-gemma-"
    if not normalized.startswith(prefix):
        return None
    profile_id = normalized.removeprefix(prefix).replace("-", "_")
    try:
        local_runtime_profile(profile_id)
    except ValueError:
        return None
    return profile_id


def _apply_local_runtime_request_metadata(kwargs: dict[str, Any], profile: str | None) -> None:
    profile_id = _local_gemma_runtime_profile_id(profile)
    if not profile_id:
        return
    runtime_profile = local_runtime_profile(profile_id)
    metadata = dict(kwargs.get("metadata") or {})
    metadata.update(
        {
            "runtime_profile": runtime_profile.id,
            "runtime_path": runtime_profile.runtime_path,
            "priority": runtime_profile.priority,
        }
    )
    kwargs["metadata"] = metadata
    extra_headers = dict(kwargs.get("extra_headers") or {})
    extra_headers.setdefault("X-Seraph-Runtime-Profile", runtime_profile.id)
    extra_headers.setdefault("X-Seraph-Runtime-Path", runtime_profile.runtime_path)
    extra_headers.setdefault("X-Seraph-Priority", runtime_profile.priority)
    extra_headers.setdefault("X-Seraph-Reasoning", runtime_profile.reasoning)
    kwargs["extra_headers"] = extra_headers


def _local_runtime_profile_max_tokens(profile: str | None) -> int | None:
    profile_id = _local_gemma_runtime_profile_id(profile)
    if not profile_id:
        return None
    runtime_profile = local_runtime_profile(profile_id)
    if runtime_profile.id == "chat_thinking":
        return int(settings.model_max_tokens)
    return int(runtime_profile.max_tokens)


def _effective_max_tokens_for_profile(max_tokens: int, profile: str | None) -> int:
    local_max_tokens = _local_runtime_profile_max_tokens(profile)
    if local_max_tokens is None:
        return max_tokens
    return min(max_tokens, max(local_max_tokens, 1))


def provider_profiles() -> dict[str, ProviderProfile]:
    profiles = _builtin_provider_profiles()
    profiles.update(_configured_provider_profiles())
    from src.model_fabric.configuration import effective_provider_profiles

    return effective_provider_profiles(profiles)


def _provider_profile(profile: str | None) -> ProviderProfile | None:
    if not profile:
        return None
    normalized = _normal_profile_id(profile)
    return provider_profiles().get(normalized)


def _is_local_profile(profile: str | None) -> bool:
    if profile == "local":
        return True
    provider_profile = _provider_profile(profile)
    return bool(
        provider_profile is not None
        and (
            provider_profile.provider_kind in {"local", "ollama"}
            or "local" in provider_profile.capabilities
        )
    )


def is_local_runtime_profile(profile: str | None) -> bool:
    """Return whether a resolved runtime profile stays on a local provider."""
    return _is_local_profile(profile)


def provider_profile_statuses() -> list[dict[str, Any]]:
    statuses: list[dict[str, Any]] = []
    for profile in sorted(provider_profiles().values(), key=lambda item: item.id):
        missing_secret = bool(
            profile.enabled
            and not profile.keyless
            and profile.secret_env
            and not profile.api_key
        )
        status = {
            "id": profile.id,
            "provider_kind": profile.provider_kind,
            "model": profile.routing_model or profile.model,
            "transport_model": profile.model,
            "api_base": _sanitized_api_base(profile.api_base),
            "enabled": profile.enabled,
            "keyless": profile.keyless,
            "env_secret": profile.secret_env,
            "secret_env": profile.secret_env,
            "secret_ref": profile.secret_env,
            "secret_configured": profile.keyless or bool(profile.api_key),
            "missing_secret": missing_secret,
            "options": _redact_for_status(profile.options or {}),
            "capabilities": list(profile.capabilities),
            "cost": profile.cost_tier,
            "cost_tier": profile.cost_tier,
            "latency": profile.latency_tier,
            "latency_tier": profile.latency_tier,
            "task": profile.task_class,
            "task_class": profile.task_class,
            "task_classes": list(profile.task_classes),
            "budget": profile.budget_class,
            "budget_class": profile.budget_class,
            "fallback": list(profile.fallback_models),
            "fallback_models": list(profile.fallback_models),
            "safety_notes": profile.safety_notes,
            "transport_adapter": profile.transport_adapter,
            "context_window_tokens": profile.context_window_tokens,
            "max_output_tokens": profile.max_output_tokens,
            "cost_microusd": profile.cost_microusd,
            "cost_source": profile.cost_source,
            "cost_source_updated_at": profile.cost_source_updated_at,
            "local_resource_ms": profile.local_resource_ms,
            "max_latency_ms": profile.max_latency_ms,
            "follow_redirects": profile.follow_redirects,
            "schema_version": profile.schema_version,
            "contract_hash": profile.contract_hash,
        }
        from src.model_fabric.selector import active_provider_exclusion_reason

        exclusion_reason = active_provider_exclusion_reason(profile)
        status["model_fabric_eligible"] = exclusion_reason is None
        status["model_fabric_exclusion_reason"] = exclusion_reason
        profile_id = _local_gemma_runtime_profile_id(profile.id)
        if profile_id:
            runtime_profile = local_runtime_profile(profile_id)
            safe_ctx = math.floor(
                max(int(settings.local_runtime_context_window_tokens), 1024)
                * min(max(float(settings.local_runtime_prompt_safety_ratio), 0.25), 1.0)
            )
            effective_max_tokens = _effective_max_tokens_for_profile(
                int(settings.model_max_tokens),
                profile.id,
            )
            status.update({
                "context_window_tokens": int(settings.local_runtime_context_window_tokens),
                "prompt_safety_ratio": float(settings.local_runtime_prompt_safety_ratio),
                "tool_reserve_tokens": int(settings.local_runtime_tool_reserve_tokens),
                "prompt_budget_tokens": max(
                    safe_ctx
                    - effective_max_tokens
                    - max(int(settings.local_runtime_tool_reserve_tokens), 0),
                    0,
                ),
                "runtime_path": runtime_profile.runtime_path,
                "runtime_priority": runtime_profile.priority,
            })
        statuses.append(status)
    return statuses


def has_local_model_profile() -> bool:
    """Return whether a local-model profile is configured."""
    return bool(settings.local_model.strip())


def local_runtime_paths() -> set[str]:
    """Return the configured runtime-path names that should prefer the local profile."""
    return {
        path.strip()
        for path in settings.local_runtime_paths.split(",")
        if path.strip()
    }


def _runtime_path_match_kind(pattern: str, runtime_path: str | None) -> str | None:
    """Return whether a config pattern matches the runtime path exactly or via glob."""
    if runtime_path is None:
        return None
    normalized_pattern = pattern.strip()
    if not normalized_pattern:
        return None
    if normalized_pattern == runtime_path:
        return "exact"
    if any(char in normalized_pattern for char in "*?[]") and fnmatchcase(runtime_path, normalized_pattern):
        return "pattern"
    return None


def _normalize_policy_tag(raw_tag: str) -> str:
    return raw_tag.strip().lower().replace("-", "_").replace(" ", "_")


def _parse_policy_tags(raw_value: str | None) -> list[str]:
    if not raw_value:
        return []
    tags: list[str] = []
    for raw_tag in raw_value.split("|"):
        normalized = _normalize_policy_tag(raw_tag)
        if normalized and normalized not in tags:
            tags.append(normalized)
    return tags


def _select_runtime_entry(raw_entries: str, *, runtime_path: str | None, separator: str) -> str | None:
    """Return the best matching config value for a runtime path.

    Exact path matches win over wildcard matches. If multiple wildcard entries
    match, the first configured wildcard wins.
    """
    wildcard_value: str | None = None
    for raw_entry in raw_entries.split(separator):
        entry = raw_entry.strip()
        if not entry or "=" not in entry:
            continue
        path, _, raw_value = entry.partition("=")
        match_kind = _runtime_path_match_kind(path, runtime_path)
        if match_kind == "exact":
            return raw_value.strip()
        if match_kind == "pattern" and wildcard_value is None:
            wildcard_value = raw_value.strip()
    return wildcard_value


def prefers_local_runtime_path(runtime_path: str | None) -> bool:
    """Return whether the runtime path should prefer the local profile."""
    return any(
        _runtime_path_match_kind(path, runtime_path)
        for path in local_runtime_paths()
    )


def _runtime_model_override(runtime_path: str | None) -> tuple[str | None, str] | None:
    """Return an optional runtime-path-specific profile/model override."""
    value = _select_runtime_entry(
        settings.runtime_model_overrides,
        runtime_path=runtime_path,
        separator=",",
    )
    if not value:
        return None
    if ":" in value:
        maybe_profile, model_id = value.split(":", 1)
        normalized_profile = _normal_profile_id(maybe_profile)
        normalized_model_id = model_id.strip()
        if _normalize_runtime_profile(normalized_profile) and normalized_model_id:
            return normalized_profile, normalized_model_id
    return None, value


def _normalize_runtime_profile(profile: str) -> str | None:
    normalized = _normal_profile_id(profile)
    if normalized in _BUILT_IN_RUNTIME_PROFILES:
        if normalized == "local" and not has_local_model_profile():
            return None
        return normalized
    provider_profile = _provider_profile(normalized)
    if provider_profile is None or not provider_profile.enabled:
        return None
    return normalized


def runtime_profile_preferences(runtime_path: str | None) -> list[str]:
    """Return the configured ordered profile preferences for a runtime path."""
    value = _select_runtime_entry(
        settings.runtime_profile_preferences,
        runtime_path=runtime_path,
        separator=";",
    )
    if not value:
        return []
    preferences: list[str] = []
    for raw_profile in value.split("|"):
        normalized = _normalize_runtime_profile(raw_profile)
        if normalized and normalized not in preferences:
            preferences.append(normalized)
    return preferences


def runtime_policy_intents(runtime_path: str | None) -> list[str]:
    """Return the configured ordered policy intents for a runtime path."""
    value = _select_runtime_entry(
        settings.runtime_policy_intents,
        runtime_path=runtime_path,
        separator=";",
    )
    return _parse_policy_tags(value)


def runtime_policy_requirements(runtime_path: str | None) -> list[str]:
    """Return hard required policy intents for a runtime path."""
    value = _select_runtime_entry(
        settings.runtime_policy_requirements,
        runtime_path=runtime_path,
        separator=";",
    )
    return _parse_policy_tags(value)


def runtime_policy_scores(runtime_path: str | None) -> dict[str, float]:
    """Return optional weighted policy scores for a runtime path."""
    value = _select_runtime_entry(
        settings.runtime_policy_scores,
        runtime_path=runtime_path,
        separator=";",
    )
    if not value:
        return {}

    scores: dict[str, float] = {}
    for raw_entry in value.split("|"):
        entry = raw_entry.strip()
        if not entry or ":" not in entry:
            continue
        raw_intent, _, raw_weight = entry.partition(":")
        intent = _normalize_policy_tag(raw_intent)
        if not intent:
            continue
        try:
            weight = float(raw_weight.strip())
        except ValueError:
            continue
        if not math.isfinite(weight):
            continue
        if weight <= 0:
            continue
        scores[intent] = weight
    return scores


def _normalize_guardrail_tier(raw_value: str | None) -> str | None:
    normalized = (raw_value or "").strip().lower()
    if normalized in _GUARDRAIL_TIERS:
        return normalized
    return None


def runtime_max_cost_tier(runtime_path: str | None) -> str | None:
    return _normalize_guardrail_tier(
        _select_runtime_entry(
            settings.runtime_max_cost_tier,
            runtime_path=runtime_path,
            separator=";",
        )
    )


def runtime_max_latency_tier(runtime_path: str | None) -> str | None:
    return _normalize_guardrail_tier(
        _select_runtime_entry(
            settings.runtime_max_latency_tier,
            runtime_path=runtime_path,
            separator=";",
        )
    )


def runtime_task_class(runtime_path: str | None) -> str | None:
    value = _select_runtime_entry(
        settings.runtime_task_class,
        runtime_path=runtime_path,
        separator=";",
    )
    normalized = _normalize_policy_tag(value or "")
    return normalized or None


def runtime_max_budget_class(runtime_path: str | None) -> str | None:
    return _normalize_guardrail_tier(
        _select_runtime_entry(
            settings.runtime_max_budget_class,
            runtime_path=runtime_path,
            separator=";",
        )
    )


def provider_capabilities(
    model_id: str | None,
    *,
    profile: str | None = None,
) -> list[str]:
    """Return the declared capability tags for a provider target."""
    provider_profile = _provider_profile(profile)
    if provider_profile is not None:
        capabilities = list(provider_profile.capabilities)
        if provider_profile.provider_kind == "ollama" and "local" not in capabilities:
            capabilities.append("local")
        return capabilities
    capabilities = _parse_policy_tags(
        _select_runtime_entry(
            settings.provider_capability_overrides,
            runtime_path=model_id,
            separator=";",
        )
    )
    if profile == "local" and "local" not in capabilities:
        capabilities.append("local")
    return capabilities


def provider_cost_tier(
    model_id: str | None,
    *,
    profile: str | None = None,
) -> str | None:
    provider_profile = _provider_profile(profile)
    if provider_profile is not None and provider_profile.cost_tier:
        return provider_profile.cost_tier
    return _normalize_guardrail_tier(
        _select_runtime_entry(
            settings.provider_cost_tiers,
            runtime_path=model_id,
            separator=";",
        )
    )


def provider_latency_tier(
    model_id: str | None,
    *,
    profile: str | None = None,
) -> str | None:
    provider_profile = _provider_profile(profile)
    if provider_profile is not None and provider_profile.latency_tier:
        return provider_profile.latency_tier
    return _normalize_guardrail_tier(
        _select_runtime_entry(
            settings.provider_latency_tiers,
            runtime_path=model_id,
            separator=";",
        )
    )


def provider_task_class(
    model_id: str | None,
    *,
    profile: str | None = None,
) -> str | None:
    provider_profile = _provider_profile(profile)
    if provider_profile is not None and provider_profile.task_class:
        return provider_profile.task_class
    value = _select_runtime_entry(
        settings.provider_task_classes,
        runtime_path=model_id,
        separator=";",
    )
    normalized = _normalize_policy_tag(value or "")
    return normalized or None


def provider_budget_class(
    model_id: str | None,
    *,
    profile: str | None = None,
) -> str | None:
    provider_profile = _provider_profile(profile)
    if provider_profile is not None and provider_profile.budget_class:
        return provider_profile.budget_class
    return _normalize_guardrail_tier(
        _select_runtime_entry(
            settings.provider_budget_classes,
            runtime_path=model_id,
            separator=";",
        )
    )


def runtime_profile_candidates(
    *,
    runtime_path: str | None = None,
    profile: str | None = None,
) -> list[str]:
    """Return the ordered runtime profiles to try for an implicit runtime path."""
    from src.model_fabric.caller_context import is_canonical_inference_route
    from src.model_fabric.configuration import openrouter_profile_id_for_runtime_path
    if runtime_path and is_canonical_inference_route(runtime_path):
        canonical_profile = openrouter_profile_id_for_runtime_path(runtime_path)
        if canonical_profile != "openrouter":
            return [canonical_profile]
    if profile:
        normalized_profile = _normalize_runtime_profile(profile)
        from src.model_fabric.caller_context import is_canonical_inference_route

        if runtime_path and is_canonical_inference_route(runtime_path) and normalized_profile == "default":
            return ["openrouter"]
        return [normalized_profile] if normalized_profile else ["default"]

    # Canonical production routes have a fixed provider boundary.  Persisted
    # local preferences and model overrides are historical data for those
    # routes and must never select a disabled local/GPU path.  Keep the broad
    # resolver below available for readback and transitional helper callers;
    # their actual transport still requires a canonical context and the active
    # selector rejects non-OpenRouter candidates at that boundary.
    from src.model_fabric.caller_context import is_canonical_inference_route

    if runtime_path and is_canonical_inference_route(runtime_path):
        return ["openrouter"]

    candidates: list[str] = []
    override = _runtime_model_override(runtime_path)
    override_profile = override[0] if override else None
    configured_preferences = runtime_profile_preferences(runtime_path)
    ordered_preferences = configured_preferences
    policy_intents = runtime_policy_intents(runtime_path)

    if override_profile:
        if override_profile in configured_preferences:
            ordered_preferences = [
                override_profile,
                *[candidate for candidate in configured_preferences if candidate != override_profile],
            ]
        elif configured_preferences:
            ordered_preferences = [override_profile, *configured_preferences]
        else:
            ordered_preferences = [override_profile]

    for candidate in ordered_preferences:
        normalized = _normalize_runtime_profile(candidate)
        if normalized and normalized not in candidates:
            candidates.append(normalized)

    if not candidates:
        if (
            not override_profile
            and not configured_preferences
            and "local_first" in policy_intents
            and has_local_model_profile()
        ):
            candidates.extend(["local", "default"])
        elif prefers_local_runtime_path(runtime_path) and has_local_model_profile():
            candidates.append("local")
        else:
            candidates.append("default")

    return candidates


def resolve_runtime_profile(
    *,
    runtime_path: str | None = None,
    profile: str | None = None,
) -> str:
    """Resolve the runtime profile name for the current call."""
    return runtime_profile_candidates(runtime_path=runtime_path, profile=profile)[0]


def _resolved_primary_model_id(
    *,
    runtime_path: str | None = None,
    profile: str = "default",
) -> str:
    if runtime_path:
        from src.model_fabric.caller_context import is_canonical_inference_route

        # Persisted path overrides belong to the historical provider matrix.
        # Canonical routes are bound to their governed OpenRouter profile so
        # status, transport, and receipts cannot disagree about the model.
        if is_canonical_inference_route(runtime_path):
            return _profile_model_id(profile)
    override = _runtime_model_override(runtime_path)
    if override:
        override_profile, override_model_id = override
        if override_profile is None or override_profile == profile:
            return override_model_id
    return _profile_model_id(profile)


def effective_runtime_model_id(*, runtime_path: str, profile: str | None = None) -> str:
    """Return the effective primary model after profile and path overrides."""
    resolved_profile = resolve_runtime_profile(runtime_path=runtime_path, profile=profile)
    return _resolved_primary_model_id(runtime_path=runtime_path, profile=resolved_profile)


def reject_removed_external_agent_route(*, runtime_path: str, profile: str | None = None) -> str:
    """Fail closed when an effective runtime route selects a removed agent CLI."""
    model_id = effective_runtime_model_id(runtime_path=runtime_path, profile=profile)
    reject_legacy_external_agent_model(model_id)
    return model_id


def _profile_model_id(profile: str) -> str:
    if profile == "local" and has_local_model_profile():
        return settings.local_model
    provider_profile = _provider_profile(profile)
    if provider_profile is not None:
        return provider_profile.routing_model or provider_profile.model
    if profile in {"openrouter.text", "openrouter.vision", "openrouter.embedding", "openrouter.audio"}:
        return ""
    return settings.default_model


def _profile_api_key(profile: str) -> str:
    if profile == "local" and has_local_model_profile():
        return settings.local_llm_api_key or _primary_api_key()
    provider_profile = _provider_profile(profile)
    if provider_profile is not None:
        if not provider_profile.enabled:
            raise ProviderProfileConfigurationError(f"Provider profile '{provider_profile.id}' is disabled")
        if provider_profile.keyless:
            return ""
        api_key = provider_profile.api_key
        if not api_key:
            if not provider_profile.secret_env:
                raise ProviderProfileConfigurationError(
                    f"Provider profile '{provider_profile.id}' is missing required env_secret configuration"
                )
            raise ProviderProfileConfigurationError(
                f"Provider profile '{provider_profile.id}' is missing required credential env {provider_profile.secret_env}"
            )
        return api_key
    return _primary_api_key()


def _profile_api_base(profile: str) -> str:
    if profile == "local" and has_local_model_profile():
        return _sanitized_api_base(settings.local_llm_api_base or settings.llm_api_base)
    provider_profile = _provider_profile(profile)
    if provider_profile is not None:
        return _sanitized_api_base(provider_profile.api_base)
    return _sanitized_api_base(settings.llm_api_base)


def _profile_options(profile: str) -> dict[str, Any]:
    provider_profile = _provider_profile(profile)
    if provider_profile is None:
        return {}
    return dict(provider_profile.options or {})


def _openrouter_runtime_controls(profile: str | None) -> dict[str, Any]:
    """Return private, persisted controls for the active OpenRouter profile."""
    provider_profile = _provider_profile(profile)
    if provider_profile is None or provider_profile.provider_kind != "openrouter":
        return {}
    options = provider_profile.options or {}
    controls = options.get("_seraph_openrouter")
    return dict(controls) if isinstance(controls, dict) else {}


def _apply_openrouter_runtime_controls(
    kwargs: dict[str, Any],
    *,
    profile: str | None,
    requested_max_tokens: int,
) -> dict[str, Any]:
    """Make setup values actual request authority, with caller limits narrowing."""
    controls = _openrouter_runtime_controls(profile)
    if not controls:
        return kwargs
    effective_model = str(_profile_model_id(str(profile)) or "")
    if "model" in kwargs:
        kwargs["model"] = effective_model
    else:
        kwargs["model_id"] = effective_model
    kwargs["temperature"] = float(controls["temperature"])
    kwargs["max_tokens"] = min(
        int(requested_max_tokens),
        int(controls["output_limit"]),
    )
    kwargs["timeout"] = float(controls["timeout_seconds"])
    return kwargs


def fallback_model_ids(*, runtime_path: str | None = None) -> list[str]:
    """Return the ordered list of configured fallback model ids."""
    runtime_override_ids: list[str] = []
    value = _select_runtime_entry(
        settings.runtime_fallback_overrides,
        runtime_path=runtime_path,
        separator=";",
    )
    if value:
        for model_id in value.split("|"):
            normalized = model_id.strip()
            if normalized and normalized not in runtime_override_ids:
                runtime_override_ids.append(normalized)
    if runtime_override_ids:
        return runtime_override_ids

    fallback_ids: list[str] = []
    for raw_value in (settings.fallback_model, settings.fallback_models):
        for model_id in raw_value.split(","):
            normalized = model_id.strip()
            if normalized and normalized not in fallback_ids:
                fallback_ids.append(normalized)
    return fallback_ids


def _profile_fallback_targets(profile: str | None) -> list[dict[str, Any]]:
    provider_profile = _provider_profile(profile)
    if provider_profile is None:
        return []
    targets: list[dict[str, Any]] = []
    for fallback_entry in provider_profile.fallback_models:
        fallback_profile = _provider_profile(fallback_entry)
        if fallback_profile is None:
            logger.warning(
                "Skipping raw model fallback '%s' for profile '%s'; "
                "governed profile fallbacks must reference a profile id",
                fallback_entry,
                provider_profile.id,
            )
            continue
        try:
            fallback_api_key = _profile_api_key(fallback_profile.id)
        except ProviderProfileConfigurationError:
            logger.warning(
                "Skipping unusable provider profile fallback '%s' for profile '%s'",
                fallback_profile.id,
                provider_profile.id,
            )
            continue
        targets.append(
            {
                "model_id": fallback_profile.routing_model or fallback_profile.model,
                "api_base": _profile_api_base(fallback_profile.id),
                "api_key": fallback_api_key,
                "profile": fallback_profile.id,
                "source": "profile_fallback_chain",
                "options": _profile_options(fallback_profile.id),
            }
        )
    return targets


def build_model_kwargs(
    *,
    temperature: float,
    max_tokens: int,
    model_id: str | None = None,
    runtime_path: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Build LiteLLMModel kwargs from the shared runtime settings."""
    resolved_profile = resolve_runtime_profile(runtime_path=runtime_path, profile=profile)
    resolved_model_id = (
        _profile_model_id(resolved_profile)
        if profile is not None
        else _resolved_primary_model_id(
            runtime_path=runtime_path,
            profile=resolved_profile,
        )
    )
    effective_max_tokens = _effective_max_tokens_for_profile(max_tokens, resolved_profile)
    kwargs: dict[str, Any] = {
        "model_id": model_id or resolved_model_id,
        "temperature": temperature,
        "max_tokens": effective_max_tokens,
        "runtime_profile": resolved_profile,
        "runtime_path": runtime_path,
    }
    kwargs.update(_transport_options(_profile_options(resolved_profile)))
    _apply_openrouter_runtime_controls(
        kwargs,
        profile=resolved_profile,
        requested_max_tokens=max_tokens,
    )
    _apply_local_runtime_request_metadata(kwargs, resolved_profile)
    api_key = _profile_api_key(resolved_profile)
    if api_key:
        kwargs["api_key"] = api_key
    api_base = _profile_api_base(resolved_profile)
    if api_base:
        kwargs["api_base"] = api_base
    return kwargs


def build_completion_kwargs(
    *,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    model_id: str | None = None,
    use_fallback: bool = False,
    fallback_model_id: str | None = None,
    fallback_api_key: str | None = None,
    fallback_api_base: str | None = None,
    fallback_profile: str | None = None,
    fallback_options: dict[str, Any] | None = None,
    runtime_path: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Build litellm.completion kwargs for either the primary or fallback path."""
    if use_fallback:
        fallback_model = fallback_model_id or next(iter(fallback_model_ids(runtime_path=runtime_path)), "")
        if not fallback_model:
            raise ValueError("Fallback model is not configured")
        kwargs: dict[str, Any] = {
            "model": model_id or fallback_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": _effective_max_tokens_for_profile(max_tokens, fallback_profile),
        }
        kwargs.update(_transport_options(fallback_options or {}))
        api_key = (
            fallback_api_key
            if fallback_api_key is not None
            else settings.fallback_llm_api_key or _primary_api_key()
        )
        api_base = (
            fallback_api_base
            if fallback_api_base is not None
            else settings.fallback_llm_api_base or settings.llm_api_base
        )
    else:
        resolved_profile = resolve_runtime_profile(runtime_path=runtime_path, profile=profile)
        resolved_model_id = (
            _profile_model_id(resolved_profile)
            if profile is not None
            else _resolved_primary_model_id(
                runtime_path=runtime_path,
                profile=resolved_profile,
            )
        )
        kwargs = {
            "model": model_id or resolved_model_id,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": _effective_max_tokens_for_profile(max_tokens, resolved_profile),
        }
        kwargs.update(_transport_options(_profile_options(resolved_profile)))
        _apply_openrouter_runtime_controls(
            kwargs,
            profile=resolved_profile,
            requested_max_tokens=max_tokens,
        )
        _apply_local_runtime_request_metadata(kwargs, resolved_profile)
        api_key = _profile_api_key(resolved_profile)
        api_base = _profile_api_base(resolved_profile)

    if api_key:
        kwargs["api_key"] = api_key
    if api_base:
        kwargs["api_base"] = api_base
    return kwargs


def _message_value(message: Any, key: str, default: Any = None) -> Any:
    if isinstance(message, dict):
        return message.get(key, default)
    return getattr(message, key, default)


def _openai_message_payload(message: Any) -> dict[str, Any]:
    if isinstance(message, dict):
        return dict(message)
    result = {
        "role": str(_message_value(message, "role", "user")),
        "content": _message_value(message, "content", ""),
    }
    tool_calls = _message_value(message, "tool_calls")
    if tool_calls is not None:
        result["tool_calls"] = tool_calls
    return result


_SMOLAGENTS_MEMORY_ROLES = frozenset({MessageRole.TOOL_CALL.value, MessageRole.TOOL_RESPONSE.value})


def _role_value(message: Any) -> str:
    role = _message_value(message, "role", "")
    return str(getattr(role, "value", role))


def _is_agent_memory(messages: list[Any]) -> bool:
    """smolagents agent memory: ``ChatMessage`` objects or smolagents-only roles."""
    return any(
        isinstance(message, ChatMessage) or _role_value(message) in _SMOLAGENTS_MEMORY_ROLES
        for message in messages
    )


def _provider_chat_messages(
    messages: list[Any],
    *,
    role_conversions: dict[str, str] | None,
    flatten_messages_as_text: bool,
) -> list[dict[str, Any]]:
    """Agent memory exactly as smolagents' ``LiteLLMModel`` would send it.

    Agent memory uses smolagents roles (``tool-call``, ``tool-response``) that
    no OpenAI-compatible provider accepts; ``LiteLLMModel`` maps them to
    ``assistant``/``user`` and merges consecutive turns of one role. The
    governed transport sends the result with plain string roles (#1107).
    Plain string content is wrapped as one text part first, because the
    smolagents cleaner assumes part lists.
    """
    parts = []
    for message in messages:
        content = _message_value(message, "content")
        if isinstance(content, str):
            message = {"role": _role_value(message), "content": [{"type": "text", "text": content}]}
        parts.append(message)
    cleaned = get_clean_message_list(
        parts,
        role_conversions=role_conversions or tool_role_conversions,
        convert_images_to_image_urls=True,
        flatten_messages_as_text=flatten_messages_as_text,
    )
    return [{**message, "role": str(getattr(message["role"], "value", message["role"]))} for message in cleaned]


def _transport_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _transport_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_transport_json_value(item) for item in value]
    if isinstance(value, Tool) or _is_managed_agent(value):
        # The tool-calling schema actually sent to the provider (a managed specialist
        # is offered as a tool, #1020). ``Tool.to_dict`` is smolagents' save-to-source
        # export: it refuses Seraph's wrapper tools, which failed every canonical
        # agent turn that offered tools (#1107).
        return get_tool_json_schema(value)
    for method_name in ("model_dump", "to_dict", "dict"):
        method = getattr(value, method_name, None)
        if callable(method):
            return _transport_json_value(method())
    return str(value)


_TRANSPORT_RESERVED_KWARGS = frozenset(
    {
        "model",
        "model_id",
        "messages",
        "api_key",
        "api_base",
        "temperature",
        "max_tokens",
        "stream",
        "timeout",
    }
)


def _transport_options(kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in kwargs.items()
        if key not in _TRANSPORT_RESERVED_KWARGS and not str(key).startswith("_seraph_")
    }


def _target_transport_model(target: dict[str, Any]) -> str:
    profile_id = str(target.get("profile") or "")
    resolved_id = "local-ollama" if profile_id == "local" else profile_id
    profile = _provider_profile(resolved_id)
    if profile is not None:
        return profile.model
    api_base = str(target.get("api_base") or "").lower()
    provider_kind = (
        "openrouter"
        if "openrouter.ai" in api_base
        else "openai"
        if "api.openai.com" in api_base
        else "local"
        if _strict_local_endpoint(api_base)
        else "openai_compatible"
    )
    return transport_model_for_provider(provider_kind, str(target.get("model_id") or ""))


def _governed_openai_chat_completion(
    *,
    decision: Any,
    context: Any,
    body: dict[str, Any],
    api_key: str | None,
) -> tuple[SimpleNamespace, dict[str, Any]]:
    """Send the exact body with redirects disabled and a transport-native deadline.

    HTTPX owns cancellation at the socket/request boundary; this synchronous path
    does not create or claim cancellation of a detached worker thread.
    """
    import httpx

    assert_runtime_not_revoked()
    if decision is None or not decision.allowed or decision.selected is None:
        raise NoCompliantModelRouteError()
    candidate = decision.selected
    if candidate.adapter != "openai_compatible_chat":
        raise ProviderProfileConfigurationError("unsupported governed chat adapter")
    remaining = float(context.deadline_at) - time.time()
    if remaining <= 0:
        raise TimeoutError("model_fabric_deadline_exceeded")
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    from src.model_fabric.accounting import assert_current_inference_policy, capture_response_usage
    from src.model_fabric.retirement import assert_openrouter_contact_allowed
    assert_openrouter_contact_allowed(provider_kind=candidate.profile.provider_kind, api_base=candidate.endpoint)
    assert_current_inference_policy()
    with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(remaining)) as client:
        response = client.post(candidate.endpoint, headers=headers, json=body)
    # A synchronous provider call cannot be force-killed from the event loop;
    # discard its result if the operator was revoked while it was in flight.
    capture_response_usage(response)
    assert_runtime_not_revoked()
    assert_current_inference_policy()
    if 300 <= response.status_code < 400:
        raise RuntimeError("model_fabric_redirect_denied")
    response.raise_for_status()
    payload = response.json()
    try:
        raw_message = payload["choices"][0]["message"]
        if not isinstance(raw_message, dict):
            raise TypeError("assistant message is not an object")
        message_payload = dict(raw_message)
        message_payload.setdefault("role", "assistant")
        if message_payload.get("content") is None and not message_payload.get("tool_calls"):
            raise ValueError("assistant message has neither content nor tool calls")
        message = ChatMessage.from_dict(message_payload, raw=payload)
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise RuntimeError("model_fabric_invalid_response") from error
    return SimpleNamespace(choices=[SimpleNamespace(message=message)]), payload


async def _governed_bounded_chat_transfer(
    *, decision: Any, context: Any, body: dict[str, Any], api_key: str | None, envelope: str,
) -> dict[str, Any]:
    """One governed POST with an absolute deadline and fixed raw-byte envelope.

    Model output is nonstreaming JSON; only its HTTP transfer is streamed. No
    SDK, candidate loop, fallback, redirect or retry occurs in this helper.
    """
    # #1179 retired voice input, and with it the "audio" transfer envelope.
    if envelope != "research":
        raise ValueError("governed_envelope_invalid")
    response_limit = 64 * 1024
    import httpx
    from src.model_fabric.accounting import assert_current_inference_policy, capture_response_usage

    assert_runtime_not_revoked()
    if decision is None or not decision.allowed or decision.selected is None:
        raise NoCompliantModelRouteError()
    candidate = decision.selected
    if candidate.adapter != "openai_compatible_chat" or context.fallback_allowed:
        raise ProviderProfileConfigurationError("bounded transfer requires one governed chat target")
    remaining = float(context.deadline_at) - get_clock().time()
    if remaining <= 0:
        raise TimeoutError("model_fabric_deadline_exceeded")
    headers = {"content-type": "application/json", "accept-encoding": "identity"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    from src.model_fabric.retirement import assert_openrouter_contact_allowed
    assert_openrouter_contact_allowed(provider_kind=candidate.profile.provider_kind, api_base=candidate.endpoint)
    assert_current_inference_policy()
    # Final policy work consumes the original deadline; it never grants a
    # fresh relative timeout before the provider transfer begins.
    remaining = float(context.deadline_at) - get_clock().time()
    if remaining <= 0:
        raise TimeoutError("model_fabric_deadline_exceeded")
    async with get_clock().timeout(remaining):
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False,
                timeout=httpx.Timeout(remaining)) as client:
            async with client.stream("POST", candidate.endpoint, headers=headers, json=body) as incoming:
                if incoming.headers.get("content-encoding", "identity").lower() != "identity":
                    raise RuntimeError(f"{envelope}_response_encoding_denied")
                declared = incoming.headers.get("content-length")
                length = None
                if declared is not None:
                    try:
                        length = int(declared)
                    except ValueError as error:
                        raise RuntimeError(f"{envelope}_response_length_invalid") from error
                    if not 0 <= length <= response_limit:
                        raise RuntimeError(f"{envelope}_response_envelope_exceeded")
                content = bytearray()
                # Closed on every exit (the bound raises mid-stream), not by the collector.
                async with closing_body(incoming.aiter_raw(chunk_size=8192)) as chunks:
                    async for chunk in chunks:
                        if len(content) + len(chunk) > response_limit:
                            raise RuntimeError(f"{envelope}_response_envelope_exceeded")
                        content.extend(chunk)
                if length is not None and len(content) != length:
                    raise RuntimeError(f"{envelope}_response_truncated")
                response = httpx.Response(incoming.status_code, headers=incoming.headers,
                    content=bytes(content), request=incoming.request)
    if envelope == "research":
        capture_response_usage(response)
    assert_runtime_not_revoked()
    assert_current_inference_policy()
    if 300 <= response.status_code < 400:
        raise RuntimeError("model_fabric_redirect_denied")
    response.raise_for_status()
    return response.json()


async def _governed_research_chat_completion(*, decision, context, body, api_key):
    payload = await _governed_bounded_chat_transfer(decision=decision, context=context,
        body=body, api_key=api_key, envelope="research")
    try:
        raw_message = payload["choices"][0]["message"]
        if not isinstance(raw_message, dict) or not isinstance(raw_message.get("content"), str) or raw_message.get("tool_calls"):
            raise ValueError("research requires literal assistant content")
        if len(raw_message["content"].encode("utf-8")) > 16 * 1024:
            raise ValueError("research child output exceeds its finite allowance")
        message = ChatMessage.from_dict({**raw_message, "role": "assistant"}, raw=payload)
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise RuntimeError("model_fabric_invalid_research_response") from error
    return SimpleNamespace(choices=[SimpleNamespace(message=message)]), payload


def _token_usage_from_payload(payload: object) -> Any:
    from src.model_fabric import TokenUsage

    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return TokenUsage()
    def token(name: str, alternate: str) -> int | None:
        value = usage.get(name, usage.get(alternate))
        return value if isinstance(value, int) and value >= 0 else None
    return TokenUsage(
        input_tokens=token("prompt_tokens", "input_tokens"),
        output_tokens=token("completion_tokens", "output_tokens"),
        total_tokens=token("total_tokens", "total_tokens"),
    )


def _trim_after_stop_sequences(content: str, stop_sequences: list[str] | None) -> str:
    if not stop_sequences:
        return content
    earliest_stop = len(content)
    for stop_sequence in stop_sequences:
        if not stop_sequence:
            continue
        stop_index = content.find(stop_sequence)
        if stop_index >= 0:
            earliest_stop = min(earliest_stop, stop_index)
    return content[:earliest_stop]


def _governed_agent_chat_message(
    response: SimpleNamespace,
    *,
    raw: Any,
    stop_sequences: list[str] | None,
) -> ChatMessage:
    """Preserve governed assistant tool calls while applying local stop trimming."""
    message = response.choices[0].message
    if not isinstance(message, ChatMessage):
        raw_role = getattr(message, "role", "assistant")
        if isinstance(raw_role, MessageRole):
            raw_role = raw_role.value
        if not isinstance(raw_role, str):
            raw_role = "assistant"
        message_payload = {
            "role": raw_role,
            "content": getattr(message, "content", None),
        }
        tool_calls = getattr(message, "tool_calls", None)
        if isinstance(tool_calls, list):
            message_payload["tool_calls"] = tool_calls
        try:
            message = ChatMessage.from_dict(message_payload, raw=raw)
        except (TypeError, ValueError) as error:
            raise RuntimeError("model_fabric_invalid_response") from error
    content = message.content
    if isinstance(content, str):
        content = _trim_after_stop_sequences(content, stop_sequences)
    return replace(message, content=content, raw=raw)


def has_fallback_model(*, runtime_path: str | None = None) -> bool:
    """Return whether a fallback completion target is configured."""
    return bool(fallback_model_ids(runtime_path=runtime_path))


def _fallback_api_key(primary_api_key: str | None, *, primary_profile: str = "default") -> str:
    if settings.fallback_llm_api_key:
        return settings.fallback_llm_api_key
    if _is_local_profile(primary_profile):
        return _primary_api_key()
    return primary_api_key or _primary_api_key()


def _fallback_api_base(primary_api_base: str | None, *, primary_profile: str = "default") -> str:
    if settings.fallback_llm_api_base:
        return settings.fallback_llm_api_base
    if _is_local_profile(primary_profile):
        return settings.llm_api_base
    return primary_api_base or settings.llm_api_base


def _safe_model_name(kwargs: dict[str, Any]) -> str:
    return str(kwargs.get("model", "unknown"))


def _target_key(*, model_id: str, api_base: str | None, api_key: str | None) -> tuple[str, str | None, str | None]:
    return (model_id, api_base or None, _api_key_fingerprint(api_key))


def _safe_route_key(*, model_id: str, api_base: str | None, api_key: str | None) -> str:
    target_key = _target_key(model_id=model_id, api_base=api_base, api_key=api_key)
    digest = hashlib.sha256(repr(target_key).encode("utf-8")).hexdigest()[:16]
    return f"llm-target:{digest}"


def _fallback_targets(
    *,
    primary_model_id: str,
    primary_api_base: str | None,
    primary_api_key: str | None,
    primary_profile: str = "default",
    runtime_path: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    seen_targets = {
        _target_key(
            model_id=primary_model_id,
            api_base=primary_api_base,
            api_key=primary_api_key,
        ),
    }
    targets: list[dict[str, Any]] = []

    for candidate_profile in runtime_profile_candidates(
        runtime_path=runtime_path,
        profile=profile,
    )[1:]:
        try:
            candidate_api_key = _profile_api_key(candidate_profile)
        except ProviderProfileConfigurationError:
            logger.warning(
                "Skipping unusable alternate provider profile '%s'",
                candidate_profile,
            )
            continue
        candidate_api_base = _profile_api_base(candidate_profile)
        candidate_model_id = _resolved_primary_model_id(
            runtime_path=runtime_path,
            profile=candidate_profile,
        )
        target_key = _target_key(
            model_id=candidate_model_id,
            api_base=candidate_api_base,
            api_key=candidate_api_key,
        )
        if target_key in seen_targets:
            continue
        seen_targets.add(target_key)
        targets.append(
            {
                "model_id": candidate_model_id,
                "api_base": candidate_api_base,
                "api_key": candidate_api_key,
                "profile": candidate_profile,
                "source": "alternate_profile",
                "options": _profile_options(candidate_profile),
            }
        )

    for target in _profile_fallback_targets(primary_profile):
        target_key = _target_key(
            model_id=str(target["model_id"]),
            api_base=target.get("api_base"),
            api_key=target.get("api_key"),
        )
        if target_key in seen_targets:
            continue
        seen_targets.add(target_key)
        targets.append(target)

    fallback_api_key = _fallback_api_key(primary_api_key, primary_profile=primary_profile)
    fallback_api_base = _fallback_api_base(primary_api_base, primary_profile=primary_profile)
    for fallback_model_id in fallback_model_ids(runtime_path=runtime_path):
        target_key = _target_key(
            model_id=fallback_model_id,
            api_base=fallback_api_base,
            api_key=fallback_api_key,
        )
        if target_key in seen_targets:
            continue
        seen_targets.add(target_key)
        targets.append(
            {
                "model_id": fallback_model_id,
                "api_base": fallback_api_base,
                "api_key": fallback_api_key,
                "profile": None,
                "source": "fallback_chain",
                "options": {},
            }
        )
    return _order_targets_by_policy(targets, runtime_path=runtime_path)


def _target_uses_local_runtime_profile(target: dict[str, Any]) -> bool:
    profile = target.get("profile")
    if not profile:
        return False
    profile_id = _normal_profile_id(str(profile))
    if profile_id == "local":
        return True
    resolved = _provider_profile(profile_id)
    if resolved is None:
        return False
    if resolved.provider_kind in {"local", "ollama"}:
        return True
    builtin = _builtin_provider_profiles().get(profile_id)
    return bool(
        profile_id.startswith("local-gemma-")
        and builtin is not None
        and resolved == builtin
    )


_STRICT_LOCAL_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def _strict_local_endpoint(api_base: object) -> bool:
    """Return whether an inference endpoint is a literal local/private target."""
    parsed = urlparse(str(api_base or ""))
    hostname = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in {"http", "https"} or not hostname:
        return False
    if hostname == "localhost":
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    if address.is_unspecified:
        return False
    return (
        address.is_loopback
        or address.is_link_local
        or any(address in network for network in _STRICT_LOCAL_PRIVATE_NETWORKS)
    )


def _strict_local_target_destination_class(target: dict[str, Any]) -> DestinationClass:
    if _target_uses_local_runtime_profile(target) and _strict_local_endpoint(target.get("api_base")):
        return DestinationClass.TRUSTED_LAN_RUNTIME
    return DestinationClass.REMOTE_PROVIDER


def _strict_local_inference_decision(
    target: dict[str, Any],
    *,
    messages: list[dict[str, Any]],
    runtime_path: str,
) -> TrustDecision:
    """Evaluate one candidate for a caller that declared a strict-local boundary."""
    data_digest = hashlib.sha256(
        json.dumps(messages, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    destination_identity = hashlib.sha256(
        json.dumps(
            {
                "profile": str(target.get("profile") or ""),
                "model_id": str(target.get("model_id") or ""),
                "api_base": str(target.get("api_base") or ""),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    destination = TrustDestination(
        destination_id=f"model:{destination_identity}",
        destination_class=_strict_local_target_destination_class(target),
        endpoint=str(target.get("api_base") or ""),
    )
    request = strict_local_inference_request(
        principal_id=f"seraph-runtime:{runtime_path}",
        capability_id=f"llm:{runtime_path}",
        data_digest=data_digest,
        destination=destination,
        source_id=runtime_path,
    )
    return evaluate_trust(request)


def _target_cooldown_seconds() -> int:
    return max(0, settings.llm_target_cooldown_seconds)


def _reset_target_health() -> None:
    with _target_health_lock:
        _unhealthy_targets.clear()
    with _target_feedback_lock:
        _target_feedback.clear()


def _target_feedback_entry(
    *,
    model_id: str,
    api_base: str | None,
    api_key: str | None,
) -> _TargetFeedback:
    target_key = _target_key(model_id=model_id, api_base=api_base, api_key=api_key)
    with _target_feedback_lock:
        entry = _target_feedback.get(target_key)
        if entry is None:
            entry = _TargetFeedback()
            _target_feedback[target_key] = entry
        return entry


def _classify_runtime_failure(error: Exception) -> str:
    message = str(error).lower()
    if any(token in message for token in ("401", "403", "auth", "unauthorized", "forbidden", "invalid api key")):
        return "auth"
    if any(token in message for token in ("429", "rate limit", "too many requests")):
        return "rate_limited"
    if any(token in message for token in ("timeout", "timed out")):
        return "timeout"
    if any(token in message for token in ("503", "unavailable", "connection refused", "connection reset", "down")):
        return "unavailable"
    if any(token in message for token in ("500", "502", "504", "server error")):
        return "server_error"
    if any(token in message for token in ("context length", "invalid", "bad request")):
        return "validation"
    return "unknown"


def _feedback_snapshot(
    *,
    model_id: str,
    api_base: str | None,
    api_key: str | None,
) -> dict[str, Any]:
    target_key = _target_key(model_id=model_id, api_base=api_base, api_key=api_key)
    now = monotonic()
    cooldown_remaining_seconds = 0.0
    with _target_health_lock:
        unhealthy_until = _unhealthy_targets.get(target_key)
        if unhealthy_until is not None:
            cooldown_remaining_seconds = max(0.0, unhealthy_until - now)
    with _target_feedback_lock:
        entry = _target_feedback.get(target_key)
        if entry is None:
            return {
                "success_count": 0,
                "failure_count": 0,
                "consecutive_failures": 0,
                "recent_success_count": 0,
                "recent_failure_count": 0,
                "last_failure_kind": None,
                "last_error": None,
                "cooldown_remaining_seconds": 0.0,
                "failure_risk_score": 0.0,
                "production_readiness": "ready",
                "feedback_state": "clear",
            }
        recent_failure_count = entry.recent_failure_count
        recent_success_count = entry.recent_success_count
        effective_consecutive_failures = entry.consecutive_failures
        effective_last_failure_kind = entry.last_failure_kind
        effective_last_error = entry.last_error
        if entry.last_failure_at is not None and now - entry.last_failure_at > _RECENT_FEEDBACK_WINDOW_SECONDS:
            recent_failure_count = 0
            effective_consecutive_failures = 0
            effective_last_failure_kind = None
            effective_last_error = None
        if entry.last_success_at is not None and now - entry.last_success_at > _RECENT_FEEDBACK_WINDOW_SECONDS:
            recent_success_count = 0
        failure_kind_score = _FAILURE_KIND_SCORES.get(effective_last_failure_kind or "", 0.0)
        failure_risk_score = max(
            0.0,
            failure_kind_score
            + (float(effective_consecutive_failures) * 1.5)
            + (float(recent_failure_count) * 0.75)
            + (1.0 if cooldown_remaining_seconds > 0 else 0.0)
            - min(float(recent_success_count) * 0.5, 1.5),
        )
        feedback_state = "clear"
        production_readiness = "ready"
        if cooldown_remaining_seconds > 0:
            feedback_state = "cooldown"
            production_readiness = "degraded"
        elif effective_consecutive_failures >= 2 or recent_failure_count >= 2:
            feedback_state = "unstable"
            production_readiness = "degraded"
        elif recent_failure_count > 0:
            feedback_state = "recovering"
            production_readiness = "guarded"
        elif recent_success_count > 0:
            feedback_state = "stable"
        return {
            "success_count": entry.success_count,
            "failure_count": entry.failure_count,
            "consecutive_failures": effective_consecutive_failures,
            "recent_success_count": recent_success_count,
            "recent_failure_count": recent_failure_count,
            "last_failure_kind": effective_last_failure_kind,
            "last_error": effective_last_error,
            "cooldown_remaining_seconds": round(cooldown_remaining_seconds, 3),
            "failure_risk_score": round(failure_risk_score, 3),
            "production_readiness": production_readiness,
            "feedback_state": feedback_state,
        }


def _mark_target_failed(
    *,
    model_id: str,
    api_base: str | None,
    api_key: str | None,
    error: Exception | None = None,
) -> None:
    cooldown_seconds = _target_cooldown_seconds()
    now = monotonic()
    if cooldown_seconds > 0:
        with _target_health_lock:
            _unhealthy_targets[_target_key(model_id=model_id, api_base=api_base, api_key=api_key)] = now + cooldown_seconds
    with _target_feedback_lock:
        target_key = _target_key(model_id=model_id, api_base=api_base, api_key=api_key)
        entry = _target_feedback.get(target_key)
        if entry is None:
            entry = _TargetFeedback()
            _target_feedback[target_key] = entry
        entry.failure_count += 1
        if entry.last_failure_at is None or now - entry.last_failure_at > _RECENT_FEEDBACK_WINDOW_SECONDS:
            entry.recent_failure_count = 1
        else:
            entry.recent_failure_count += 1
        entry.consecutive_failures += 1
        entry.last_failure_at = now
        if error is not None:
            entry.last_failure_kind = _classify_runtime_failure(error)
            entry.last_error = _safe_error(error)


def _mark_target_succeeded(
    *,
    model_id: str,
    api_base: str | None,
    api_key: str | None,
) -> None:
    with _target_health_lock:
        _unhealthy_targets.pop(
            _target_key(model_id=model_id, api_base=api_base, api_key=api_key),
            None,
        )
    now = monotonic()
    with _target_feedback_lock:
        target_key = _target_key(model_id=model_id, api_base=api_base, api_key=api_key)
        entry = _target_feedback.get(target_key)
        if entry is None:
            entry = _TargetFeedback()
            _target_feedback[target_key] = entry
        entry.success_count += 1
        if entry.last_success_at is None or now - entry.last_success_at > _RECENT_FEEDBACK_WINDOW_SECONDS:
            entry.recent_success_count = 1
        else:
            entry.recent_success_count += 1
        entry.last_success_at = now
        entry.consecutive_failures = 0
        entry.last_error = None


def _is_target_healthy(
    *,
    model_id: str,
    api_base: str | None,
    api_key: str | None,
) -> bool:
    target_key = _target_key(model_id=model_id, api_base=api_base, api_key=api_key)
    with _target_health_lock:
        unhealthy_until = _unhealthy_targets.get(target_key)
        if unhealthy_until is None:
            return True
        if unhealthy_until <= monotonic():
            _unhealthy_targets.pop(target_key, None)
            return True
        return False


def _partition_targets_by_health(
    targets: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    healthy_targets: list[dict[str, Any]] = []
    unhealthy_targets: list[dict[str, Any]] = []
    for target in targets:
        if _is_target_healthy(
            model_id=str(target["model_id"]),
            api_base=target.get("api_base"),
            api_key=target.get("api_key"),
        ):
            healthy_targets.append(target)
        else:
            unhealthy_targets.append(target)
    return healthy_targets, unhealthy_targets


def _tier_within_guardrail(actual: str | None, maximum: str | None) -> bool:
    if maximum is None:
        return True
    if actual is None:
        return False
    return _GUARDRAIL_TIERS[actual] <= _GUARDRAIL_TIERS[maximum]


def _tier_rank(actual: str | None) -> int | None:
    if actual is None:
        return None
    return _GUARDRAIL_TIERS.get(actual)


def _budget_headroom(actual: str | None, maximum: str | None) -> int | None:
    actual_rank = _tier_rank(actual)
    maximum_rank = _tier_rank(maximum)
    if actual_rank is None or maximum_rank is None:
        return None
    return maximum_rank - actual_rank


def _budget_steering_mode(
    *,
    policy_intents: list[str],
    max_budget_class: str | None,
) -> str:
    if "cheap" in policy_intents:
        return "prefer_lower_budget"
    if max_budget_class in {"low", "medium"}:
        return "preserve_budget_headroom"
    if max_budget_class is not None:
        return "stay_within_guardrail"
    return "none"


def _budget_preference_score(
    *,
    budget_class: str | None,
    max_budget_class: str | None,
    steering_mode: str,
) -> float:
    budget_rank = _tier_rank(budget_class)
    if budget_rank is None:
        return 0.0
    if steering_mode == "prefer_lower_budget":
        return float(len(_GUARDRAIL_TIERS) - 1 - budget_rank)
    if steering_mode == "preserve_budget_headroom":
        headroom = _budget_headroom(budget_class, max_budget_class)
        return float(headroom) if headroom is not None else 0.0
    if steering_mode == "stay_within_guardrail" and _tier_within_guardrail(budget_class, max_budget_class):
        return 0.5
    return 0.0


def _target_policy_assessment(
    *,
    model_id: str,
    profile: str | None,
    runtime_path: str | None,
) -> dict[str, Any]:
    requirements = runtime_policy_requirements(runtime_path)
    matched_requirements = _matched_policy_intents(
        model_id=model_id,
        profile=profile,
        policy_intents=requirements,
    )
    missing_requirements = [
        intent
        for intent in requirements
        if intent not in matched_requirements
    ]
    cost_tier = provider_cost_tier(model_id, profile=profile)
    latency_tier = provider_latency_tier(model_id, profile=profile)
    task_class = provider_task_class(model_id, profile=profile)
    budget_class = provider_budget_class(model_id, profile=profile)
    max_cost_tier = runtime_max_cost_tier(runtime_path)
    max_latency_tier = runtime_max_latency_tier(runtime_path)
    required_task_class = runtime_task_class(runtime_path)
    max_budget_class = runtime_max_budget_class(runtime_path)
    within_cost_guardrail = _tier_within_guardrail(cost_tier, max_cost_tier)
    within_latency_guardrail = _tier_within_guardrail(latency_tier, max_latency_tier)
    matched_task_class = required_task_class is None or task_class == required_task_class
    within_budget_guardrail = _tier_within_guardrail(budget_class, max_budget_class)
    policy_compliant = (
        not missing_requirements
        and within_cost_guardrail
        and within_latency_guardrail
        and matched_task_class
        and within_budget_guardrail
    )
    return {
        "required_policy_intents": requirements,
        "matched_required_intents": matched_requirements,
        "missing_required_intents": missing_requirements,
        "cost_tier": cost_tier,
        "latency_tier": latency_tier,
        "task_class": task_class,
        "budget_class": budget_class,
        "max_cost_tier": max_cost_tier,
        "max_latency_tier": max_latency_tier,
        "required_task_class": required_task_class,
        "max_budget_class": max_budget_class,
        "within_cost_guardrail": within_cost_guardrail,
        "within_latency_guardrail": within_latency_guardrail,
        "matched_task_class": matched_task_class,
        "within_budget_guardrail": within_budget_guardrail,
        "policy_compliant": policy_compliant,
    }


def _order_targets_by_policy(
    targets: list[dict[str, Any]],
    *,
    runtime_path: str | None,
) -> list[dict[str, Any]]:
    intents = runtime_policy_intents(runtime_path)
    score_weights = runtime_policy_scores(runtime_path)
    max_budget_class = runtime_max_budget_class(runtime_path)
    budget_steering_mode = _budget_steering_mode(
        policy_intents=intents,
        max_budget_class=max_budget_class,
    )
    annotated_targets: list[tuple[int, dict[str, Any]]] = []
    any_compliant = False
    for index, target in enumerate(targets):
        annotated_target = dict(target)
        assessment = _target_policy_assessment(
            model_id=str(annotated_target["model_id"]),
            profile=annotated_target.get("profile"),
            runtime_path=runtime_path,
        )
        annotated_target["policy_assessment"] = assessment
        annotated_target["budget_steering_mode"] = budget_steering_mode
        annotated_target["budget_headroom"] = _budget_headroom(
            assessment["budget_class"],
            assessment["max_budget_class"],
        )
        annotated_target["budget_preference_score"] = _budget_preference_score(
            budget_class=assessment["budget_class"],
            max_budget_class=assessment["max_budget_class"],
            steering_mode=budget_steering_mode,
        )
        annotated_target["live_feedback"] = _feedback_snapshot(
            model_id=str(annotated_target["model_id"]),
            api_base=annotated_target.get("api_base"),
            api_key=annotated_target.get("api_key"),
        )
        if assessment["policy_compliant"]:
            any_compliant = True
        annotated_targets.append((index, annotated_target))

    if not intents and not any(
        target["policy_assessment"]["required_policy_intents"]
        or target["policy_assessment"]["max_cost_tier"] is not None
        or target["policy_assessment"]["max_latency_tier"] is not None
        or target["policy_assessment"]["required_task_class"] is not None
        or target["policy_assessment"]["max_budget_class"] is not None
        for _, target in annotated_targets
    ):
        return [target for _, target in annotated_targets]

    desired_capabilities = [intent for intent in intents if intent != "local_first"]
    prefer_local = "local_first" in intents

    def _sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, float, tuple[int, ...], float, float, int]:
        index, target = item
        live_feedback = target["live_feedback"]
        healthy = _is_target_healthy(
            model_id=str(target["model_id"]),
            api_base=target.get("api_base"),
            api_key=target.get("api_key"),
        )
        priority = _candidate_priority_components(
            target=target,
            policy_intents=intents,
            score_weights=score_weights,
            prefer_local=prefer_local,
            desired_capabilities=desired_capabilities,
            any_compliant=any_compliant,
            healthy=healthy,
            live_feedback=live_feedback,
        )
        target["priority_components"] = priority
        return (
            int(priority["compliance_penalty"] > 0.0),
            int(priority["guardrail_penalty"]),
            -float(priority["local_preference_score"] + priority["policy_score"]),
            tuple(int(value) for value in priority["capability_priority"]),
            float(priority["live_feedback_penalty"]),
            -float(priority["budget_preference_score"]),
            index,
        )

    return [
        target
        for _, target in sorted(annotated_targets, key=_sort_key)
    ]


def _matched_policy_intents(
    *,
    model_id: str,
    profile: str | None,
    policy_intents: list[str],
) -> list[str]:
    capabilities = provider_capabilities(model_id, profile=profile)
    matched: list[str] = []
    if "local_first" in policy_intents and _is_local_profile(profile):
        matched.append("local_first")
    matched.extend(
        intent
        for intent in policy_intents
        if intent != "local_first" and intent in capabilities
    )
    return matched


def _policy_score(
    *,
    model_id: str,
    profile: str | None,
    policy_intents: list[str],
    policy_scores: dict[str, float],
) -> float:
    if not policy_scores:
        return 0.0
    matched = _matched_policy_intents(
        model_id=model_id,
        profile=profile,
        policy_intents=policy_intents,
    )
    return sum(policy_scores.get(intent, 0.0) for intent in matched)


def _capability_priority(
    *,
    model_id: str,
    profile: str | None,
    desired_capabilities: list[str],
) -> tuple[int, ...]:
    capabilities = set(provider_capabilities(model_id, profile=profile))
    return tuple(
        0 if capability in capabilities else 1
        for capability in desired_capabilities
    )


def _capability_gap_penalty(capability_priority: tuple[int, ...]) -> float:
    total = 0.0
    size = len(capability_priority)
    for index, missing in enumerate(capability_priority):
        if missing:
            total += float(size - index)
    return total


def _candidate_priority_components(
    *,
    target: dict[str, Any],
    policy_intents: list[str],
    score_weights: dict[str, float],
    prefer_local: bool,
    desired_capabilities: list[str],
    any_compliant: bool,
    healthy: bool,
    live_feedback: dict[str, Any],
) -> dict[str, Any]:
    assessment = target["policy_assessment"]
    local_preference_score = (
        score_weights.get("local_first", 1.0)
        if prefer_local and _is_local_profile(target.get("profile"))
        else 0.0
    )
    capability_priority = _capability_priority(
        model_id=str(target["model_id"]),
        profile=target.get("profile"),
        desired_capabilities=desired_capabilities,
    )
    capability_gap_count = sum(capability_priority)
    capability_gap_penalty = _capability_gap_penalty(capability_priority)
    policy_score = _policy_score(
        model_id=str(target["model_id"]),
        profile=target.get("profile"),
        policy_intents=policy_intents,
        policy_scores=score_weights,
    )
    budget_preference_score = float(target.get("budget_preference_score", 0.0))
    live_feedback_penalty = float(live_feedback.get("failure_risk_score", 0.0))
    health_penalty = 10.0 if not healthy else 0.0
    guardrail_penalty = 0.0
    compliance_penalty = 0.0
    if any_compliant and not assessment["policy_compliant"]:
        guardrail_penalty = float(len(assessment["missing_required_intents"]))
        if not assessment["within_cost_guardrail"]:
            guardrail_penalty += 1.0
        if not assessment["within_latency_guardrail"]:
            guardrail_penalty += 1.0
        if not assessment["matched_task_class"]:
            guardrail_penalty += 1.0
        if not assessment["within_budget_guardrail"]:
            guardrail_penalty += 1.0
        compliance_penalty = 100.0
    preference_score = local_preference_score + policy_score + budget_preference_score
    planning_score = (
        preference_score
        - capability_gap_penalty
        - live_feedback_penalty
        - health_penalty
        - guardrail_penalty
        - compliance_penalty
    )
    return {
        "local_preference_score": local_preference_score,
        "policy_score": policy_score,
        "capability_priority": capability_priority,
        "capability_gap_count": capability_gap_count,
        "capability_gap_penalty": capability_gap_penalty,
        "budget_preference_score": budget_preference_score,
        "preference_score": preference_score,
        "live_feedback_penalty": live_feedback_penalty,
        "health_penalty": health_penalty,
        "guardrail_penalty": guardrail_penalty,
        "compliance_penalty": compliance_penalty,
        "planning_score": round(planning_score, 3),
    }


def _candidate_planning_sort_key(candidate: dict[str, Any]) -> tuple[float, float, float, float]:
    return (
        float(candidate.get("planning_score", 0.0)),
        -float(candidate.get("capability_gap_count", 0.0)),
        float(candidate.get("preference_score", 0.0)),
        -float(candidate.get("live_feedback_penalty", 0.0)),
    )


def _candidate_route_label(candidate: dict[str, Any], *, disambiguate: bool = False) -> str:
    label = str(candidate["model_id"])
    if not disambiguate:
        return label
    qualifiers: list[str] = []
    profile = str(candidate.get("profile") or "").strip()
    source = str(candidate.get("source") or "").strip()
    if profile:
        qualifiers.append(profile)
    if source:
        qualifiers.append(source)
    if qualifiers:
        label += f" ({'/'.join(qualifiers)})"
    return label


def _candidate_reason_codes(
    *,
    source: str,
    decision: str,
    healthy: bool,
    rerouted_primary: bool,
    missing_required_intents: list[str],
    within_cost_guardrail: bool,
    within_latency_guardrail: bool,
    matched_task_class: bool,
    within_budget_guardrail: bool,
    guardrail_fallback_only: bool,
) -> list[str]:
    reasons: list[str] = []
    if source == "primary":
        reasons.append("primary_target")
    elif source == "alternate_profile":
        reasons.append("alternate_profile_candidate")
    elif source == "profile_fallback_chain":
        reasons.append("configured_profile_fallback_chain")
    elif source == "fallback_chain":
        reasons.append("configured_fallback_chain")

    if decision == "selected":
        reasons.append("selected_for_attempt")
    elif decision == "deferred":
        reasons.append("kept_as_standby")
    elif decision == "deprioritized":
        reasons.append("deprioritized_after_healthy_targets")
    elif decision == "skipped":
        reasons.append("skipped_for_current_attempt")

    if not healthy:
        reasons.append("unhealthy_cooldown")
    if rerouted_primary:
        reasons.append("rerouted_away_from_primary")
    if missing_required_intents:
        reasons.append("missing_required_intents")
    if not within_cost_guardrail:
        reasons.append("cost_guardrail_exceeded")
    if not within_latency_guardrail:
        reasons.append("latency_guardrail_exceeded")
    if not matched_task_class:
        reasons.append("task_class_mismatch")
    if not within_budget_guardrail:
        reasons.append("budget_guardrail_exceeded")
    if guardrail_fallback_only:
        reasons.append("no_guardrail_compliant_targets")
    return reasons


def _ordered_candidate_targets(
    *,
    primary_target: dict[str, Any],
    fallback_targets: list[dict[str, Any]],
    runtime_path: str | None,
) -> list[dict[str, Any]]:
    policy_ordered = _order_targets_by_policy(
        [primary_target, *fallback_targets],
        runtime_path=runtime_path,
    )
    primary_candidate = next(
        target for target in policy_ordered if target["source"] == "primary"
    )
    fallback_candidates = [
        target for target in policy_ordered if target["source"] != "primary"
    ]
    healthy_fallbacks, unhealthy_fallbacks = _partition_targets_by_health(
        fallback_candidates
    )
    fallback_order = healthy_fallbacks + unhealthy_fallbacks

    primary_assessment = primary_candidate["policy_assessment"]
    guardrails_configured = bool(
        primary_assessment["required_policy_intents"]
        or primary_assessment["max_cost_tier"] is not None
        or primary_assessment["max_latency_tier"] is not None
        or primary_assessment["required_task_class"] is not None
        or primary_assessment["max_budget_class"] is not None
    )
    primary_healthy = _is_target_healthy(
        model_id=str(primary_candidate["model_id"]),
        api_base=primary_candidate.get("api_base"),
        api_key=primary_candidate.get("api_key"),
    )
    compliant_targets_present = any(
        target["policy_assessment"]["policy_compliant"]
        for target in [primary_candidate, *fallback_order]
    )
    reroute_due_to_policy = (
        guardrails_configured
        and compliant_targets_present
        and not primary_assessment["policy_compliant"]
    )
    reroute_due_to_health = (
        not primary_healthy and any(healthy_fallbacks)
    )
    if reroute_due_to_policy or reroute_due_to_health:
        healthy_targets, unhealthy_targets = _partition_targets_by_health(policy_ordered)
        return healthy_targets + unhealthy_targets
    return [primary_candidate, *fallback_order]


def _build_routing_decision_details(
    *,
    runtime_path: str,
    runtime_profile: str,
    primary_model: str,
    primary_api_base: str | None,
    primary_api_key: str | None,
    primary_profile: str | None,
    ordered_targets: list[dict[str, Any]],
    rerouted: bool,
    rerouted_due_to_policy: bool,
) -> dict[str, Any]:
    policy_intents = runtime_policy_intents(runtime_path)
    required_policy_intents = runtime_policy_requirements(runtime_path)
    policy_scores = runtime_policy_scores(runtime_path)
    max_cost_tier = runtime_max_cost_tier(runtime_path)
    max_latency_tier = runtime_max_latency_tier(runtime_path)
    required_task_class = runtime_task_class(runtime_path)
    max_budget_class = runtime_max_budget_class(runtime_path)
    budget_steering_mode = _budget_steering_mode(
        policy_intents=policy_intents,
        max_budget_class=max_budget_class,
    )
    prefer_local = "local_first" in policy_intents
    desired_capabilities = [intent for intent in policy_intents if intent != "local_first"]
    primary_unhealthy = not _is_target_healthy(
        model_id=primary_model,
        api_base=primary_api_base,
        api_key=primary_api_key,
    )
    selected_target = ordered_targets[0]
    selected_target_key = _safe_route_key(
        model_id=str(selected_target["model_id"]),
        api_base=selected_target.get("api_base"),
        api_key=selected_target.get("api_key"),
    )
    compliant_targets_present = any(
        target["policy_assessment"]["policy_compliant"]
        for target in ordered_targets
    )

    candidate_targets: list[dict[str, Any]] = []
    for target in ordered_targets:
        assessment = target["policy_assessment"]
        live_feedback = target.get("live_feedback") or _feedback_snapshot(
            model_id=str(target["model_id"]),
            api_base=target.get("api_base"),
            api_key=target.get("api_key"),
        )
        healthy = _is_target_healthy(
            model_id=str(target["model_id"]),
            api_base=target.get("api_base"),
            api_key=target.get("api_key"),
        )
        target_key = _safe_route_key(
            model_id=str(target["model_id"]),
            api_base=target.get("api_base"),
            api_key=target.get("api_key"),
        )
        is_selected = target_key == selected_target_key
        rerouted_primary = bool(rerouted and target["source"] == "primary")
        if is_selected:
            decision = "selected"
        elif rerouted_primary:
            decision = "skipped"
        elif not healthy:
            decision = "deprioritized"
        elif compliant_targets_present and not assessment["policy_compliant"]:
            decision = "skipped"
        else:
            decision = "deferred"

        priority = target.get("priority_components")
        if not isinstance(priority, dict):
            priority = _candidate_priority_components(
                target=target,
                policy_intents=policy_intents,
                score_weights=policy_scores,
                prefer_local=prefer_local,
                desired_capabilities=desired_capabilities,
                any_compliant=compliant_targets_present,
                healthy=healthy,
                live_feedback=live_feedback,
            )
        budget_headroom = target.get("budget_headroom")
        attemptable_route = (
            assessment["policy_compliant"] or not compliant_targets_present
        )

        candidate_targets.append(
            {
                "model_id": str(target["model_id"]),
                "profile": target.get("profile"),
                "source": target["source"],
                "route_id": target_key,
                "healthy": healthy,
                "decision": decision,
                "matched_policy_intents": _matched_policy_intents(
                    model_id=_target_transport_model(target),
                    profile=target.get("profile"),
                    policy_intents=policy_intents,
                ),
                "required_policy_intents": assessment["required_policy_intents"],
                "matched_required_intents": assessment["matched_required_intents"],
                "missing_required_intents": assessment["missing_required_intents"],
                "cost_tier": assessment["cost_tier"],
                "latency_tier": assessment["latency_tier"],
                "task_class": assessment["task_class"],
                "budget_class": assessment["budget_class"],
                "within_cost_guardrail": assessment["within_cost_guardrail"],
                "within_latency_guardrail": assessment["within_latency_guardrail"],
                "required_task_class": assessment["required_task_class"],
                "matched_task_class": assessment["matched_task_class"],
                "max_budget_class": assessment["max_budget_class"],
                "within_budget_guardrail": assessment["within_budget_guardrail"],
                "policy_compliant": assessment["policy_compliant"],
                "policy_score": priority["policy_score"],
                "budget_steering_mode": budget_steering_mode,
                "budget_headroom": budget_headroom,
                "budget_preference_score": priority["budget_preference_score"],
                "local_preference_score": priority["local_preference_score"],
                "preference_score": priority["preference_score"],
                "capability_gap_count": priority["capability_gap_count"],
                "capability_gap_penalty": priority["capability_gap_penalty"],
                "live_feedback_penalty": priority["live_feedback_penalty"],
                "health_penalty": priority["health_penalty"],
                "guardrail_penalty": priority["guardrail_penalty"],
                "compliance_penalty": priority["compliance_penalty"],
                "planning_score": priority["planning_score"],
                "failure_risk_score": live_feedback["failure_risk_score"],
                "feedback_state": live_feedback["feedback_state"],
                "production_readiness": live_feedback["production_readiness"],
                "live_feedback": live_feedback,
                "attemptable_route": attemptable_route,
                "reason_codes": _candidate_reason_codes(
                    source=target["source"],
                    decision=decision,
                    healthy=healthy,
                    rerouted_primary=rerouted_primary,
                    missing_required_intents=assessment["missing_required_intents"],
                    within_cost_guardrail=assessment["within_cost_guardrail"],
                    within_latency_guardrail=assessment["within_latency_guardrail"],
                    matched_task_class=assessment["matched_task_class"],
                    within_budget_guardrail=assessment["within_budget_guardrail"],
                    guardrail_fallback_only=not compliant_targets_present and not assessment["policy_compliant"],
                ),
            }
        )

    attemptable_candidate_targets = [
        target
        for target in candidate_targets
        if target["policy_compliant"] or not compliant_targets_present
    ]
    simulated_routes: list[dict[str, Any]] = []
    for route_rank, candidate in enumerate(candidate_targets, start=1):
        attempt_order: list[str] = []
        if candidate["attemptable_route"]:
            attempt_order = [candidate["model_id"]] + [
                other["model_id"]
                for other in attemptable_candidate_targets
                if not (
                    other["model_id"] == candidate["model_id"]
                    and other.get("profile") == candidate.get("profile")
                    and other["source"] == candidate["source"]
                )
            ]
        simulated_routes.append(
            {
                "rank": route_rank,
                "entry_model": candidate["model_id"],
                "entry_profile": candidate.get("profile"),
                "entry_source": candidate["source"],
                "healthy_entry_target": candidate["healthy"],
                "policy_compliant_entry_target": candidate["policy_compliant"],
                "policy_score": candidate["policy_score"],
                "budget_steering_mode": candidate["budget_steering_mode"],
                "budget_headroom": candidate["budget_headroom"],
                "budget_preference_score": candidate["budget_preference_score"],
                "route_score": candidate["planning_score"],
                "attempt_order": attempt_order,
                "selected": candidate["decision"] == "selected",
                "reason_codes": candidate["reason_codes"],
            }
        )

    attempt_order = [
        target["model_id"]
        for target in candidate_targets
        if target["decision"] != "skipped"
    ]
    selected_candidate = next(
        target for target in candidate_targets if target["decision"] == "selected"
    )
    planning_candidates = [
        target for target in candidate_targets if target["attemptable_route"]
    ] or candidate_targets
    ambiguous_model_ids = {
        model_id
        for model_id in {target["model_id"] for target in candidate_targets}
        if sum(1 for target in candidate_targets if target["model_id"] == model_id) > 1
    }
    planning_winner = max(planning_candidates, key=_candidate_planning_sort_key)
    alternate_candidates = [
        target
        for target in planning_candidates
        if target["route_id"] != selected_candidate["route_id"]
    ]
    best_alternate = max(alternate_candidates, key=_candidate_planning_sort_key) if alternate_candidates else None
    selection_policy_mode = "highest_ranked_attemptable"
    if (
        selected_candidate["source"] == "primary"
        and not rerouted
        and not primary_unhealthy
        and not rerouted_due_to_policy
    ):
        selection_policy_mode = "retain_primary_until_reroute"
    elif planning_winner["route_id"] != selected_candidate["route_id"]:
        selection_policy_mode = "legacy_ordered_attemptable"
    selected_vs_best_alternate_margin = None
    selected_label = _candidate_route_label(
        selected_candidate,
        disambiguate=selected_candidate["model_id"] in ambiguous_model_ids,
    )
    planning_winner_label = _candidate_route_label(
        planning_winner,
        disambiguate=planning_winner["model_id"] in ambiguous_model_ids,
    )
    route_comparison_summary = f"selected {selected_label}; no alternate route remained"
    if best_alternate is not None:
        best_alternate_label = _candidate_route_label(
            best_alternate,
            disambiguate=best_alternate["model_id"] in ambiguous_model_ids,
        )
        selected_vs_best_alternate_margin = round(
            float(selected_candidate["planning_score"]) - float(best_alternate["planning_score"]),
            3,
        )
        if (
            selection_policy_mode == "retain_primary_until_reroute"
            and planning_winner["route_id"] != selected_candidate["route_id"]
        ):
            route_comparison_summary = (
                f"retained primary {selected_label} even though "
                f"{planning_winner_label} had higher planning_score "
                f"({planning_winner['planning_score']} vs {selected_candidate['planning_score']}) "
                "because no reroute trigger was active"
            )
        elif planning_winner["route_id"] != selected_candidate["route_id"]:
            route_comparison_summary = (
                f"selected {selected_label} by legacy ordering even though "
                f"{planning_winner_label} had higher planning_score "
                f"({planning_winner['planning_score']} vs {selected_candidate['planning_score']})"
            )
        else:
            route_comparison_summary = (
                f"selected {selected_label} over {best_alternate_label} "
                f"by planning_score margin {selected_vs_best_alternate_margin}"
            )
    reroute_cause = "none"
    if rerouted_due_to_policy:
        reroute_cause = "policy_guardrails"
    elif rerouted and primary_unhealthy:
        reroute_cause = "health"
    elif rerouted:
        reroute_cause = "degrade_open"
    rejected_targets = [
        target
        for target in candidate_targets
        if target["decision"] != "selected"
    ]
    rejected_target_summaries = [
        {
            "model_id": target["model_id"],
            "source": target["source"],
            "decision": target["decision"],
            "production_readiness": target["production_readiness"],
            "failure_risk_score": target["failure_risk_score"],
            "reason_codes": target["reason_codes"],
        }
        for target in rejected_targets
    ]
    route_explanation_parts = [
        f"selected {selected_candidate['model_id']}",
        f"readiness={selected_candidate['production_readiness']}",
        f"failure_risk={selected_candidate['failure_risk_score']}",
    ]
    if selected_candidate["matched_policy_intents"]:
        route_explanation_parts.append(
            "matched=" + ",".join(selected_candidate["matched_policy_intents"])
        )
    if rejected_targets:
        route_explanation_parts.append(f"rejected={len(rejected_targets)}")

    return {
        "runtime_path": runtime_path,
        "runtime_profile": runtime_profile,
        "policy_intents": policy_intents,
        "required_policy_intents": required_policy_intents,
        "policy_scores": policy_scores,
        "max_cost_tier": max_cost_tier,
        "max_latency_tier": max_latency_tier,
        "required_task_class": required_task_class,
        "max_budget_class": max_budget_class,
        "budget_steering_mode": budget_steering_mode,
        "primary_model": primary_model,
        "selected_model": str(selected_target["model_id"]),
        "selected_profile": selected_target.get("profile"),
        "selected_source": selected_target["source"],
        "selected_reason_codes": selected_candidate["reason_codes"],
        "selected_policy_score": selected_candidate["policy_score"],
        "selected_budget_headroom": selected_candidate["budget_headroom"],
        "selected_budget_preference_score": selected_candidate["budget_preference_score"],
        "selected_route_score": selected_candidate["planning_score"],
        "selected_failure_risk_score": selected_candidate["failure_risk_score"],
        "selected_production_readiness": selected_candidate["production_readiness"],
        "selected_live_feedback": selected_candidate["live_feedback"],
        "selected_preference_score": selected_candidate["preference_score"],
        "selected_capability_gap_count": selected_candidate["capability_gap_count"],
        "selected_live_feedback_penalty": selected_candidate["live_feedback_penalty"],
        "selection_policy_mode": selection_policy_mode,
        "planning_winner_model": planning_winner["model_id"],
        "planning_winner_profile": planning_winner.get("profile"),
        "planning_winner_source": planning_winner["source"],
        "planning_winner_selected": planning_winner["route_id"] == selected_candidate["route_id"],
        "best_alternate_model": best_alternate["model_id"] if best_alternate else None,
        "best_alternate_profile": best_alternate.get("profile") if best_alternate else None,
        "best_alternate_source": best_alternate["source"] if best_alternate else None,
        "best_alternate_route_score": best_alternate["planning_score"] if best_alternate else None,
        "selected_vs_best_alternate_margin": selected_vs_best_alternate_margin,
        "route_comparison_summary": route_comparison_summary,
        "attempt_order": attempt_order,
        "reroute_cause": reroute_cause,
        "rerouted_from_unhealthy_primary": rerouted and primary_unhealthy,
        "rerouted_from_policy_guardrails": rerouted_due_to_policy,
        "guardrail_compliant_targets_present": compliant_targets_present,
        "route_explanation": "; ".join(route_explanation_parts),
        "candidate_targets": candidate_targets,
        "simulated_routes": simulated_routes,
        "rejected_targets": rejected_targets,
        "rejected_target_summaries": rejected_target_summaries,
        "rejected_target_count": len(rejected_targets),
    }


def _attemptable_targets(
    ordered_targets: list[dict[str, Any]],
    *,
    max_retries: int | None = None,
) -> list[dict[str, Any]]:
    """Return only compliant targets; absence of one is a fail-closed route."""
    targets = [
        target
        for target in ordered_targets
        if target["policy_assessment"]["policy_compliant"]
    ]
    if max_retries is None:
        return targets
    return targets[: max(int(max_retries), 0) + 1]


async def _governed_preflight_target_async(
    target: dict[str, Any],
    request_context: Any,
) -> tuple[Any, Any]:
    """Preflight one exact concrete target immediately before its attempt."""
    from dataclasses import replace
    from src.model_fabric import (
        active_provider_exclusion_reason,
        candidate_from_profile,
        profile_exclusion_reason,
        select_route,
    )
    from src.model_fabric.repository import model_fabric_repository

    profile_id = str(target.get("profile") or "")
    resolved_id = "local-ollama" if profile_id == "local" else profile_id
    base_profile = _provider_profile(resolved_id)
    if base_profile is None:
        return None, ()
    if not _is_target_healthy(
        model_id=str(target.get("model_id") or ""),
        api_base=target.get("api_base"),
        api_key=target.get("api_key"),
    ):
        return None, ()
    profile = replace(
        base_profile,
        model=base_profile.model,
        routing_model=base_profile.routing_model or base_profile.model,
        api_base=str(target.get("api_base") or ""),
    )
    candidate = candidate_from_profile(profile, source=str(target.get("source") or "primary"))
    target_model_id = target.get("model_id")
    target_api_key = target.get("api_key")
    exclusion = (
        active_provider_exclusion_reason
        if "openrouter" in getattr(request_context, "allowed_provider_kinds", ())
        else profile_exclusion_reason
    )
    if exclusion(profile) is not None:
        decision = select_route(
            request_context,
            (candidate,),
            (),
            target_model_id=str(target_model_id) if target_model_id is not None else None,
            target_api_key=target_api_key,
        )
        return decision, ()
    capabilities = set(request_context.requirements.capabilities)
    capabilities.update({"latency_ms", "health"})
    proofs = []
    for capability in sorted(capabilities):
        proof = await model_fabric_repository.latest_capability_proof(
            profile_schema_version=profile.schema_version,
            profile_contract_hash=profile.contract_hash,
            profile_id=profile.id,
            model=profile.model,
            endpoint=candidate.endpoint,
            endpoint_class=candidate.endpoint_class,
            adapter=candidate.adapter,
            capability=capability,
        )
        if proof is not None:
            proofs.append(proof)
    decision = select_route(
        request_context,
        (candidate,),
        tuple(proofs),
        target_model_id=str(target_model_id) if target_model_id is not None else None,
        target_api_key=target_api_key,
    )
    return decision, tuple(proof.proof_hash for proof in proofs)


async def preflight_governed_completion_target_async(
    *,
    runtime_path: str,
    profile: str | None,
    request_context: Any,
) -> str | None:
    """Preflight the selected provider candidate without contacting it.

    This is the pre-admission seam for callers that need a truthful
    no-contact prerequisite result.  It deliberately builds the same target
    consumed by the completion path and delegates candidate policy, endpoint,
    credential, and capability checks to the canonical model-fabric selector.
    The completion path still performs its own concrete preflight immediately
    before transport because configuration can change after this check.
    """
    if request_context is None:
        return "request_context_missing"
    resolved_profile = resolve_runtime_profile(runtime_path=runtime_path, profile=profile)
    provider_profile = _provider_profile(resolved_profile)
    if provider_profile is None:
        return "profile_unavailable"
    try:
        api_key = "" if provider_profile.keyless else provider_profile.api_key
    except (ProviderProfileConfigurationError, ValueError):
        return "profile_credential_unavailable"
    target = {
        "profile": resolved_profile,
        "model_id": _resolved_primary_model_id(
            runtime_path=runtime_path,
            profile=resolved_profile,
        ),
        "api_base": _profile_api_base(resolved_profile),
        "api_key": api_key,
        "source": "primary",
        "options": _profile_options(resolved_profile),
    }
    try:
        decision, _proof_hashes = await _governed_preflight_target_async(target, request_context)
    except Exception:
        # A proof-store or other local preflight failure still occurs before
        # admission and provider contact.  Return a bounded denial so callers
        # preserve the truthful no-contact boundary instead of classifying it
        # as an after-marker external-effect uncertainty.
        return "route_preflight_unavailable"
    if decision is None or not decision.allowed:
        rejections = getattr(decision, "rejections", ()) if decision is not None else ()
        return next(
            (
                str(rejection.reason_code)
                for rejection in rejections
                if getattr(rejection, "reason_code", None)
            ),
            "route_unavailable",
        )
    return None


def _openrouter_retired_target(target: dict[str, Any]) -> bool:
    """True when a concrete target would contact retired OpenRouter."""
    from src.model_fabric.retirement import is_openrouter_destination, openrouter_retired

    if not openrouter_retired():
        return False
    profile_id = str(target.get("profile") or "")
    resolved_id = "local-ollama" if profile_id == "local" else profile_id
    profile = _provider_profile(resolved_id) if resolved_id else None
    if profile is not None and profile.provider_kind == "openrouter":
        return True
    return is_openrouter_destination(api_base=target.get("api_base"), model_id=target.get("model_id"))


def _near_tee_context(request_context: Any | None) -> bool:
    """True when the caller's canonical context resolved to a NEAR TEE slot."""
    from src.model_fabric.contracts import NEAR_TEE_PROVIDER_KIND

    return tuple(getattr(request_context, "allowed_provider_kinds", ()) or ()) == (NEAR_TEE_PROVIDER_KIND,)


def _near_tee_completion_sync(
    *,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    request_context: Any,
    request_id: str | None,
    runtime_path: str,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    stop: list[str] | None = None,
    response_format: dict[str, Any] | None = None,
    agent: bool = False,
) -> Any:
    """ADR-035 NEAR TEE text slot through the existing governed sync path.

    ``agent=True`` (the chat agent's tool turn, PR3c) returns one
    ``ChatMessage`` that may carry OpenAI-compatible tool calls with
    strictly parsed arguments; otherwise a completion response.

    Precontact gates (slot policy, consent, catalog receipt, credential,
    selector and capability proofs) run before admission; the transport runs
    inside the one shared broker lease with its accounting reservation; no
    fallback to another slot, model or provider exists.
    """
    from src.model_fabric.accounting import bind_precontact_guard
    from src.model_fabric.near_tee import (
        NearTeeDenied, NearTeeError, near_tee_precontact_reason, near_tee_transport, prepare_near_tee_call,
    )
    from src.model_fabric.execution import _run_awaitable_sync

    assert_runtime_not_revoked()
    receipt_session = _new_route_receipt_session(request_context)
    try:
        call = _run_receipt_hook_sync(prepare_near_tee_call(
            context=request_context, messages=messages, temperature=temperature, max_tokens=max_tokens,
            tools=tools, tool_choice=tool_choice, stop=stop, response_format=response_format))
    except NearTeeDenied as denied:
        _persist_denied_route_sync(request_context, denied.decision, (denied.code,))
        if _can_log_request(request_id):
            _log_llm_runtime_event_sync(event_type="llm_target_policy_denied",
                summary="NEAR TEE route denied before contact",
                details={"runtime_path": runtime_path, "provider": "near_tee", "reason": denied.code},
                request_id=request_id)
        raise
    # #1184: a repository iteration sends only its consented exact NEAR body
    # to the consented NEAR target; anything else is refused before admission.
    from src.workflows.repo_repair_source import verify_repository_iteration_near_call
    verify_repository_iteration_near_call(call, runtime_path=runtime_path)
    started = False

    def operation():
        nonlocal started
        receipt_session.attempt_started(call.decision, capability_proof_hashes=call.proof_hashes)
        started = True
        _note_provider_contact()
        return _run_awaitable_sync(near_tee_transport(call))

    try:
        with bind_precontact_guard(lambda: near_tee_precontact_reason(call)):
            outcome = _execute_sync_with_gpu_admission(
                context=call.context,
                decision=call.decision,
                operation_id=str(call.decision.attempt_id or f"{call.context.request_id}:near_tee"),
                operation=operation,
            )
    except BaseException as error:
        if started:
            code = getattr(error, "code", None) if isinstance(error, NearTeeError) else "transport_failed"
            receipt_session.attempt_finished(outcome="failed", error_code=code or "transport_failed",
                decision=call.decision, degradation_code="transport_failed")
            _finalize_route_receipt_sync(receipt_session, outcome="failed", request_id=request_id,
                degradation_codes=("near_tee_transport_failed",))
        raise
    if outcome.failure_code is not None or (outcome.text is None and outcome.message is None):
        code = outcome.failure_code or "near_tee_empty_output"
        receipt_session.attempt_finished(outcome="failed", error_code=code, decision=call.decision,
            degradation_code="near_tee_output_not_adopted")
        _finalize_route_receipt_sync(receipt_session, outcome="failed", request_id=request_id,
            degradation_codes=(code,))
        # Contact happened and its cost was settled; no output is adopted.
        raise NearTeeError(code)
    receipt_session.attempt_finished(outcome="succeeded", error_code=None, decision=call.decision)
    _finalize_route_receipt_sync(receipt_session, outcome="succeeded", request_id=request_id)
    if _can_log_request(request_id):
        _log_llm_runtime_event_sync(event_type="llm_primary_success",
            summary=f"NEAR TEE completion succeeded via {call.body['model']}",
            details={"runtime_path": runtime_path, "runtime_profile": call.decision.selected.profile.id,
                "primary_model": str(call.body["model"]), "used_fallback": False, "provider": "near_tee"},
            request_id=request_id)
    if agent:
        payload = dict(outcome.message or {"role": "assistant", "content": outcome.text})
        if isinstance(payload.get("content"), str):
            payload["content"] = _trim_after_stop_sequences(payload["content"], stop)
        # No raw provider payload is retained: reasoning never leaves the adapter.
        return ChatMessage.from_dict(payload)
    message = ChatMessage.from_dict({"role": "assistant", "content": outcome.text})
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], model=str(call.body["model"]))


def _near_tee_runtime_controls(runtime_path: str) -> dict[str, Any] | None:
    """The usable NEAR TEE slot's output/timeout bounds for a canonical route."""
    try:
        from src.model_fabric.caller_context import canonical_route_spec
        from src.model_fabric.configuration import (
            near_tee_policy_for_runtime, near_tee_slot, read_model_fabric_configuration, route_slot_for_task_class,
        )

        configured = read_model_fabric_configuration()
        if configured.egress_revoked or near_tee_policy_for_runtime(configured, runtime_path) is None:
            return None
        slot = near_tee_slot(configured, route_slot_for_task_class(canonical_route_spec(runtime_path).task_class))
    except Exception:
        return None
    if slot is None:
        return None
    return {"output_limit": int(slot.max_output_tokens), "timeout_seconds": float(slot.timeout_seconds)}


async def _near_tee_stream(
    *,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    request_context: Any,
    request_id: str | None,
    runtime_path: str,
):
    """ADR-035 NEAR TEE text-slot streaming through the one shared broker.

    The same precontact gates as the non-streaming slot run before admission
    (a denial is durable and never contacted). The stream runs inside the
    admitted lease with its accounting reservation; it is ended no later
    than the billing reserve before the original deadline and NEAR billing
    is read back in that lease. Deltas already yielded are never retracted.
    A known-cost failure settles the charge and releases the lease, then
    fails the operation; a missing cost is an Unknown liability that keeps
    the lease blocked. Caller cancellation follows the existing streaming
    semantics (an uncertain provider outcome). No fallback exists.
    """
    from src.model_fabric import persist_denied_route
    from src.model_fabric.accounting import bind_precontact_guard
    from src.model_fabric.execution import _persist_bound_admission_receipt
    from src.model_fabric.hooks import RouteReceiptSession
    from src.model_fabric.near_tee import (
        NearTeeDenied, NearTeeError, NearTeeStreamState, near_tee_precontact_reason, near_tee_stream_transport,
        prepare_near_tee_call,
    )

    assert_runtime_not_revoked()
    try:
        call = await prepare_near_tee_call(context=request_context, messages=messages, temperature=temperature,
            max_tokens=max_tokens, stream=True)
    except NearTeeDenied as denied:
        await persist_denied_route(context=request_context, decision=denied.decision, reason_codes=(denied.code,))
        if _can_log_request(request_id):
            await _log_llm_runtime_event(event_type="llm_target_policy_denied",
                summary="NEAR TEE streaming route denied before contact",
                details={"runtime_path": runtime_path, "provider": "near_tee", "reason": denied.code},
                request_id=request_id)
        raise
    session = RouteReceiptSession(context=call.context)
    profile_id = call.decision.selected.profile.id
    request = GpuAdmissionRequest.from_inference_context(
        call.context,
        operation_id=stable_remote_inference_operation_id(call.context, profile_id=profile_id,
            fallback=str(call.decision.attempt_id or f"{call.context.request_id}:near_tee")),
        uncertain_on_error=provider_uncertain_on_error(call.decision.selected.profile.provider_kind),
    )
    bind_accounting_profile(request.operation_id, profile_id)
    await prepare_bound_remote_inference(request, profile_id=profile_id)
    state = NearTeeStreamState()
    started = False

    async def admitted():
        nonlocal started
        session.attempt_started(call.decision, capability_proof_hashes=call.proof_hashes)
        started = True
        _note_provider_contact()
        async for delta in near_tee_stream_transport(call, state):
            yield delta

    error_receipt = None
    broker_stream = get_remote_inference_admission_broker().stream(request, admitted)
    try:
        with bind_precontact_guard(lambda: near_tee_precontact_reason(call)):
            try:
                async for delta in broker_stream:
                    yield delta
            except GeneratorExit:
                if not started:
                    raise
                # The consumer stopped reading (closed stream, WebSocket gone,
                # Cordis output cut). Ask the transport to end the provider
                # stream and drain it in this task so billing is read back and
                # the known cost settles inside the same lease.
                state.stop_requested = True
                try:
                    async for _delta in broker_stream:
                        pass
                except Exception as drained:
                    error_receipt = getattr(drained, "receipt", None)
                outcome_code = state.failure_code or "near_tee_stream_cancelled"
                session.attempt_finished(outcome="failed", error_code=outcome_code, decision=call.decision,
                    degradation_code="near_tee_output_not_adopted")
                await session.finalize(outcome="failed", degradation_codes=(outcome_code,))
                raise
    except GeneratorExit:
        raise
    except BaseException as error:
        if state.caller_cancelled and not isinstance(error, asyncio.CancelledError):
            # The broker settled the known cost and released the lease as a
            # caller cancellation; preserve the task's cancellation semantics.
            error_receipt = getattr(error, "receipt", None)
            session.attempt_finished(outcome="failed", error_code="near_tee_stream_cancelled",
                decision=call.decision, degradation_code="near_tee_output_not_adopted")
            await session.finalize(outcome="failed", degradation_codes=("near_tee_stream_cancelled",))
            raise asyncio.CancelledError() from error
        error_receipt = getattr(error, "receipt", None)
        if started:
            code = getattr(error, "code", None) if isinstance(error, NearTeeError) else "transport_failed"
            session.attempt_finished(outcome="failed", error_code=code or "transport_failed",
                decision=call.decision, degradation_code="transport_failed")
            await session.finalize(outcome="failed", degradation_codes=("near_tee_transport_failed",))
        elif isinstance(error, Exception):
            await session.finalize_denied(decision=call.decision,
                reason_codes=("gpu_admission_rejected", f"gpu_admission_{getattr(error, 'code', 'failed')}"),
                fallback_reason_code="gpu_admission_rejected")
        raise
    finally:
        await _persist_bound_admission_receipt(request.operation_id, receipt=error_receipt, readback=True)
    if state.failure_code is not None:
        session.attempt_finished(outcome="failed", error_code=state.failure_code, decision=call.decision,
            degradation_code="near_tee_output_not_adopted")
        await session.finalize(outcome="failed", degradation_codes=(state.failure_code,))
        # Contact happened and its cost was settled; already-delivered
        # deltas stand, but the answer is not adopted as complete.
        raise NearTeeError(state.failure_code)
    session.attempt_finished(outcome="succeeded", error_code=None, decision=call.decision)
    await session.finalize(outcome="succeeded")
    if _can_log_request(request_id):
        await _log_llm_runtime_event(event_type="llm_primary_success",
            summary=f"NEAR TEE stream succeeded via {call.body['model']}",
            details={"runtime_path": runtime_path, "runtime_profile": profile_id,
                "primary_model": str(call.body["model"]), "used_fallback": False, "provider": "near_tee",
                "streaming": True},
            request_id=request_id)


def _own_server_context(request_context: Any | None) -> bool:
    """True when the caller's canonical context resolved to an own-server slot (ADR-040)."""
    from src.model_fabric.contracts import OWN_SERVER_PROVIDER_KIND

    return tuple(getattr(request_context, "allowed_provider_kinds", ()) or ()) == (OWN_SERVER_PROVIDER_KIND,)


def _own_server_runtime_controls(runtime_path: str) -> dict[str, Any] | None:
    """The usable own-server slot's output/timeout bounds for a canonical route."""
    try:
        from src.model_fabric.caller_context import canonical_route_spec
        from src.model_fabric.configuration import (
            own_server_policy_for_runtime, own_server_slot, read_model_fabric_configuration, route_slot_for_task_class,
        )

        configured = read_model_fabric_configuration()
        if configured.egress_revoked or own_server_policy_for_runtime(configured, runtime_path) is None:
            return None
        slot = own_server_slot(configured, route_slot_for_task_class(canonical_route_spec(runtime_path).task_class))
    except Exception:
        return None
    if slot is None:
        return None
    return {"output_limit": int(slot.max_output_tokens), "timeout_seconds": float(slot.timeout_seconds)}


def _own_server_completion_sync(
    *,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    request_context: Any,
    request_id: str | None,
    runtime_path: str,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    stop: list[str] | None = None,
    response_format: dict[str, Any] | None = None,
    agent: bool = False,
) -> Any:
    """ADR-040 own-server text slot through the existing governed sync path.

    Precontact gates (slot policy, consent, checked endpoint, listed model,
    unchanged addresses, input bound, selector) run before admission; the
    transport runs inside the one shared broker lease with its accounting
    reservation and settles at zero cost. A failure fails the request; no
    fallback to NEAR, another slot or another model exists.
    """
    from src.model_fabric.accounting import bind_precontact_guard
    from src.model_fabric.execution import _run_awaitable_sync
    from src.model_fabric.own_server import (
        OwnServerDenied, OwnServerError, own_server_precontact_reason, own_server_transport, prepare_own_server_call,
    )

    from src.model_fabric.near_tee_egress import slot_egress_reason

    assert_runtime_not_revoked()
    receipt_session = _new_route_receipt_session(request_context)
    try:
        call = _run_receipt_hook_sync(prepare_own_server_call(
            context=request_context, messages=messages, temperature=temperature, max_tokens=max_tokens,
            tools=tools, tool_choice=tool_choice, stop=stop, response_format=response_format))
        if reason := slot_egress_reason(call):
            # #1184: consented code egress leaves only as its exact body to
            # the consented own-server target; refused before admission.
            raise OwnServerDenied(reason, call.decision)
    except OwnServerDenied as denied:
        _persist_denied_route_sync(request_context, denied.decision, (denied.code,))
        if _can_log_request(request_id):
            _log_llm_runtime_event_sync(event_type="llm_target_policy_denied",
                summary="Own-server route denied before contact",
                details={"runtime_path": runtime_path, "provider": "own_server", "reason": denied.code},
                request_id=request_id)
        raise
    # #1184: a repository iteration sends only its consented exact body to
    # the consented own-server target; anything else is refused before admission.
    from src.workflows.repo_repair_source import verify_repository_iteration_near_call
    verify_repository_iteration_near_call(call, runtime_path=runtime_path)
    started = False

    def operation():
        nonlocal started
        receipt_session.attempt_started(call.decision, capability_proof_hashes=call.proof_hashes)
        started = True
        _note_provider_contact()
        return _run_awaitable_sync(own_server_transport(call))

    try:
        with bind_precontact_guard(lambda: own_server_precontact_reason(call)):
            outcome = _execute_sync_with_gpu_admission(
                context=call.context,
                decision=call.decision,
                operation_id=str(call.decision.attempt_id or f"{call.context.request_id}:own_server"),
                operation=operation,
            )
    except BaseException as error:
        if started:
            code = getattr(error, "code", None) if isinstance(error, OwnServerError) else "transport_failed"
            receipt_session.attempt_finished(outcome="failed", error_code=code or "transport_failed",
                decision=call.decision, degradation_code="transport_failed")
            _finalize_route_receipt_sync(receipt_session, outcome="failed", request_id=request_id,
                degradation_codes=("own_server_transport_failed",))
        raise
    if outcome.failure_code is not None or (outcome.text is None and outcome.message is None):
        code = outcome.failure_code or "own_server_empty_output"
        receipt_session.attempt_finished(outcome="failed", error_code=code, decision=call.decision,
            degradation_code="own_server_output_not_adopted")
        _finalize_route_receipt_sync(receipt_session, outcome="failed", request_id=request_id,
            degradation_codes=(code,))
        raise OwnServerError(code)
    receipt_session.attempt_finished(outcome="succeeded", error_code=None, decision=call.decision)
    _finalize_route_receipt_sync(receipt_session, outcome="succeeded", request_id=request_id)
    if _can_log_request(request_id):
        _log_llm_runtime_event_sync(event_type="llm_primary_success",
            summary=f"Own-server completion succeeded via {call.body['model']}",
            details={"runtime_path": runtime_path, "runtime_profile": call.decision.selected.profile.id,
                "primary_model": str(call.body["model"]), "response_model": outcome.response_model,
                "used_fallback": False, "provider": "own_server"},
            request_id=request_id)
    if agent:
        payload = dict(outcome.message or {"role": "assistant", "content": outcome.text})
        if isinstance(payload.get("content"), str):
            payload["content"] = _trim_after_stop_sequences(payload["content"], stop)
        return ChatMessage.from_dict(payload)
    message = ChatMessage.from_dict({"role": "assistant", "content": outcome.text})
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], model=str(call.body["model"]))


async def _own_server_stream(
    *,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    request_context: Any,
    request_id: str | None,
    runtime_path: str,
):
    """ADR-040 own-server text-slot streaming through the one shared broker.

    The same precontact gates as the non-streaming slot run before admission.
    The stream runs inside the admitted lease; deltas already yielded are
    never retracted; a failure fails the request at zero cost. No fallback.
    """
    from src.model_fabric import persist_denied_route
    from src.model_fabric.accounting import bind_precontact_guard
    from src.model_fabric.execution import _persist_bound_admission_receipt
    from src.model_fabric.hooks import RouteReceiptSession
    from src.model_fabric.own_server import (
        OwnServerDenied, OwnServerError, OwnServerStreamState, own_server_precontact_reason,
        own_server_stream_transport, prepare_own_server_call,
    )

    assert_runtime_not_revoked()
    _refuse_bound_near_tee_egress()
    try:
        call = await prepare_own_server_call(context=request_context, messages=messages, temperature=temperature,
            max_tokens=max_tokens, stream=True)
    except OwnServerDenied as denied:
        await persist_denied_route(context=request_context, decision=denied.decision, reason_codes=(denied.code,))
        if _can_log_request(request_id):
            await _log_llm_runtime_event(event_type="llm_target_policy_denied",
                summary="Own-server streaming route denied before contact",
                details={"runtime_path": runtime_path, "provider": "own_server", "reason": denied.code},
                request_id=request_id)
        raise
    session = RouteReceiptSession(context=call.context)
    profile_id = call.decision.selected.profile.id
    request = GpuAdmissionRequest.from_inference_context(
        call.context,
        operation_id=stable_remote_inference_operation_id(call.context, profile_id=profile_id,
            fallback=str(call.decision.attempt_id or f"{call.context.request_id}:own_server")),
        uncertain_on_error=provider_uncertain_on_error(call.decision.selected.profile.provider_kind),
    )
    bind_accounting_profile(request.operation_id, profile_id)
    await prepare_bound_remote_inference(request, profile_id=profile_id)
    state = OwnServerStreamState()
    started = False

    async def admitted():
        nonlocal started
        session.attempt_started(call.decision, capability_proof_hashes=call.proof_hashes)
        started = True
        _note_provider_contact()
        async for delta in own_server_stream_transport(call, state):
            yield delta

    error_receipt = None
    broker_stream = get_remote_inference_admission_broker().stream(request, admitted)
    try:
        with bind_precontact_guard(lambda: own_server_precontact_reason(call)):
            try:
                async for delta in broker_stream:
                    yield delta
            except GeneratorExit:
                if not started:
                    raise
                # The consumer stopped reading: end the server stream and
                # drain it in this task so the lease releases normally.
                state.stop_requested = True
                try:
                    async for _delta in broker_stream:
                        pass
                except Exception as drained:
                    error_receipt = getattr(drained, "receipt", None)
                outcome_code = state.failure_code or "own_server_stream_cancelled"
                session.attempt_finished(outcome="failed", error_code=outcome_code, decision=call.decision,
                    degradation_code="own_server_output_not_adopted")
                await session.finalize(outcome="failed", degradation_codes=(outcome_code,))
                raise
    except GeneratorExit:
        raise
    except BaseException as error:
        if state.caller_cancelled and not isinstance(error, asyncio.CancelledError):
            error_receipt = getattr(error, "receipt", None)
            session.attempt_finished(outcome="failed", error_code="own_server_stream_cancelled",
                decision=call.decision, degradation_code="own_server_output_not_adopted")
            await session.finalize(outcome="failed", degradation_codes=("own_server_stream_cancelled",))
            raise asyncio.CancelledError() from error
        error_receipt = getattr(error, "receipt", None)
        if started:
            code = getattr(error, "code", None) if isinstance(error, OwnServerError) else "transport_failed"
            session.attempt_finished(outcome="failed", error_code=code or "transport_failed",
                decision=call.decision, degradation_code="transport_failed")
            await session.finalize(outcome="failed", degradation_codes=("own_server_transport_failed",))
        elif isinstance(error, Exception):
            await session.finalize_denied(decision=call.decision,
                reason_codes=("gpu_admission_rejected", f"gpu_admission_{getattr(error, 'code', 'failed')}"),
                fallback_reason_code="gpu_admission_rejected")
        raise
    finally:
        await _persist_bound_admission_receipt(request.operation_id, receipt=error_receipt, readback=True)
    if state.failure_code is not None:
        session.attempt_finished(outcome="failed", error_code=state.failure_code, decision=call.decision,
            degradation_code="own_server_output_not_adopted")
        await session.finalize(outcome="failed", degradation_codes=(state.failure_code,))
        raise OwnServerError(state.failure_code)
    session.attempt_finished(outcome="succeeded", error_code=None, decision=call.decision)
    await session.finalize(outcome="succeeded")
    if _can_log_request(request_id):
        await _log_llm_runtime_event(event_type="llm_primary_success",
            summary=f"Own-server stream succeeded via {call.body['model']}",
            details={"runtime_path": runtime_path, "runtime_profile": profile_id,
                "primary_model": str(call.body["model"]), "response_model": state.response_model,
                "used_fallback": False, "provider": "own_server", "streaming": True},
            request_id=request_id)


def _governed_preflight_target(
    target: dict[str, Any],
    request_context: Any | None,
) -> tuple[Any, Any]:
    if request_context is None:
        return None, None
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_governed_preflight_target_async(target, request_context))
    raise RuntimeError("governed synchronous inference must run outside an active event loop")


def _run_receipt_hook_sync(hook: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(hook)
    raise RuntimeError("governed synchronous receipt hooks require a worker thread")


def _new_route_receipt_session(request_context: Any | None) -> Any | None:
    if request_context is None:
        return None
    from src.model_fabric.hooks import RouteReceiptSession

    return RouteReceiptSession(context=request_context)


def _finalize_route_receipt_sync(
    session: Any,
    *,
    outcome: str,
    request_id: str | None,
    fallback_reason_code: str | None = None,
    degradation_codes: tuple[str, ...] = (),
) -> None:
    result = _run_receipt_hook_sync(
        session.finalize(
            outcome=outcome,
            fallback_reason_code=fallback_reason_code,
            degradation_codes=degradation_codes,
        )
    )
    if result is not None and getattr(session, "workload", None) is not None:
        from src.model_fabric.runtime_status import publish_receipt_persistence

        runtime_path = session.runtime_path
        if not runtime_path:
            raise RuntimeError("route receipt session is missing runtime-path identity")
        publish_receipt_persistence(
            runtime_path=runtime_path,
            status=str(getattr(result, "status", "degraded")),
            error_code=getattr(result, "error_code", None),
            receipt_id=str(getattr(result, "receipt_id", "unknown")),
        )
    if result is not None and not bool(getattr(result, "persisted", False)):
        _log_llm_runtime_event_sync(
            event_type="model_route_receipt_degraded",
            summary="Model route completed but its receipt was not durably persisted",
            details={"outcome": outcome, "error_code": getattr(result, "error_code", "receipt_persistence_failed")},
            request_id=request_id,
        )


def _persist_denied_route_sync(
    context: Any,
    decision: Any,
    reasons: tuple[str, ...],
    *,
    fallback_reason_code: str = "no_compliant_route",
) -> None:
    from src.model_fabric import persist_denied_route

    result = _run_receipt_hook_sync(
        persist_denied_route(
            context=context,
            decision=decision,
            reason_codes=reasons,
            fallback_reason_code=fallback_reason_code,
        )
    )
    if result is not None and not bool(getattr(result, "persisted", False)):
        _log_llm_runtime_event_sync(
            event_type="model_route_receipt_degraded",
            summary="Model route completed but its receipt was not durably persisted",
            details={"outcome": "denied", "error_code": getattr(result, "error_code", "receipt_persistence_failed")},
            request_id=getattr(context, "request_id", None),
        )


def _requires_sync_gpu_admission(context: Any | None) -> bool:
    """Return whether a sync completion carries the canonical broker contract."""
    if context is None:
        return False
    if isinstance(context, InferenceRequestContext):
        return True
    # Test doubles and transitional callers may still provide a context-like
    # object. Only a registered string route opts that object into admission;
    # malformed canonical contexts fail closed below once identified.
    runtime_path = getattr(context, "runtime_path", None)
    if not isinstance(runtime_path, str):
        return False
    from src.model_fabric.caller_context import is_canonical_inference_route

    return is_canonical_inference_route(runtime_path)


def _persist_sync_gpu_admission_denial(
    *,
    context: Any,
    decision: Any,
    reason_codes: tuple[str, ...],
) -> None:
    """Best-effort route denial persistence while preserving the admission error."""
    try:
        _persist_denied_route_sync(
            context,
            decision,
            reason_codes,
            fallback_reason_code="gpu_admission_rejected",
        )
    except Exception:
        # Admission remains fail-closed even when the optional persistence hook
        # is unavailable during shutdown or an isolated test.
        logger.warning("Failed to persist synchronous GPU admission denial", exc_info=True)


def _persist_bound_sync_admission_receipt(
    operation_id: str,
    *,
    receipt: Any | None = None,
    readback: bool = False,
) -> None:
    """Adopt a completed sync broker receipt into the bound durable job."""
    binding = current_remote_inference_receipt_binding()
    if binding is None:
        return
    persisted_receipt = receipt
    if persisted_receipt is None and readback:
        try:
            persisted_receipt = get_remote_inference_admission_broker().receipt_for(operation_id)
        except (AttributeError, KeyError):
            return
    if persisted_receipt is None:
        return
    _run_receipt_hook_sync(
        get_remote_inference_admission_broker().persist_receipt(
            persisted_receipt,
            repository=binding.repository,
            owner=binding.owner,
            fencing_token=binding.fencing_token,
        )
    )


def _execute_sync_with_gpu_admission(
    *,
    context: Any | None,
    decision: Any,
    operation_id: str,
    operation: Callable[[], Any],
) -> Any:
    """Run one blocking route callback under the shared one-GPU broker."""
    if not _requires_sync_gpu_admission(context):
        return operation()
    effective_operation_id = operation_id
    try:
        selected_profile = getattr(getattr(decision, "selected", None), "profile", None)
        profile_id = str(
            getattr(selected_profile, "id", None)
            or getattr(selected_profile, "model", None)
            or "unknown"
        )
        effective_operation_id = stable_remote_inference_operation_id(
            context,
            profile_id=profile_id,
            fallback=operation_id,
        )
        request = GpuAdmissionRequest.from_inference_context(
            context,
            operation_id=effective_operation_id,
            uncertain_on_error=provider_uncertain_on_error(
                getattr(getattr(getattr(decision, "selected", None), "profile", None), "provider_kind", "")
            ),
        )
        bind_accounting_profile(request.operation_id, profile_id)
        _run_receipt_hook_sync(
            prepare_bound_remote_inference(
                request,
                profile_id=profile_id,
            )
        )
    except (TypeError, ValueError) as error:
        reasons = ("gpu_admission_rejected", "gpu_admission_identity_conflict")
        _persist_sync_gpu_admission_denial(
            context=context,
            decision=decision,
            reason_codes=reasons,
        )
        raise GpuAdmissionIdentityError(
            "canonical synchronous inference requires a valid GPU admission owner context"
        ) from error
    try:
        result = get_remote_inference_admission_broker().execute_sync(request, operation)
    except GpuAdmissionError as error:
        _persist_bound_sync_admission_receipt(
            effective_operation_id,
            receipt=getattr(error, "receipt", None),
            readback=True,
        )
        # A post-callback deadline is an uncertain provider result, not a
        # zero-attempt admission denial.  Its blocked receipt keeps the active
        # lease held for reconciliation; the surrounding route receipt owns
        # the failed/uncertain outcome and must not record a second denial.
        if getattr(getattr(error, "receipt", None), "status", None) != "blocked":
            _persist_sync_gpu_admission_denial(
                context=context,
                decision=decision,
                reason_codes=(
                    "gpu_admission_rejected",
                    f"gpu_admission_{error.code}",
                ),
            )
        raise
    except GpuAdmissionIdentityError:
        _persist_sync_gpu_admission_denial(
            context=context,
            decision=decision,
            reason_codes=(
                "gpu_admission_rejected",
                "gpu_admission_identity_conflict",
            ),
        )
        raise
    except BaseException:
        # The broker can finalize a failed operation before the provider
        # exception escapes. Read back that terminal/uncertain receipt so a
        # durable caller never loses the provider outcome just because the
        # exception was not an admission error subtype.
        _persist_bound_sync_admission_receipt(effective_operation_id, readback=True)
        raise
    _persist_bound_sync_admission_receipt(effective_operation_id, readback=True)
    return result


def _reserved_output_tokens_from_kwargs(
    *,
    kwargs: dict[str, Any],
    fallback: int | None,
) -> int:
    value = kwargs.get("max_tokens", fallback)
    if value is None:
        value = settings.model_max_tokens
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return max(int(settings.model_max_tokens), 0)


def _messages_for_local_target(
    messages: list[Any],
    *,
    target: dict[str, Any],
    runtime_path: str,
    reserved_output_tokens: int,
) -> list[Any]:
    profile = target.get("profile")
    if not is_local_runtime_profile(str(profile) if profile else None):
        return messages
    profile_max_tokens = _local_runtime_profile_max_tokens(str(profile) if profile else None)
    if profile_max_tokens is not None:
        reserved_output_tokens = min(reserved_output_tokens, profile_max_tokens)
    compacted, _receipt = compact_messages_for_local_runtime(
        list(messages),
        runtime_path=runtime_path,
        runtime_profile=str(profile or "local"),
        reserved_output_tokens=reserved_output_tokens,
        session_id=get_current_session_id(),
    )
    return compacted


def _register_request(request_id: str) -> None:
    with _runtime_request_lock:
        _runtime_requests[request_id] = False


def _start_request_deadline(request_id: str, timeout_seconds: float) -> None:
    """Record the caller's deadline at the instant its own timeout starts."""
    with _runtime_request_lock:
        if request_id in _runtime_requests:
            _runtime_request_deadlines[request_id] = monotonic() + max(float(timeout_seconds), 0.0)


def _mark_request_timed_out(request_id: str) -> None:
    with _runtime_request_lock:
        if request_id in _runtime_requests:
            _runtime_requests[request_id] = True


def _finish_request(request_id: str) -> None:
    with _runtime_request_lock:
        _runtime_requests.pop(request_id, None)
        _runtime_request_deadlines.pop(request_id, None)
        _runtime_request_contacts.discard(request_id)


def _note_provider_contact() -> None:
    """Record that the bound chat request is about to reach a provider transport."""
    request_id = _current_llm_request_id()
    if request_id is None:
        return
    with _runtime_request_lock:
        if request_id in _runtime_requests:
            _runtime_request_contacts.add(request_id)


def request_provider_contacted(request_id: str | None) -> bool:
    """Return whether any model call of this registered request reached a transport.

    A later route denial in the same agent turn is then a mid-turn block, not a
    preflight refusal with no provider contact.
    """
    if request_id is None:
        return False
    with _runtime_request_lock:
        return request_id in _runtime_request_contacts


def _route_denial_error(denial_reasons: list[str], last_error: Exception) -> NoCompliantModelRouteError:
    """Build the zero-contact denial, keeping an accounting refusal's reason.

    Accounting refuses before the transport callback runs, so the attempt is
    still a no-contact denial; carrying its code lets operator surfaces name the
    actual recovery (for example an unreviewed provider overrun).
    """
    from src.workflows.inference_accounting import InferenceAccountingError

    reasons = tuple(denial_reasons)
    if not reasons and isinstance(last_error, InferenceAccountingError):
        error = NoCompliantModelRouteError((last_error.code,))
        error.__cause__ = last_error
        return error
    return NoCompliantModelRouteError(reasons)


def _can_log_request(request_id: str | None) -> bool:
    if request_id is None:
        return True
    with _runtime_request_lock:
        timed_out = _runtime_requests.get(request_id)
        deadline = _runtime_request_deadlines.get(request_id)
    if timed_out is None:
        return False
    # The worker thread judges lateness against the caller's own deadline: the
    # caller's loop may mark the timeout only after the worker has returned.
    return not timed_out and (deadline is None or monotonic() < deadline)


def set_current_llm_request_id(request_id: str) -> contextvars.Token[str | None]:
    """Bind an LLM runtime request id to the current context."""
    return _runtime_request_id_var.set(request_id)


def reset_current_llm_request_id(token: contextvars.Token[str | None]) -> None:
    """Restore the previous LLM runtime request id for the current context."""
    _runtime_request_id_var.reset(token)


def get_current_llm_request_id() -> str | None:
    """Return the active LLM runtime request id bound to the current context."""
    return _runtime_request_id_var.get()


def _current_llm_request_id() -> str | None:
    return _runtime_request_id_var.get()


async def _log_llm_runtime_event(
    *,
    event_type: str,
    summary: str,
    details: dict[str, Any],
    session_id: str | None = None,
    request_id: str | None = None,
) -> None:
    event_details = dict(details)
    effective_request_id = request_id or _current_llm_request_id()
    effective_session_id = session_id if session_id is not None else get_current_session_id()
    if effective_request_id and "request_id" not in event_details:
        event_details["request_id"] = effective_request_id
    try:
        await audit_repository.log_event(
            session_id=effective_session_id,
            event_type=event_type,
            actor="system",
            tool_name="llm_runtime",
            risk_level="low",
            policy_mode="full",
            summary=summary,
            details=event_details,
        )
    except Exception:
        logger.debug("Failed to record LLM runtime audit event", exc_info=True)


def _log_llm_runtime_event_sync(
    *,
    event_type: str,
    summary: str,
    details: dict[str, Any],
    request_id: str | None = None,
) -> None:
    session_id = get_current_session_id()
    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(_log_llm_runtime_event(
                event_type=event_type,
                summary=summary,
                details=details,
                session_id=session_id,
                request_id=request_id,
            ))
            return

        track_task(_log_llm_runtime_event(
            event_type=event_type,
            summary=summary,
            details=details,
            session_id=session_id,
            request_id=request_id,
        ), name=f"llm_runtime_audit:{event_type}")
    except Exception:
        logger.debug("Failed to run LLM runtime audit logger", exc_info=True)


class FallbackLiteLLMModel(BaseLiteLLMModel):
    """LiteLLM model wrapper that retries via the configured fallback model."""

    def __init__(
        self,
        model_id: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        custom_role_conversions: dict[str, str] | None = None,
        flatten_messages_as_text: bool | None = None,
        runtime_profile: str | None = None,
        runtime_path: str | None = None,
        **kwargs,
    ):
        self._runtime_profile = runtime_profile or "default"
        self._runtime_path = runtime_path
        self._seraph_max_tokens = kwargs.get("max_tokens")
        self._seraph_transport_options = _transport_options(dict(kwargs))
        super().__init__(
            model_id=model_id,
            api_base=api_base,
            api_key=api_key,
            custom_role_conversions=custom_role_conversions,
            flatten_messages_as_text=flatten_messages_as_text,
            **kwargs,
        )
        self._fallback_models: tuple[BaseLiteLLMModel, ...] = ()
        self._fallback_model: BaseLiteLLMModel | None = None
        fallback_kwargs = dict(kwargs)
        fallback_kwargs.pop("runtime_path", None)
        if flatten_messages_as_text is not None:
            fallback_kwargs["flatten_messages_as_text"] = flatten_messages_as_text

        fallback_models: list[BaseLiteLLMModel] = []
        for target in _fallback_targets(
            primary_model_id=self.model_id,
            primary_api_base=self.api_base,
            primary_api_key=self.api_key,
            primary_profile=self._runtime_profile,
            runtime_path=self._runtime_path,
        ):
            target_kwargs = {
                **fallback_kwargs,
                **dict(target.get("options") or {}),
            }
            # BaseLiteLLMModel is retained only as the transitional, ungoverned
            # completion transport.  Its model id must remain the provider-
            # prefixed routing label expected by LiteLLM.  Governed requests do
            # not trust this value: they resolve the canonical profile and use
            # profile.model when finalizing and proving the transport body.
            fallback_profile = _provider_profile(str(target.get("profile") or ""))
            legacy_model_id = (
                fallback_profile.routing_model
                if fallback_profile is not None and fallback_profile.routing_model
                else str(target["model_id"])
            )
            fallback_model = BaseLiteLLMModel(
                model_id=legacy_model_id,
                api_base=target["api_base"] or None,
                api_key=target["api_key"] or None,
                custom_role_conversions=custom_role_conversions,
                **target_kwargs,
            )
            setattr(fallback_model, "runtime_profile", target.get("profile"))
            setattr(fallback_model, "runtime_source", target.get("source"))
            setattr(fallback_model, "runtime_options", dict(target.get("options") or {}))
            fallback_models.append(fallback_model)

        self._fallback_models = tuple(fallback_models)
        self._fallback_model = self._fallback_models[0] if self._fallback_models else None

    def _provider_messages(self, messages: list[Any]) -> list[dict[str, Any]]:
        """The governed body's messages.

        Agent memory is prepared as smolagents' ``LiteLLMModel`` would send it.
        Plain OpenAI-style message dicts from direct callers (mail reply,
        calendar, repository iteration) are sent unchanged, byte for byte.
        """
        if not _is_agent_memory(messages):
            return [_openai_message_payload(message) for message in messages]
        return [
            _openai_message_payload(message)
            for message in _provider_chat_messages(
                messages,
                role_conversions=self.custom_role_conversions,
                flatten_messages_as_text=bool(self.flatten_messages_as_text),
            )
        ]

    def prepare_repository_iteration_transport(self, messages, *, response_format, max_tokens):
        """Prepare the exact NEAR TEE repository iteration body without contact (#1184).

        Preparation grants no dispatch authority. The capability's source
        owner stages and consents these bytes; the NEAR sync path verifies
        its sealed binding against the actual final body and target before
        broker admission. The body is the one ``generate`` sends for these
        messages on the NEAR TEE text slot serving ``strategist_agent``
        (same temperature and output bound); OpenRouter is never a target.
        """
        if (self._runtime_path != "strategist_agent"
                or type(max_tokens) is not int or not 1 <= max_tokens <= 4096):
            raise PermissionError("fixed governed repository strategist route required")
        # The governed text slot serving the route: NEAR TEE or, under
        # ADR-040, the operator's own server (same body, its own target).
        near_controls = (_near_tee_runtime_controls("strategist_agent")
            or _own_server_runtime_controls("strategist_agent"))
        if not near_controls:
            from src.model_fabric.near_tee_vertical import repository_repair_route_block
            raise PermissionError(repository_repair_route_block() or "near_tee_slot_unconfigured")
        temperature, output_limit = self._near_tee_turn_controls({}, near_controls)
        if output_limit > max_tokens:
            raise PermissionError("repository strategist output bound exceeds the consented maximum")
        from src.model_fabric.near_tee_vertical import repository_iteration_near_transport
        prepared = repository_iteration_near_transport(self._provider_messages(messages),
            temperature=temperature, max_tokens=output_limit,
            response_format=_transport_json_value(response_format))
        return {"body": prepared["body"], "route_digest": prepared["route_digest"]}

    def _near_tee_turn_controls(self, kwargs: dict[str, Any], near_controls: dict[str, Any]) -> tuple[float, int]:
        """``(temperature, max_tokens)`` ``generate`` hands a NEAR TEE turn."""
        temperature = kwargs.get("temperature", dict(getattr(self, "kwargs", {}) or {}).get("temperature"))
        reserved = _reserved_output_tokens_from_kwargs(kwargs=kwargs, fallback=getattr(self, "_seraph_max_tokens", None))
        return (float(settings.model_temperature if temperature is None else temperature),
            min(reserved, int(near_controls["output_limit"])))

    def generate(
        self,
        messages,
        stop_sequences=None,
        response_format=None,
        tools_to_call_from=None,
        **kwargs,
    ):
        assert_runtime_not_revoked()
        request_context = kwargs.pop("request_context", None)
        primary_model = self.model_id
        reject_legacy_external_agent_model(primary_model)
        runtime_path = self._runtime_path or "agent_generate"
        # A usable NEAR TEE slot shapes the call whether or not the caller
        # supplied its context; retired OpenRouter controls never do.
        near_controls = (_near_tee_runtime_controls(runtime_path)
            if request_context is None or _near_tee_context(request_context) else None)
        # ADR-040: a usable own-server slot shapes the turn the same way.
        own_controls = (_own_server_runtime_controls(runtime_path)
            if not near_controls and (request_context is None or _own_server_context(request_context)) else None)
        # The context timeout: the NEAR TEE slot timeout plus its reserved
        # billing window, or the own-server slot timeout alone (no billing).
        slot_timeout_seconds = (float(own_controls["timeout_seconds"]) if own_controls
            else float(near_controls["timeout_seconds"]) + 16.0 if near_controls else None)
        if own_controls:
            near_controls = own_controls
        # A usable NEAR TEE slot owns the route; retired OpenRouter controls never apply.
        runtime_controls = {} if near_controls else _openrouter_runtime_controls(self._runtime_profile)
        if runtime_controls:
            kwargs["temperature"] = float(runtime_controls["temperature"])
            kwargs["max_tokens"] = min(
                int(kwargs.get("max_tokens", getattr(self, "_seraph_max_tokens", 1) or 1)),
                int(runtime_controls["output_limit"]),
            )
            kwargs["timeout"] = float(runtime_controls["timeout_seconds"])
            primary_model = _profile_model_id(self._runtime_profile)
        reserved_output_tokens = _reserved_output_tokens_from_kwargs(
            kwargs=kwargs,
            fallback=getattr(self, "_seraph_max_tokens", None),
        )
        if near_controls:
            # ADR-035: the NEAR TEE slot's own output bound caps the agent turn.
            reserved_output_tokens = min(reserved_output_tokens, near_controls["output_limit"])
        if request_context is None:
            from src.model_fabric.caller_context import (
                build_canonical_inference_context,
                is_canonical_inference_route,
            )
            from src.model_fabric.contracts import ModelCapability

            if is_canonical_inference_route(runtime_path):
                principal = get_current_trust_principal()
                if principal is None:
                    raise PermissionError("canonical agent inference requires explicit runtime principal")
                extra_capabilities = []
                if tools_to_call_from:
                    extra_capabilities.append(ModelCapability.TOOL_USE)
                if response_format is not None:
                    extra_capabilities.append(ModelCapability.STRUCTURED_OUTPUT)
                from src.model_fabric.retirement import retired_as_route_error
                with retired_as_route_error():
                    request_context = build_canonical_inference_context(
                    runtime_path,
                    payload={
                        "messages": _transport_json_value(messages),
                        "tools": _transport_json_value(tools_to_call_from),
                        "response_format": _transport_json_value(response_format),
                        "options": _transport_json_value(kwargs),
                    },
                    output_tokens=reserved_output_tokens,
                    timeout_seconds=(
                        float(runtime_controls["timeout_seconds"])
                        if runtime_controls
                        else slot_timeout_seconds
                        if slot_timeout_seconds is not None
                        else float(settings.agent_chat_timeout)
                    ),
                    principal=principal,
                    session_id=principal.session_id,
                    job_id=principal.job_id,
                    extra_capabilities=tuple(extra_capabilities),
                )
            else:
                # An unregistered route has no caller-owned authority
                # envelope and must not fall through to raw LiteLLM transport
                # during the OpenRouter-only phase.
                if bool(getattr(settings, "openrouter_provider_only", True)):
                    raise PermissionError(
                        "active OpenRouter-only inference requires a registered canonical runtime path"
                    )
        request_id = _current_llm_request_id()
        if _own_server_context(request_context):
            # ADR-040: the chat agent's tool turns on the operator's own
            # server; no other provider, slot or model is consulted.
            temperature = kwargs.get("temperature", dict(getattr(self, "kwargs", {}) or {}).get("temperature"))
            tools = _transport_json_value(tools_to_call_from) if tools_to_call_from else None
            return _own_server_completion_sync(
                messages=self._provider_messages(messages),
                temperature=float(settings.model_temperature if temperature is None else temperature),
                max_tokens=reserved_output_tokens,
                request_context=request_context,
                request_id=request_id,
                runtime_path=runtime_path,
                tools=tools,
                tool_choice="required" if tools else None,
                stop=list(stop_sequences) if stop_sequences else None,
                response_format=_transport_json_value(response_format) if response_format is not None else None,
                agent=True,
            )
        if _near_tee_context(request_context):
            # ADR-035 PR3c: the chat agent's tool turns use the NEAR TEE text
            # slot only; no OpenRouter target and no fallback is consulted.
            temperature = kwargs.get("temperature", dict(getattr(self, "kwargs", {}) or {}).get("temperature"))
            tools = _transport_json_value(tools_to_call_from) if tools_to_call_from else None
            return _near_tee_completion_sync(
                messages=self._provider_messages(messages),
                temperature=float(settings.model_temperature if temperature is None else temperature),
                max_tokens=reserved_output_tokens,
                request_context=request_context,
                request_id=request_id,
                runtime_path=runtime_path,
                tools=tools,
                # As the governed OpenRouter path: a tool-calling turn must
                # answer with a tool call (``final_answer`` included).
                tool_choice="required" if tools else None,
                stop=list(stop_sequences) if stop_sequences else None,
                response_format=_transport_json_value(response_format) if response_format is not None else None,
                agent=True,
            )
        # #1184: consented code egress goes only to its exact NEAR TEE
        # request; no other provider target may carry it.
        _refuse_bound_near_tee_egress()
        primary_target = {
            "model_id": primary_model,
            "api_base": self.api_base,
            "api_key": self.api_key,
            "profile": self._runtime_profile,
            "source": "primary",
            "options": dict(self._seraph_transport_options),
        }
        fallback_targets = [
            {
                "model_id": fallback_model.model_id,
                "api_base": fallback_model.api_base,
                "api_key": fallback_model.api_key,
                "model": fallback_model,
                "profile": getattr(fallback_model, "runtime_profile", None),
                "source": getattr(fallback_model, "runtime_source", "fallback_chain"),
                "options": dict(getattr(fallback_model, "runtime_options", {}) or {}),
            }
            for fallback_model in self._fallback_models
        ]
        ordered_targets = _ordered_candidate_targets(
            primary_target=primary_target,
            fallback_targets=fallback_targets,
            runtime_path=runtime_path,
        )
        for target in ordered_targets:
            reject_legacy_external_agent_model(target.get("model_id"))
        primary_unhealthy = not _is_target_healthy(
            model_id=primary_model,
            api_base=self.api_base,
            api_key=self.api_key,
        )
        selected_target = ordered_targets[0]
        rerouted = selected_target["source"] != "primary"
        rerouted_due_to_policy = rerouted and not primary_unhealthy

        if _can_log_request(request_id):
            _log_llm_runtime_event_sync(
                event_type="llm_routing_decision",
                summary=(
                    f"Agent model routing selected "
                    f"{selected_target['model_id']}"
                ),
                details=_build_routing_decision_details(
                    runtime_path=runtime_path,
                    runtime_profile=self._runtime_profile,
                    primary_model=primary_model,
                    primary_api_base=self.api_base,
                    primary_api_key=self.api_key,
                    primary_profile=self._runtime_profile,
                    ordered_targets=ordered_targets,
                    rerouted=rerouted,
                    rerouted_due_to_policy=rerouted_due_to_policy,
                ),
                request_id=request_id,
            )

        if rerouted and _can_log_request(request_id):
            _log_llm_runtime_event_sync(
                event_type="llm_target_rerouted",
                summary=(
                    f"Agent model generate rerouted from {primary_model} "
                    f"to {selected_target['model_id']}"
                ),
                details={
                    "runtime_path": runtime_path,
                    "primary_model": primary_model,
                    "rerouted_model": selected_target["model_id"],
                    "rerouted_profile": selected_target.get("profile"),
                    "reroute_reason": "policy_guardrails" if rerouted_due_to_policy else "unhealthy_primary",
                    "unhealthy_models": [primary_model] if primary_unhealthy else [],
                    "cooldown_seconds": _target_cooldown_seconds() if primary_unhealthy else 0,
                },
                request_id=request_id,
            )

        primary_attempted = False
        primary_error: Exception | None = None
        attempted_fallback_models: list[str] = []
        fallback_errors: list[dict[str, str]] = []

        last_error: Exception = RuntimeError("No fallback targets available")

        attempt_targets = _attemptable_targets(
            ordered_targets,
            max_retries=getattr(get_remote_inference_admission_broker(), "max_retries", None),
        )
        receipt_session = _new_route_receipt_session(request_context)
        governed_attempted = False
        denied_decision = None
        denial_reasons: list[str] = []
        primary_preflight_rejected = False

        for index, target in enumerate(attempt_targets):
            assert_runtime_not_revoked()
            reject_legacy_external_agent_model(target.get("model_id"))
            is_primary = target["source"] == "primary"
            if _openrouter_retired_target(target):
                # ADR-035: zero OpenRouter contact on governed and legacy
                # targets alike; a retired target is a precontact denial with
                # no fallback to another provider.
                from src.model_fabric.retirement import OPENROUTER_RETIRED_REASON
                if is_primary:
                    primary_preflight_rejected = True
                denial_reasons.append(OPENROUTER_RETIRED_REASON)
                last_error = NoCompliantModelRouteError((OPENROUTER_RETIRED_REASON,))
                continue
            route_attempt_started = False
            try:
                target_messages = _messages_for_local_target(
                    messages,
                    target=target,
                    runtime_path=runtime_path,
                    reserved_output_tokens=reserved_output_tokens,
                )
                effective_temperature = kwargs.get(
                    "temperature",
                    dict(getattr(self, "kwargs", {}) or {}).get("temperature"),
                )
                additional_fields = {}
                if stop_sequences:
                    additional_fields["stop"] = list(stop_sequences)
                if response_format is not None:
                    additional_fields["response_format"] = _transport_json_value(response_format)
                if tools_to_call_from:
                    additional_fields["tools"] = _transport_json_value(tools_to_call_from)
                    # As smolagents' LiteLLMModel: a tool-calling agent turn must
                    # answer with a tool call (``final_answer`` included).
                    additional_fields["tool_choice"] = "required"
                transport_body = finalized_openai_compatible_body(
                    model_id=_target_transport_model(target),
                    messages=self._provider_messages(target_messages),
                    options=_transport_json_value(dict(target.get("options") or {})),
                    temperature=effective_temperature,
                    max_tokens=reserved_output_tokens,
                    additional_fields=additional_fields,
                )
                from src.workflows.repo_repair_source import verify_repository_iteration_transport_body
                verify_repository_iteration_transport_body(transport_body, target=target,
                    runtime_path=runtime_path)
                governed_context = request_context
                if request_context is not None:
                    from src.model_fabric import bind_final_inference_payload

                    governed_context = bind_final_inference_payload(request_context, transport_body)
                route_decision, proof_hashes = _governed_preflight_target(target, governed_context)
                if request_context is not None and (
                    route_decision is None or not route_decision.allowed
                ):
                    if is_primary:
                        primary_preflight_rejected = True
                    denied_decision = route_decision
                    denial_reasons.extend(
                        rejection.reason_code
                        for rejection in getattr(route_decision, "rejections", ())
                    )
                    continue
                admission_operation_id = (
                    getattr(route_decision, "attempt_id", None)
                    or f"{getattr(governed_context, 'request_id', request_id)}:{target.get('profile') or target['model_id']}"
                )
                if is_primary:
                    primary_attempted = True

                    def invoke_primary_transport() -> tuple[Any, Any]:
                        nonlocal governed_attempted, route_attempt_started
                        if receipt_session is not None:
                            receipt_session.attempt_started(
                                route_decision,
                                capability_proof_hashes=proof_hashes,
                            )
                            route_attempt_started = True
                        governed_attempted = request_context is not None
                        _note_provider_contact()
                        if governed_context is not None:
                            governed_response, raw_payload = _governed_openai_chat_completion(
                                decision=route_decision,
                                context=governed_context,
                                body=transport_body,
                                api_key=target.get("api_key"),
                            )
                            return (
                                _governed_agent_chat_message(
                                    governed_response,
                                    raw=raw_payload,
                                    stop_sequences=stop_sequences,
                                ),
                                raw_payload,
                            )
                        return (
                            BaseLiteLLMModel.generate(
                                self,
                                target_messages,
                                stop_sequences=stop_sequences,
                                response_format=response_format,
                                tools_to_call_from=tools_to_call_from,
                                **kwargs,
                            ),
                            None,
                        )

                    response, raw_payload = _execute_sync_with_gpu_admission(
                        context=governed_context,
                        decision=route_decision,
                        operation_id=str(admission_operation_id),
                        operation=invoke_primary_transport,
                    )
                    _mark_target_succeeded(
                        model_id=primary_model,
                        api_base=self.api_base,
                        api_key=self.api_key,
                    )
                    if _can_log_request(request_id):
                        details = {
                            "runtime_path": runtime_path,
                            "primary_model": primary_model,
                            "used_fallback": False,
                        }
                        if attempted_fallback_models:
                            details["attempted_fallback_models"] = attempted_fallback_models
                            details["fallback_attempts"] = len(attempted_fallback_models)
                        _log_llm_runtime_event_sync(
                            event_type="llm_primary_success",
                            summary=f"Primary agent model generate succeeded via {primary_model}",
                            details=details,
                            request_id=request_id,
                        )
                    if receipt_session is not None:
                        receipt_session.attempt_finished(
                            outcome="succeeded",
                            error_code=None,
                            decision=route_decision,
                            usage=_token_usage_from_payload(raw_payload) if governed_context is not None else None,
                        )
                        _finalize_route_receipt_sync(
                            receipt_session,
                            outcome="succeeded",
                            request_id=request_id,
                        )
                    return response

                fallback_model = target["model"]
                attempted_fallback_models.append(fallback_model.model_id)

                def invoke_fallback_transport() -> tuple[Any, Any]:
                    nonlocal governed_attempted, route_attempt_started
                    if receipt_session is not None:
                        receipt_session.attempt_started(
                            route_decision,
                            capability_proof_hashes=proof_hashes,
                        )
                        route_attempt_started = True
                    governed_attempted = request_context is not None
                    _note_provider_contact()
                    if governed_context is not None:
                        governed_response, raw_payload = _governed_openai_chat_completion(
                            decision=route_decision,
                            context=governed_context,
                            body=transport_body,
                            api_key=target.get("api_key"),
                        )
                        return (
                            _governed_agent_chat_message(
                                governed_response,
                                raw=raw_payload,
                                stop_sequences=stop_sequences,
                            ),
                            raw_payload,
                        )
                    return (
                        fallback_model.generate(
                            target_messages,
                            stop_sequences=stop_sequences,
                            response_format=response_format,
                            tools_to_call_from=tools_to_call_from,
                            **kwargs,
                        ),
                        None,
                    )

                response, raw_payload = _execute_sync_with_gpu_admission(
                    context=governed_context,
                    decision=route_decision,
                    operation_id=str(admission_operation_id),
                    operation=invoke_fallback_transport,
                )
                _mark_target_succeeded(
                    model_id=fallback_model.model_id,
                    api_base=fallback_model.api_base,
                    api_key=fallback_model.api_key,
                )
                if _can_log_request(request_id):
                    details = {
                        "runtime_path": runtime_path,
                        "primary_model": primary_model,
                        "fallback_model": fallback_model.model_id,
                        "attempted_fallback_models": attempted_fallback_models,
                        "fallback_attempts": len(attempted_fallback_models),
                        "used_fallback": True,
                        "primary_attempted": primary_attempted,
                    }
                    if primary_error is not None:
                        details["primary_error"] = _safe_error(primary_error)
                    if rerouted and primary_unhealthy:
                        details["rerouted_from_unhealthy_primary"] = True
                    if rerouted_due_to_policy:
                        details["rerouted_from_policy_guardrails"] = True
                    _log_llm_runtime_event_sync(
                        event_type="llm_fallback_success",
                        summary=f"Fallback agent model generate succeeded via {fallback_model.model_id}",
                        details=details,
                        request_id=request_id,
                    )
                if receipt_session is not None and route_attempt_started:
                    receipt_session.attempt_finished(
                        outcome="succeeded",
                        error_code=None,
                        decision=route_decision,
                        usage=_token_usage_from_payload(raw_payload) if governed_context is not None else None,
                        degradation_code=(
                            "preflight_fallback" if primary_preflight_rejected else "fallback_used"
                        ),
                    )
                    _finalize_route_receipt_sync(
                        receipt_session,
                        outcome="succeeded",
                        request_id=request_id,
                        fallback_reason_code=(
                            "primary_preflight_rejected"
                            if primary_preflight_rejected
                            else "primary_transport_failed"
                        ),
                        degradation_codes=(
                            "preflight_fallback" if primary_preflight_rejected else "fallback_used",
                        ),
                    )
                return response
            except RuntimeRevokedError:
                # Revocation is a terminal authority decision; never route a
                # revoked request through a fallback target.
                raise
            except GpuAdmissionError as error:
                if receipt_session is not None and route_attempt_started:
                    receipt_session.attempt_finished(
                        outcome="failed",
                        error_code=f"gpu_admission_{error.code}",
                        decision=route_decision,
                        degradation_code="gpu_admission_rejected",
                    )
                    _finalize_route_receipt_sync(
                        receipt_session,
                        outcome="failed",
                        request_id=request_id,
                        fallback_reason_code="gpu_admission_rejected",
                        degradation_codes=(
                            "gpu_admission_rejected",
                            f"gpu_admission_{error.code}",
                        ),
                    )
                raise
            except GpuAdmissionIdentityError:
                # Identity validation and operation conflicts are admission
                # denials; the helper has already attempted a zero-attempt
                # receipt, and no fallback candidate may run.
                raise
            except Exception as error:
                if receipt_session is not None and route_attempt_started:
                    receipt_session.attempt_finished(
                        outcome="failed",
                        error_code="transport_failed",
                        decision=route_decision,
                        degradation_code="transport_failed",
                    )
                from src.model_fabric.accounting import current_repository_iteration_accounting_witness
                if current_repository_iteration_accounting_witness() is not None:
                    if receipt_session is not None and governed_attempted:
                        _finalize_route_receipt_sync(receipt_session, outcome="failed",
                            request_id=request_id,
                            degradation_codes=("repository_iteration_transport_blocked",))
                    # The original capability iteration owns one exact body
                    # and route; no second target inherits its source consent.
                    raise
                last_error = error
                if is_primary:
                    primary_error = error
                    _mark_target_failed(
                        model_id=primary_model,
                        api_base=self.api_base,
                        api_key=self.api_key,
                        error=error,
                    )
                else:
                    fallback_model = target["model"]
                    _mark_target_failed(
                        model_id=fallback_model.model_id,
                        api_base=fallback_model.api_base,
                        api_key=fallback_model.api_key,
                        error=error,
                    )
                    fallback_errors.append(
                        {
                            "model": fallback_model.model_id,
                            "error": _safe_error(error),
                        }
                    )
                if index + 1 < len(attempt_targets):
                    logger.warning(
                        "LLM generate failed for %s, retrying with %s",
                        target["model_id"],
                        attempt_targets[index + 1]["model_id"],
                        exc_info=True,
                    )

        if request_context is not None and not governed_attempted:
            _persist_denied_route_sync(
                request_context,
                denied_decision,
                tuple(denial_reasons or ("no_compliant_route",)),
            )
            last_error = _route_denial_error(denial_reasons, last_error)
        if receipt_session is not None and governed_attempted:
            _finalize_route_receipt_sync(
                receipt_session,
                outcome="failed",
                request_id=request_id,
                degradation_codes=("all_transports_failed",),
            )
        if attempted_fallback_models and _can_log_request(request_id):
            details = {
                "runtime_path": runtime_path,
                "primary_model": primary_model,
                "fallback_model": attempted_fallback_models[-1],
                "attempted_fallback_models": attempted_fallback_models,
                "fallback_attempts": len(attempted_fallback_models),
                "used_fallback": True,
                "fallback_error": _safe_error(last_error),
                "fallback_errors": fallback_errors,
                "primary_attempted": primary_attempted,
            }
            if primary_error is not None:
                details["primary_error"] = _safe_error(primary_error)
            if rerouted and primary_unhealthy:
                details["rerouted_from_unhealthy_primary"] = True
            if rerouted_due_to_policy:
                details["rerouted_from_policy_guardrails"] = True
            _log_llm_runtime_event_sync(
                event_type="llm_fallback_failure",
                summary=f"Fallback agent model generate failed via {attempted_fallback_models[-1]}",
                details=details,
                request_id=request_id,
            )
        elif primary_error is not None and _can_log_request(request_id):
            _log_llm_runtime_event_sync(
                event_type="llm_primary_failure",
                summary=f"Primary agent model generate failed via {primary_model}",
                details={
                    "runtime_path": runtime_path,
                    "primary_model": primary_model,
                    "used_fallback": False,
                    "error": _safe_error(primary_error),
                },
                request_id=request_id,
            )
        raise last_error


def _refuse_bound_near_tee_egress() -> None:
    """Refuse a non-NEAR-TEE provider call made under a consented egress binding.

    The binding (#1184) admits only its exact NEAR TEE request; every other
    provider entry point refuses with the binding's stable code before any
    reservation or contact (#1195).
    """
    from src.model_fabric.near_tee_egress import current_near_tee_egress_binding
    if (egress_binding := current_near_tee_egress_binding()) is not None:
        raise PermissionError(egress_binding.refusal_code)


def completion_with_fallback_sync(
    *,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    model_id: str | None = None,
    request_id: str | None = None,
    runtime_path: str = "completion",
    profile: str | None = None,
    local_runtime_only: bool = False,
    request_context: Any | None = None,
):
    """Execute a completion with governed canonical or transitional legacy routing."""
    import litellm

    assert_runtime_not_revoked()
    resolved_profile = resolve_runtime_profile(runtime_path=runtime_path, profile=profile)
    runtime_controls = _openrouter_runtime_controls(resolved_profile)
    effective_temperature = (
        float(runtime_controls["temperature"])
        if runtime_controls
        else float(temperature)
    )
    effective_max_tokens = (
        min(int(max_tokens), int(runtime_controls["output_limit"]))
        if runtime_controls
        else int(max_tokens)
    )
    effective_timeout = (
        float(runtime_controls["timeout_seconds"])
        if runtime_controls
        else float(settings.agent_chat_timeout)
    )
    if request_context is None:
        from src.model_fabric.caller_context import (
            build_canonical_inference_context,
            is_canonical_inference_route,
        )

        if is_canonical_inference_route(runtime_path):
            principal = get_current_trust_principal()
            if principal is None:
                raise PermissionError("canonical completion requires explicit runtime principal")
            from src.model_fabric.retirement import retired_as_route_error
            with retired_as_route_error():
                request_context = build_canonical_inference_context(
                runtime_path,
                payload={
                    "messages": _transport_json_value(messages),
                    "temperature": effective_temperature,
                    "max_tokens": effective_max_tokens,
                    "requested_model": model_id,
                    "requested_profile": profile,
                },
                output_tokens=effective_max_tokens,
                timeout_seconds=effective_timeout,
                principal=principal,
                session_id=principal.session_id,
                job_id=principal.job_id,
            )
        else:
            if bool(getattr(settings, "openrouter_provider_only", True)):
                raise PermissionError(
                    "active OpenRouter-only inference requires a registered canonical runtime path"
                )

    if _own_server_context(request_context):
        try:
            return _own_server_completion_sync(
                messages=messages,
                temperature=float(temperature),
                max_tokens=int(max_tokens),
                request_context=request_context,
                request_id=request_id,
                runtime_path=runtime_path,
            )
        finally:
            if request_id is not None:
                _finish_request(request_id)

    if _near_tee_context(request_context):
        try:
            return _near_tee_completion_sync(
                messages=messages,
                temperature=float(temperature),
                max_tokens=int(max_tokens),
                request_context=request_context,
                request_id=request_id,
                runtime_path=runtime_path,
            )
        finally:
            if request_id is not None:
                _finish_request(request_id)

    try:
        # #1184/#1195: consented code egress goes only to its exact NEAR TEE
        # request; no legacy or fallback target may carry it.
        _refuse_bound_near_tee_egress()
        primary_kwargs = build_completion_kwargs(
            messages=messages,
            temperature=effective_temperature,
            max_tokens=effective_max_tokens,
            model_id=model_id,
            runtime_path=runtime_path,
            profile=profile,
        )
        primary_model = _safe_model_name(primary_kwargs)
        reject_legacy_external_agent_model(primary_model)
        primary_target = {
            "model_id": primary_model,
            "api_base": primary_kwargs.get("api_base"),
            "api_key": primary_kwargs.get("api_key"),
            "profile": resolved_profile,
            "source": "primary",
            "options": _transport_options(primary_kwargs),
        }
        fallback_targets = _fallback_targets(
            primary_model_id=primary_model,
            primary_api_base=primary_kwargs.get("api_base"),
            primary_api_key=primary_kwargs.get("api_key"),
            primary_profile=resolved_profile,
            runtime_path=runtime_path,
            profile=profile,
        )
        if local_runtime_only:
            allowed_fallback_targets: list[dict[str, Any]] = []
            for target in [primary_target, *fallback_targets]:
                decision = _strict_local_inference_decision(
                    target,
                    messages=messages,
                    runtime_path=runtime_path,
                )
                if decision.allowed:
                    if target is not primary_target:
                        allowed_fallback_targets.append(target)
                    continue
                if _can_log_request(request_id):
                    _log_llm_runtime_event_sync(
                        event_type="llm_target_policy_denied",
                        summary=f"Strict-local inference denied {target['model_id']}",
                        details={
                            "runtime_path": runtime_path,
                            "runtime_profile": resolved_profile,
                            "model": str(target["model_id"]),
                            "target_source": str(target.get("source") or "unknown"),
                            "trust_schema_version": decision.schema_version,
                            "trust_decision_id": decision.decision_id,
                            "trust_reason": decision.reason_code,
                            "destination_class": decision.destination_class,
                        },
                        request_id=request_id,
                    )
                if target is primary_target:
                    raise ProviderProfileConfigurationError(
                        f"Runtime path '{runtime_path}' strict-local inference denied primary target: "
                        f"{decision.reason_code}"
                    )
            fallback_targets = allowed_fallback_targets
        ordered_targets = _ordered_candidate_targets(
            primary_target=primary_target,
            fallback_targets=fallback_targets,
            runtime_path=runtime_path,
        )
        for target in ordered_targets:
            reject_legacy_external_agent_model(target.get("model_id"))
        primary_unhealthy = not _is_target_healthy(
            model_id=primary_model,
            api_base=primary_kwargs.get("api_base"),
            api_key=primary_kwargs.get("api_key"),
        )
        selected_target = ordered_targets[0]
        rerouted = selected_target["source"] != "primary"
        rerouted_due_to_policy = rerouted and not primary_unhealthy

        if _can_log_request(request_id):
            _log_llm_runtime_event_sync(
                event_type="llm_routing_decision",
                summary=(
                    f"LLM completion routing selected "
                    f"{selected_target['model_id']}"
                ),
                details=_build_routing_decision_details(
                    runtime_path=runtime_path,
                    runtime_profile=resolved_profile,
                    primary_model=primary_model,
                    primary_api_base=primary_kwargs.get("api_base"),
                    primary_api_key=primary_kwargs.get("api_key"),
                    primary_profile=resolved_profile,
                    ordered_targets=ordered_targets,
                    rerouted=rerouted,
                    rerouted_due_to_policy=rerouted_due_to_policy,
                ),
                request_id=request_id,
            )

        if rerouted and _can_log_request(request_id):
            _log_llm_runtime_event_sync(
                event_type="llm_target_rerouted",
                summary=(
                    f"LLM completion rerouted from {primary_model} "
                    f"to {selected_target['model_id']}"
                ),
                details={
                    "runtime_path": runtime_path,
                    "runtime_profile": resolved_profile,
                    "primary_model": primary_model,
                    "rerouted_model": selected_target["model_id"],
                    "rerouted_profile": selected_target.get("profile"),
                    "reroute_reason": "policy_guardrails" if rerouted_due_to_policy else "unhealthy_primary",
                    "unhealthy_models": [primary_model] if primary_unhealthy else [],
                    "cooldown_seconds": _target_cooldown_seconds() if primary_unhealthy else 0,
                },
                request_id=request_id,
            )

        primary_attempted = False
        primary_error: Exception | None = None
        attempted_fallback_models: list[str] = []
        fallback_errors: list[dict[str, str]] = []

        last_error: Exception = RuntimeError("No fallback targets available")

        attempt_targets = _attemptable_targets(
            ordered_targets,
            max_retries=getattr(get_remote_inference_admission_broker(), "max_retries", None),
        )
        receipt_session = _new_route_receipt_session(request_context)
        governed_attempted = False
        denied_decision = None
        denial_reasons: list[str] = []
        primary_preflight_rejected = False

        for index, target in enumerate(attempt_targets):
            assert_runtime_not_revoked()
            reject_legacy_external_agent_model(target.get("model_id"))
            is_primary = target["source"] == "primary"
            if _openrouter_retired_target(target):
                # ADR-035: zero OpenRouter contact on governed and legacy
                # targets alike; a retired target is a precontact denial with
                # no fallback to another provider.
                from src.model_fabric.retirement import OPENROUTER_RETIRED_REASON
                if is_primary:
                    primary_preflight_rejected = True
                denial_reasons.append(OPENROUTER_RETIRED_REASON)
                last_error = NoCompliantModelRouteError((OPENROUTER_RETIRED_REASON,))
                continue
            route_attempt_started = False
            try:
                target_messages = _messages_for_local_target(
                    messages,
                    target=target,
                    runtime_path=runtime_path,
                    reserved_output_tokens=effective_max_tokens,
                )
                transport_body = finalized_openai_compatible_body(
                    model_id=_target_transport_model(target),
                    messages=[_openai_message_payload(message) for message in target_messages],
                    options=_transport_json_value(dict(target.get("options") or {})),
                    temperature=effective_temperature,
                    max_tokens=effective_max_tokens,
                )
                governed_context = request_context
                if request_context is not None:
                    from src.model_fabric import bind_final_inference_payload

                    governed_context = bind_final_inference_payload(request_context, transport_body)
                route_decision, proof_hashes = _governed_preflight_target(target, governed_context)
                if request_context is not None and (
                    route_decision is None or not route_decision.allowed
                ):
                    if is_primary:
                        primary_preflight_rejected = True
                    denied_decision = route_decision
                    denial_reasons.extend(
                        rejection.reason_code
                        for rejection in getattr(route_decision, "rejections", ())
                    )
                    continue
                admission_operation_id = (
                    getattr(route_decision, "attempt_id", None)
                    or f"{getattr(governed_context, 'request_id', request_id)}:{target.get('profile') or target['model_id']}"
                )
                if is_primary:
                    primary_attempted = True

                    def invoke_primary_transport() -> tuple[Any, Any]:
                        nonlocal governed_attempted, route_attempt_started
                        if receipt_session is not None:
                            receipt_session.attempt_started(
                                route_decision,
                                capability_proof_hashes=proof_hashes,
                            )
                            route_attempt_started = True
                        governed_attempted = request_context is not None
                        _note_provider_contact()
                        if governed_context is not None:
                            return _governed_openai_chat_completion(
                                decision=route_decision,
                                context=governed_context,
                                body=transport_body,
                                api_key=target.get("api_key"),
                            )
                        return (
                            litellm.completion(
                                **{**primary_kwargs, "messages": target_messages}
                            ),
                            None,
                        )

                    response, _raw_payload = _execute_sync_with_gpu_admission(
                        context=governed_context,
                        decision=route_decision,
                        operation_id=str(admission_operation_id),
                        operation=invoke_primary_transport,
                    )
                    _mark_target_succeeded(
                        model_id=primary_model,
                        api_base=primary_kwargs.get("api_base"),
                        api_key=primary_kwargs.get("api_key"),
                    )
                    if _can_log_request(request_id):
                        details = {
                            "runtime_path": runtime_path,
                            "runtime_profile": resolved_profile,
                            "primary_model": primary_model,
                            "used_fallback": False,
                        }
                        if attempted_fallback_models:
                            details["attempted_fallback_models"] = attempted_fallback_models
                            details["fallback_attempts"] = len(attempted_fallback_models)
                        _log_llm_runtime_event_sync(
                            event_type="llm_primary_success",
                            summary=f"Primary LLM completion succeeded via {primary_model}",
                            details=details,
                            request_id=request_id,
                        )
                    if receipt_session is not None:
                        receipt_session.attempt_finished(
                            outcome="succeeded",
                            error_code=None,
                            decision=route_decision,
                            usage=_token_usage_from_payload(_raw_payload) if governed_context is not None else None,
                        )
                        _finalize_route_receipt_sync(
                            receipt_session,
                            outcome="succeeded",
                            request_id=request_id,
                        )
                    return response

                fallback_kwargs = build_completion_kwargs(
                    messages=target_messages,
                    temperature=effective_temperature,
                    max_tokens=effective_max_tokens,
                    use_fallback=True,
                    fallback_model_id=str(target["model_id"]),
                    fallback_api_key=target["api_key"],
                    fallback_api_base=target["api_base"],
                    fallback_profile=target.get("profile"),
                    fallback_options=dict(target.get("options") or {}),
                    runtime_path=runtime_path,
                )
                fallback_model = _safe_model_name(fallback_kwargs)
                attempted_fallback_models.append(fallback_model)

                def invoke_fallback_transport() -> tuple[Any, Any]:
                    nonlocal governed_attempted, route_attempt_started
                    if receipt_session is not None:
                        receipt_session.attempt_started(
                            route_decision,
                            capability_proof_hashes=proof_hashes,
                        )
                        route_attempt_started = True
                    governed_attempted = request_context is not None
                    _note_provider_contact()
                    if governed_context is not None:
                        return _governed_openai_chat_completion(
                            decision=route_decision,
                            context=governed_context,
                            body=transport_body,
                            api_key=target.get("api_key"),
                        )
                    return litellm.completion(**fallback_kwargs), None

                response, _raw_payload = _execute_sync_with_gpu_admission(
                    context=governed_context,
                    decision=route_decision,
                    operation_id=str(admission_operation_id),
                    operation=invoke_fallback_transport,
                )
                _mark_target_succeeded(
                    model_id=fallback_model,
                    api_base=target["api_base"],
                    api_key=target["api_key"],
                )
                if _can_log_request(request_id):
                    details = {
                        "runtime_path": runtime_path,
                        "runtime_profile": resolved_profile,
                        "primary_model": primary_model,
                        "fallback_model": fallback_model,
                        "attempted_fallback_models": attempted_fallback_models,
                        "fallback_attempts": len(attempted_fallback_models),
                        "used_fallback": True,
                        "primary_attempted": primary_attempted,
                    }
                    if primary_error is not None:
                        details["primary_error"] = _safe_error(primary_error)
                    if rerouted and primary_unhealthy:
                        details["rerouted_from_unhealthy_primary"] = True
                    if rerouted_due_to_policy:
                        details["rerouted_from_policy_guardrails"] = True
                    _log_llm_runtime_event_sync(
                        event_type="llm_fallback_success",
                        summary=f"Fallback LLM completion succeeded via {fallback_model}",
                        details=details,
                        request_id=request_id,
                    )
                if receipt_session is not None and route_attempt_started:
                    receipt_session.attempt_finished(
                        outcome="succeeded",
                        error_code=None,
                        decision=route_decision,
                        usage=_token_usage_from_payload(_raw_payload) if governed_context is not None else None,
                        degradation_code=(
                            "preflight_fallback" if primary_preflight_rejected else "fallback_used"
                        ),
                    )
                    _finalize_route_receipt_sync(
                        receipt_session,
                        outcome="succeeded",
                        request_id=request_id,
                        fallback_reason_code=(
                            "primary_preflight_rejected"
                            if primary_preflight_rejected
                            else "primary_transport_failed"
                        ),
                        degradation_codes=(
                            "preflight_fallback" if primary_preflight_rejected else "fallback_used",
                        ),
                    )
                return response
            except RuntimeRevokedError:
                raise
            except GpuAdmissionError as error:
                if receipt_session is not None and route_attempt_started:
                    receipt_session.attempt_finished(
                        outcome="failed",
                        error_code=f"gpu_admission_{error.code}",
                        decision=route_decision,
                        degradation_code="gpu_admission_rejected",
                    )
                    _finalize_route_receipt_sync(
                        receipt_session,
                        outcome="failed",
                        request_id=request_id,
                        fallback_reason_code="gpu_admission_rejected",
                        degradation_codes=(
                            "gpu_admission_rejected",
                            f"gpu_admission_{error.code}",
                        ),
                    )
                raise
            except GpuAdmissionIdentityError:
                # Admission identity and operation conflicts are terminal for
                # this request; a fallback candidate must not run.
                raise
            except Exception as error:
                if receipt_session is not None and route_attempt_started:
                    receipt_session.attempt_finished(
                        outcome="failed",
                        error_code="transport_failed",
                        decision=route_decision,
                        degradation_code="transport_failed",
                    )
                last_error = error
                if is_primary:
                    primary_error = error
                    _mark_target_failed(
                        model_id=primary_model,
                        api_base=primary_kwargs.get("api_base"),
                        api_key=primary_kwargs.get("api_key"),
                        error=error,
                    )
                else:
                    fallback_model = str(target["model_id"])
                    _mark_target_failed(
                        model_id=fallback_model,
                        api_base=target["api_base"],
                        api_key=target["api_key"],
                        error=error,
                    )
                    fallback_errors.append(
                        {
                            "model": fallback_model,
                            "error": _safe_error(error),
                        }
                    )
                if index + 1 < len(attempt_targets):
                    logger.warning(
                        "LLM completion failed for model %s, retrying with %s",
                        target["model_id"],
                        attempt_targets[index + 1]["model_id"],
                        exc_info=True,
                    )

        if request_context is not None and not governed_attempted:
            _persist_denied_route_sync(
                request_context,
                denied_decision,
                tuple(denial_reasons or ("no_compliant_route",)),
            )
            last_error = _route_denial_error(denial_reasons, last_error)
        if receipt_session is not None and governed_attempted:
            _finalize_route_receipt_sync(
                receipt_session,
                outcome="failed",
                request_id=request_id,
                degradation_codes=("all_transports_failed",),
            )
        if attempted_fallback_models and _can_log_request(request_id):
            details = {
                "runtime_path": runtime_path,
                "runtime_profile": resolved_profile,
                "primary_model": primary_model,
                "fallback_model": attempted_fallback_models[-1],
                "attempted_fallback_models": attempted_fallback_models,
                "fallback_attempts": len(attempted_fallback_models),
                "used_fallback": True,
                "fallback_error": _safe_error(last_error),
                "fallback_errors": fallback_errors,
                "primary_attempted": primary_attempted,
            }
            if primary_error is not None:
                details["primary_error"] = _safe_error(primary_error)
            if rerouted and primary_unhealthy:
                details["rerouted_from_unhealthy_primary"] = True
            if rerouted_due_to_policy:
                details["rerouted_from_policy_guardrails"] = True
            _log_llm_runtime_event_sync(
                event_type="llm_fallback_failure",
                summary=f"Fallback LLM completion failed via {attempted_fallback_models[-1]}",
                details=details,
                request_id=request_id,
            )
        elif primary_error is not None and _can_log_request(request_id):
            _log_llm_runtime_event_sync(
                event_type="llm_primary_failure",
                summary=f"Primary LLM completion failed via {primary_model}",
                details={
                    "runtime_path": runtime_path,
                    "runtime_profile": resolved_profile,
                    "primary_model": primary_model,
                    "used_fallback": False,
                    "error": _safe_error(primary_error),
                },
                request_id=request_id,
            )
        raise last_error
    finally:
        if request_id is not None:
            _finish_request(request_id)


async def completion_with_fallback(
    *,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    timeout: int | None = None,
    model_id: str | None = None,
    runtime_path: str = "completion",
    profile: str | None = None,
    local_runtime_only: bool = False,
    request_context: Any | None = None,
):
    """Async wrapper around the shared completion fallback flow."""
    request_id = uuid4().hex
    _register_request(request_id)
    resolved_profile = resolve_runtime_profile(runtime_path=runtime_path, profile=profile)
    coro = asyncio.to_thread(
        completion_with_fallback_sync,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        model_id=model_id,
        request_id=request_id,
        runtime_path=runtime_path,
        profile=profile,
        local_runtime_only=local_runtime_only,
        request_context=request_context,
    )
    try:
        if timeout is None:
            return await coro
        # The worker starts only when awaited here, so its lateness is judged
        # from the same instant wait_for starts its timer. Separately, if the
        # loop stalls past the deadline, the thread's result can be delivered
        # before the timeout callback runs and wait_for then returns normally;
        # that pre-existing asyncio race returns a result the provider did
        # produce, and the worker logged it only if it finished in time.
        _start_request_deadline(request_id, timeout)
        return await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        _mark_request_timed_out(request_id)
        await _log_llm_runtime_event(
            event_type="llm_timed_out",
            summary=f"LLM completion timed out via {model_id or _profile_model_id(resolved_profile)}",
            details={
                "runtime_path": runtime_path,
                "runtime_profile": resolved_profile,
                "primary_model": model_id or _profile_model_id(resolved_profile),
                "timeout_seconds": timeout,
                "fallback_configured": has_fallback_model(runtime_path=runtime_path),
            },
            request_id=request_id,
        )
        raise
    finally:
        if timeout is None:
            _finish_request(request_id)


async def stream_completion_with_fallback(
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    runtime_path: str,
    request_context: Any,
    request_id: str | None = None,
):
    """Yield governed inference deltas without reconstructing caller authority."""
    from src.model_fabric import RouteReceiptSession, candidate_from_profile, execute_streaming
    from src.model_fabric.repository import ModelFabricRepository

    if request_context is None:
        raise ProviderProfileConfigurationError("governed streaming requires explicit request context")
    if request_id is not None and request_id != request_context.request_id:
        raise ProviderProfileConfigurationError("request id does not match inference context")
    if _own_server_context(request_context):
        # ADR-040: the operator's own server streams through the same broker.
        from contextlib import aclosing

        async with aclosing(_own_server_stream(messages=messages, temperature=float(temperature),
                max_tokens=int(max_tokens), request_context=request_context, request_id=request_id,
                runtime_path=runtime_path)) as stream:
            async for delta in stream:
                yield delta
        return
    if _near_tee_context(request_context):
        # ADR-035 PR3c: the NEAR TEE text slot streams through the same broker.
        from contextlib import aclosing

        # aclosing: a consumer that stops early closes the NEAR stream in this
        # task, so its billing readback runs before the lease is released.
        async with aclosing(_near_tee_stream(messages=messages, temperature=float(temperature),
                max_tokens=int(max_tokens), request_context=request_context, request_id=request_id,
                runtime_path=runtime_path)) as stream:
            async for delta in stream:
                yield delta
        return
    # #1184/#1195: a bound consented request never streams to another target.
    _refuse_bound_near_tee_egress()

    profile_ids = (
        [request_context.requested_profile_id]
        if request_context.requested_profile_id
        else runtime_profile_candidates(runtime_path=runtime_path)
    )
    candidates = []
    for index, profile_id in enumerate(profile_ids):
        resolved_id = "local-ollama" if profile_id == "local" else profile_id
        provider_profile = _provider_profile(resolved_id)
        if provider_profile is None:
            continue
        candidates.append(
            candidate_from_profile(
                provider_profile,
                source="primary" if index == 0 else "fallback",
            )
        )
    if not candidates:
        raise ProviderProfileConfigurationError("no canonical provider profile for governed streaming")

    repository = ModelFabricRepository()
    proofs = []
    base_capabilities = set(request_context.requirements.capabilities)
    base_capabilities.update({"latency_ms", "health"})
    for candidate in candidates:
        capabilities = set(base_capabilities)
        for capability in sorted(capabilities):
            proof = await repository.latest_capability_proof(
                profile_schema_version=candidate.profile.schema_version,
                profile_contract_hash=candidate.profile.contract_hash,
                profile_id=candidate.profile.id,
                model=candidate.profile.model,
                endpoint=candidate.endpoint,
                endpoint_class=candidate.endpoint_class,
                adapter=candidate.adapter,
                capability=capability,
            )
            if proof is not None:
                proofs.append(proof)

    async def default_transport(candidate, transport_body, follow_redirects):
        import httpx

        if follow_redirects:
            raise ProviderProfileConfigurationError("model-fabric redirects must remain disabled")
        headers = {"Content-Type": "application/json"}
        if candidate.profile.api_key:
            headers["Authorization"] = f"Bearer {candidate.profile.api_key}"
        timeout_seconds = request_context.deadline_at - time.time()
        if timeout_seconds <= 0:
            raise TimeoutError("model_fabric_deadline_exceeded")
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout_seconds) as client:
            from src.model_fabric.accounting import assert_current_inference_policy, capture_inference_usage
            from src.model_fabric.retirement import assert_openrouter_contact_allowed
            assert_openrouter_contact_allowed(provider_kind=candidate.profile.provider_kind, api_base=candidate.endpoint)
            assert_current_inference_policy()
            async with client.stream(
                "POST", candidate.endpoint, headers=headers, json=transport_body
            ) as response:
                response.raise_for_status()
                # Closed here, not by the collector: breaking at [DONE] would
                # otherwise leave the line iterator for a GC-time aclose task.
                async with closing_body(response.aiter_lines()) as lines:
                    async for line in lines:
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            event = json.loads(data, parse_float=Decimal)
                            capture_inference_usage(event)
                            delta = event["choices"][0]["delta"].get("content")
                        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
                            continue
                        if isinstance(delta, str) and delta:
                            yield delta

    transport = _model_fabric_streaming_transport or default_transport
    hooks = _model_fabric_receipt_hooks or RouteReceiptSession(context=request_context)
    async for delta in execute_streaming(
        context=request_context,
        candidates=tuple(candidates),
        proofs=tuple(proofs),
        messages=tuple(dict(message) for message in messages),
        temperature=temperature,
        max_tokens=max_tokens,
        transport=transport,
        hooks=hooks,
    ):
        yield delta


def _is_managed_agent(value: Any) -> bool:
    """A named managed agent, which smolagents offers to its manager as a tool."""
    return (bool(getattr(value, "name", None)) and isinstance(getattr(value, "inputs", None), dict)
            and callable(getattr(value, "run", None)) and hasattr(value, "managed_agents"))
