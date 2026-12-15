"""Canonical caller-side construction of immutable inference contexts."""

from __future__ import annotations

from dataclasses import dataclass
import time
from uuid import uuid4

from src.approval.runtime import get_current_trust_principal
from src.security.trust_contract import (
    AuthorityGrant,
    ContentOrigin,
    DigestSentinel,
    TrustPrincipal,
    TrustProvenance,
    canonical_digest,
)

from .contracts import (
    InferenceRequestContext,
    InferenceRequirements,
    InferenceWorkload,
    ModelCapability,
)
from .configuration import effective_workload_policy
from .contracts import NEAR_TEE_PROVIDER_KIND, OWN_SERVER_PROVIDER_KIND
from .retirement import OpenRouterRetiredRouteError, ProviderRetiredError, openrouter_retired


@dataclass(frozen=True)
class CanonicalRouteSpec:
    workload: InferenceWorkload
    capabilities: tuple[ModelCapability, ...]
    task_class: str
    origin: ContentOrigin
    gpu_priority: str


CANONICAL_ROUTE_SPECS: dict[str, CanonicalRouteSpec] = {
    "audio_transcription": CanonicalRouteSpec(InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.AUDIO_INPUT), "audio_transcription",
        ContentOrigin.EXTERNAL_UNTRUSTED, "interactive"),
    "general_task_planner": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "interactive_chat",
        ContentOrigin.OPERATOR_INPUT,
        "interactive",
    ),
    "readonly_research_child": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.EXTERNAL_UNTRUSTED,
        "normal",
    ),
    # #1018: Cordis inference.request purposes, through the same broker and ledger.
    "cordis_interactive_inference": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT,),
        "interactive_chat",
        ContentOrigin.OPERATOR_INPUT,
        "interactive",
    ),
    "cordis_background_inference": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.TEXT,),
        "agent_reasoning",
        ContentOrigin.OPERATOR_INPUT,
        "normal",
    ),
    "chat_agent": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT,),
        "interactive_chat",
        ContentOrigin.OPERATOR_INPUT,
        "interactive",
    ),
    "onboarding_agent": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT,),
        "interactive_chat",
        ContentOrigin.OPERATOR_INPUT,
        "interactive",
    ),
    "orchestrator_agent": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.TOOL_USE),
        "interactive_chat",
        ContentOrigin.OPERATOR_INPUT,
        "interactive",
    ),
    "strategist_agent": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "agent_reasoning",
        ContentOrigin.CANONICAL_MEMORY,
        "high",
    ),
    # #1111: callers whose input is external content have their own routes.
    # Their spec states the real origin (external content is untrusted data,
    # never instructions) and the workload of what they do; each keeps the
    # text slot, capabilities, ledger, owner and broker priority it had on
    # ``strategist_agent`` (see ``ROUTE_PREDECESSORS``).
    "mail_reply_draft": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "report_synthesis",
        ContentOrigin.EXTERNAL_UNTRUSTED,
        "high",
    ),
    "meeting_prep": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "report_synthesis",
        ContentOrigin.EXTERNAL_UNTRUSTED,
        "high",
    ),
    "guardian_opportunity_assessment": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "agent_reasoning",
        ContentOrigin.EXTERNAL_UNTRUSTED,
        "high",
    ),
    "work_board_proposal": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "agent_reasoning",
        ContentOrigin.EXTERNAL_UNTRUSTED,
        "high",
    ),
    "repository_repair": CanonicalRouteSpec(
        InferenceWorkload.INTERACTIVE,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "agent_reasoning",
        ContentOrigin.EXTERNAL_UNTRUSTED,
        "high",
    ),
    "session_title_generation": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.TEXT,),
        "memory_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "normal",
    ),
    "session_consolidation": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.TEXT, ModelCapability.STRUCTURED_OUTPUT),
        "memory_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "normal",
    ),
    "context_window_summary": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.TEXT,),
        "memory_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "high",
    ),
    "daily_briefing": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "high",
    ),
    "activity_digest": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "high",
    ),
    "evening_review": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "high",
    ),
    "weekly_activity_review": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.CANONICAL_MEMORY,
        "high",
    ),
    "end_of_day_goal_report": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.PAIRED_EDGE,
        "high",
    ),
    "screenshot_observation_digest": CanonicalRouteSpec(
        InferenceWorkload.REPORT,
        (ModelCapability.TEXT,),
        "report_synthesis",
        ContentOrigin.PAIRED_EDGE,
        "high",
    ),
    "screenshot_image_analysis": CanonicalRouteSpec(
        InferenceWorkload.VISION,
        (ModelCapability.VISION, ModelCapability.STRUCTURED_OUTPUT),
        "vision_analysis",
        ContentOrigin.PAIRED_EDGE,
        "normal",
    ),
    "memory_embedding": CanonicalRouteSpec(
        InferenceWorkload.BACKGROUND,
        (ModelCapability.EMBEDDING,),
        "memory_embedding",
        ContentOrigin.CANONICAL_MEMORY,
        "normal",
    ),
}

CANONICAL_SPECIALIST_ROUTES = (
    "memory_keeper",
    "vault_keeper",
    "goal_planner",
    "web_researcher",
    "file_worker",
    "workflow_runner",
)
_SPECIALIST_ROUTE_SPEC = CanonicalRouteSpec(
    InferenceWorkload.INTERACTIVE,
    (ModelCapability.TEXT, ModelCapability.TOOL_USE),
    "interactive_chat",
    ContentOrigin.OPERATOR_INPUT,
    "interactive",
)
CANONICAL_ROUTE_SPECS.update(
    {runtime_path: _SPECIALIST_ROUTE_SPEC for runtime_path in CANONICAL_SPECIALIST_ROUTES}
)


# #1111: each route that took an external-content caller off
# ``strategist_agent``, mapped to that predecessor. Rows recorded before the
# move (spend reservations, job intents, consents, proposals, receipts) still
# name the predecessor; a stored row may name either, a new request only the
# new route. Spend stays on the same ledger and owner either way.
ROUTE_PREDECESSORS: dict[str, str] = {
    "mail_reply_draft": "strategist_agent",
    "meeting_prep": "strategist_agent",
    "guardian_opportunity_assessment": "strategist_agent",
    "work_board_proposal": "strategist_agent",
    "repository_repair": "strategist_agent",
}


def route_lineage(runtime_path: str) -> tuple[str, ...]:
    """``runtime_path`` and the route it replaced (#1111), newest first."""
    predecessor = ROUTE_PREDECESSORS.get(runtime_path)
    return (runtime_path,) if predecessor is None else (runtime_path, predecessor)


def stored_route_matches(stored: object, runtime_path: str) -> bool:
    """A stored row's route names ``runtime_path`` or, recorded before #1111, its predecessor."""
    return isinstance(stored, str) and stored in route_lineage(runtime_path)


def canonical_route_spec(runtime_path: str) -> CanonicalRouteSpec:
    """Resolve fixed and connected-MCP specialist inference routes."""
    spec = CANONICAL_ROUTE_SPECS.get(runtime_path)
    if spec is not None:
        return spec
    if runtime_path.startswith("mcp_") and len(runtime_path) > len("mcp_"):
        return _SPECIALIST_ROUTE_SPEC
    raise ValueError(f"unregistered canonical inference route: {runtime_path}")


def is_canonical_inference_route(runtime_path: str | None) -> bool:
    if not runtime_path:
        return False
    try:
        canonical_route_spec(runtime_path)
    except ValueError:
        return False
    return True


def build_canonical_inference_context(
    runtime_path: str,
    *,
    payload: object,
    output_tokens: int,
    timeout_seconds: float,
    principal: TrustPrincipal | None = None,
    session_id: str = "",
    job_id: str = "",
    request_id: str = "",
    streaming: bool = False,
    extra_capabilities: tuple[ModelCapability, ...] = (),
    transformation_digest: str = DigestSentinel.NO_TRANSFORMATION,
    redaction_applied: bool = False,
) -> InferenceRequestContext:
    """Build one fail-closed context from a registered production route."""
    spec = canonical_route_spec(runtime_path)
    # ADR-035: a usable NEAR TEE (or ADR-040 own-server) slot is the route's only active provider.
    # Otherwise, with OpenRouter retired, fail closed first, before identity,
    # accounting, admission or transport, so every caller gets its existing
    # route-denial handling with the stable ``openrouter_retired`` reason.
    try:
        policy = effective_workload_policy(runtime_path)
    except Exception:
        if openrouter_retired():
            # An unreadable policy is never a route; keep the stable denial.
            raise OpenRouterRetiredRouteError() from ProviderRetiredError()
        raise
    # ADR-040: a route follows its slot; a slot on the operator's own server
    # is that route's only provider, exactly like a NEAR TEE slot.
    near_tee_route = tuple(getattr(policy, "allowed_provider_kinds", ()) or ()) in (
        (NEAR_TEE_PROVIDER_KIND,), (OWN_SERVER_PROVIDER_KIND,))
    if openrouter_retired() and not near_tee_route:
        raise OpenRouterRetiredRouteError() from ProviderRetiredError()

    effective_principal = principal or get_current_trust_principal()
    if effective_principal is None:
        raise PermissionError("inference context requires an authenticated runtime principal")
    if runtime_path == "audio_transcription" and AuthorityGrant.INGRESS not in effective_principal.grants:
        raise PermissionError("audio ingress authority required")
    if AuthorityGrant.MODEL_INFERENCE not in effective_principal.grants:
        raise PermissionError("inference principal lacks model_inference authority")

    normalized_session_id = str(session_id or effective_principal.session_id or "").strip()
    normalized_job_id = str(job_id or effective_principal.job_id or "").strip()
    if not normalized_session_id and not normalized_job_id:
        raise ValueError("inference context requires an explicit session or job identity")
    if (
        effective_principal.session_id != normalized_session_id
        or effective_principal.job_id != normalized_job_id
    ):
        raise ValueError("inference principal must exactly match session and job identity")

    data_digest = canonical_digest(payload)
    if bool(getattr(policy, "fallback_allowed", False)):
        raise PermissionError("governed inference forbids provider fallback")
    allowed_provider_kinds = tuple(getattr(policy, "allowed_provider_kinds", ()) or ())
    if near_tee_route:
        context_provider_kinds = allowed_provider_kinds
    elif allowed_provider_kinds and set(allowed_provider_kinds) != {"openrouter"}:
        raise PermissionError("active OpenRouter inference requires an OpenRouter provider policy")
    else:
        context_provider_kinds = ("openrouter",)
    egress_class = policy.egress_class
    capabilities = spec.capabilities
    if streaming and ModelCapability.STREAMING not in capabilities:
        capabilities = (*capabilities, ModelCapability.STREAMING)
    for capability in extra_capabilities:
        if capability not in capabilities:
            capabilities = (*capabilities, capability)

    context_tokens = _estimated_context_tokens(payload)
    normalized_output_tokens = max(int(output_tokens), 1)

    return InferenceRequestContext(
        principal=effective_principal,
        session_id=normalized_session_id,
        job_id=normalized_job_id,
        provenance=(
            TrustProvenance(
                origin=spec.origin,
                source_id=runtime_path,
                data_digest=data_digest,
                egress_class=egress_class,
                instruction_authority=spec.origin is ContentOrigin.OPERATOR_INPUT,
            ),
        ),
        data_digest=data_digest,
        egress_class=egress_class,
        transformation_digest=transformation_digest,
        request_id=str(request_id or f"inference:{uuid4().hex}"),
        runtime_path=runtime_path,
        workload=spec.workload,
        requirements=InferenceRequirements(
            capabilities=tuple(capability.value for capability in capabilities),
            context_tokens=context_tokens,
            output_tokens=normalized_output_tokens,
            max_cost_microusd=None,
            max_local_resource_ms=max(int(timeout_seconds * 1000), 1),
            max_latency_ms=max(int(timeout_seconds * 1000), 1),
            task_class=spec.task_class,
        ),
        deadline_at=time.time() + max(float(timeout_seconds), 0.1),
        fallback_allowed=False,
        gpu_priority=spec.gpu_priority,
        allowed_profile_ids=tuple(getattr(policy, "allowed_profile_ids", ()) or ()),
        allowed_provider_kinds=context_provider_kinds,
        redaction_applied=redaction_applied,
    )


def _estimated_context_tokens(payload: object) -> int:
    """Return a conservative transport-independent input-token requirement."""
    serialized = str(payload)
    return max(1, (len(serialized.encode("utf-8")) + 2) // 3)
