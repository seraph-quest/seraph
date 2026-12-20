"""Workspace-persisted model-fabric profiles and workload policies."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import json
import math
import os
from pathlib import Path
import re
from threading import RLock
import secrets
import threading
from types import MappingProxyType
from urllib.parse import urlsplit

from config.settings import settings
from src.security.trust_contract import EgressClass

from .contracts import (
    MODEL_FABRIC_SCHEMA_VERSION,
    OPENROUTER_API_BASE,
    OPENROUTER_PROVIDER_KIND,
    ModelCapability,
    EndpointClass,
    ProviderProfile,
    credential_ref_allowed,
    has_inline_secret_options,
    transport_endpoint,
    transport_model_for_provider,
)
from .receipts import safe_code
from .retirement import OPENROUTER_RETIRED_REASON, openrouter_retired
from .selector import classify_endpoint, openrouter_contract_exclusion_reason, profile_exclusion_reason


CONFIG_SCHEMA_VERSION = "seraph.model-fabric.settings.v1"
OPENROUTER_SETUP_SCHEMA_VERSION = "seraph.openrouter.setup.v1"
OPENROUTER_SETUP_V2_SCHEMA_VERSION = "seraph.openrouter.setup.v2"
OPENROUTER_SETUP_V3_SCHEMA_VERSION = "seraph.openrouter.setup.v3"
OPENROUTER_V3_ROUTE_SLOTS = ("text", "vision", "embedding", "audio")
OPENROUTER_ROUTE_SLOTS = ("text", "vision", "embedding")
OPENROUTER_VAULT_CREDENTIAL_REF = "vault:openrouter_api_key"
OPENROUTER_ENV_CREDENTIAL_REF = "env:OPENROUTER_API_KEY"
NEAR_TEXT_SCHEMA_VERSION = "seraph.near.text.v1"
NEAR_TEXT_PROFILE_ID = "near.text"
NEAR_TEXT_MODEL_ID = "z-ai/glm-5.3-flash"
NEAR_TEXT_API_BASE = "https://cloud-api.near.ai/v1"
NEAR_TEXT_CREDENTIAL_REF = "vault:near_text_api_key"
INFERENCE_LANE_SCHEMA_VERSION = "seraph.inference.lane.v1"
NEAR_TEE_SCHEMA_VERSION = "seraph.near.tee.setup.v1"
NEAR_TEE_PROVIDER_KIND = "near_tee"
NEAR_TEE_API_BASE = "https://cloud-api.near.ai/v1"
NEAR_TEE_CREDENTIAL_REF = "vault:near_api_key"
NEAR_TEE_VAULT_KEY = "near_api_key"
NEAR_TEE_SECRET_REF = "NEAR_API_KEY"
# Typed room for the ADR-035 slots; ``text`` (PR3b), ``embedding`` (PR3d) and
# ``vision`` (PR4) are implemented.
NEAR_TEE_SLOTS = ("text", "vision", "embedding")
NEAR_TEE_IMPLEMENTED_SLOTS = ("text", "vision", "embedding")
# ADR-035 closed allowlist (catalog read 2026-11-13): canonical id ->
# design-basis context window. The catalog check decides dispatch.
NEAR_TEE_TEXT_ALLOWLIST: dict[str, int] = {
    "z-ai/glm-5.3-flash": 1_048_576,
    "Qwen/Qwen3.8-27B": 262_144,
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": 1_048_576,
    "Qwen/Qwen3.6-35B-A3B-FP8": 262_144,
}
# ADR-035 vision rows (text+image input per the 2026-11-13 catalog read).
# DeepSeek-V4.1-Flash-1017's catalog record lacks ``isReady`` and lists no
# ``structured_outputs``. Since #1167 (ADR-035 amendment 2026-11-14) the
# catalog check infers readiness for an absent flag on a vllm, attested and
# verifiable record (basis ``absent_flag_attested``; an explicit false still
# fails), and structured output needs a current capability proof: the vision
# slot uses prompt-JSON unless a json_schema proof establishes it.
NEAR_TEE_VISION_ALLOWLIST: dict[str, int] = {
    "z-ai/glm-5.3-flash": 1_048_576,
    "Qwen/Qwen3.8-27B": 262_144,
    "Qwen/Qwen3-VL-30B-A3B-Instruct": 16_384,
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": 1_048_576,
}
# ADR-035 embedding row (catalog list read 2026-11-13): canonical id -> design-
# basis input window per request. Per-model fields are re-read by the catalog
# check, which decides dispatch.
NEAR_TEE_EMBEDDING_ALLOWLIST: dict[str, int] = {
    "Qwen/Qwen3-Embedding-0.6B": 32_768,
}
NEAR_TEE_SLOT_ALLOWLISTS: dict[str, dict[str, int]] = {
    "text": NEAR_TEE_TEXT_ALLOWLIST,
    "vision": NEAR_TEE_VISION_ALLOWLIST,
    "embedding": NEAR_TEE_EMBEDDING_ALLOWLIST,
}
# Capabilities each implemented slot profile declares; the canonical caller
# still needs a fresh capability proof for each one it requires.
NEAR_TEE_SLOT_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "text": ("text", "structured_output", "streaming", "tool_use"),
    "vision": ("vision", "structured_output"),
    "embedding": ("embedding",),
}
# One screenshot per vision request; the image counts against the input and
# cost bounds (ADR-035 "images counted per the provider's pricing").
NEAR_TEE_VISION_MAX_IMAGES_PER_REQUEST = 1
# ADR-035 gate for the embedding slot: before it may dispatch, source
# evidence must show that NEAR's ``/v1/embeddings`` endpoint and
# ``/v1/billing/costs`` honour ``x-no-aliasing``. The repository holds no such
# evidence (docs/research/near-ai-trust-boundary-2026-10-05.md and ADR-025's
# billing sources cover chat completions only), so this stays ``None`` and
# the slot fails closed with ``near_tee_embedding_evidence_required``. Only a
# reviewed ADR-035 amendment citing dated source evidence may set it; no
# setting, catalog receipt or capability check can clear it.
NEAR_TEE_EMBEDDING_ALIASING_EVIDENCE: str | None = None
NEAR_TEE_EMBEDDING_EVIDENCE_REQUIRED = "near_tee_embedding_evidence_required"
# The embedding endpoint returns vectors, not generated tokens: the slot's
# output bound is the fixed accounting floor of one token.
NEAR_TEE_EMBEDDING_OUTPUT_TOKENS = 1
NEAR_TEE_EMBEDDING_MAX_BATCH = 64
_MAX_NEAR_TEE_OUTPUT_TOKENS = 65_536
_MAX_NEAR_TEE_TIMEOUT_SECONDS = 120.0
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_OPENROUTER_UPSTREAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_OPENROUTER_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}$")
_MAX_OPENROUTER_MODELS = 8
_MAX_OPENROUTER_OUTPUT_TOKENS = 131_072
# The prompt window is independent of the output cap. Routes saved before the
# explicit field existed use this default the next time their profile is built.
DEFAULT_OPENROUTER_CONTEXT_WINDOW_TOKENS = 65_536
_MIN_OPENROUTER_CONTEXT_WINDOW_TOKENS = 1_024
_MAX_OPENROUTER_CONTEXT_WINDOW_TOKENS = 2_097_152
_MAX_OPENROUTER_TIMEOUT_SECONDS = 120.0
_MAX_OPENROUTER_QUEUE = 64
_MAX_OPENROUTER_OWNER_OUTSTANDING = 16
_MAX_OPENROUTER_RETRIES = 2
_MAX_REMOTE_INFLIGHT = 8
DEFAULT_CONCURRENT_REMOTE_MAX_INFLIGHT = 4
DEFAULT_CONCURRENT_REMOTE_INTERACTIVE_RESERVE = 1


class LaneConcurrencyMode(str, Enum):
    """Execution concurrency mode for the shared inference admission lane."""

    SERIAL_LOCAL_GPU = "serial_local_gpu"
    CONCURRENT_REMOTE = "concurrent_remote"
OPENROUTER_RUNTIME_CONTROLS_KEY = "_seraph_openrouter"
_OPENROUTER_CAPABILITIES = frozenset({"text", "embedding", "vision", "tool_use", "structured_output", "streaming"})
SUPPORTED_TRANSPORT_ADAPTERS = frozenset(
    {
        "openai_compatible_chat",
        "openai_compatible_embeddings",
    }
)
_policy_publication_lock = RLock()


@dataclass(frozen=True)
class WorkloadPolicy:
    runtime_path: str
    egress_class: EgressClass = EgressClass.LOCAL_ONLY
    cloud_egress_acknowledged: bool = False
    allowed_profile_ids: tuple[str, ...] = ()
    allowed_provider_kinds: tuple[str, ...] = ()
    fallback_allowed: bool = False
    max_cost_microusd: int | None = None


@dataclass(frozen=True)
class OpenRouterRoute:
    model_id: str
    enabled: bool
    capabilities: tuple[str, ...]
    allowed_upstreams: tuple[str, ...]
    temperature: float
    max_output_tokens: int
    timeout_seconds: float
    zero_data_retention: bool
    # Legacy (#1284): read past, never compared. Retained only so a stored
    # route keeps its exact profile contract and policy digest.
    request_cost_bound_microusd: int | None = None
    context_window_tokens: int | None = None


_OPENROUTER_ROUTE_OPTIONAL_FIELDS = frozenset({"context_window_tokens", "request_cost_bound_microusd"})


@dataclass(frozen=True)
class OpenRouterSetup:
    """Operator-supplied OpenRouter policy and bounded request settings.

    The credential itself is deliberately absent. ``credential_ref`` points to
    the trusted backend source and ``credential_fingerprint`` is only a short
    comparison value for operator status.
    """

    profile_id: str = "openrouter"
    model_ids: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    temperature: float = 0.7
    max_output_tokens: int = 4096
    timeout_seconds: float = _MAX_OPENROUTER_TIMEOUT_SECONDS
    allowed_upstreams: tuple[str, ...] = ()
    allow_fallbacks: bool = False
    require_parameters: bool = True
    data_collection: str = "deny"
    data_retention_policy: str = "deny"
    zero_data_retention: bool = False
    egress_class: EgressClass = EgressClass.LOCAL_ONLY
    cloud_egress_acknowledged: bool = False
    spend_ceiling_microusd: int | None = None
    request_cost_bound_microusd: int | None = None
    max_queued: int = _MAX_OPENROUTER_QUEUE
    max_inflight: int = 1
    max_outstanding_per_owner: int = _MAX_OPENROUTER_OWNER_OUTSTANDING
    max_retries: int = _MAX_OPENROUTER_RETRIES
    credential_ref: str = OPENROUTER_VAULT_CREDENTIAL_REF
    credential_fingerprint: str | None = None
    schema_version: str = OPENROUTER_SETUP_SCHEMA_VERSION
    routes: dict[str, OpenRouterRoute | None] | None = None
    purpose_consents: dict[str, int] | None = None
    context_window_tokens: int | None = None


@dataclass(frozen=True)
class NearTextSetup:
    # Legacy (#1284): read past, never compared, written back only when a
    # stored file already carried them (so its policy digest is unchanged).
    spend_ceiling_microusd: int | None = None
    request_cost_bound_microusd: int | None = None
    schema_version: str = NEAR_TEXT_SCHEMA_VERSION
    enabled: bool = False
    profile_id: str = NEAR_TEXT_PROFILE_ID
    model_id: str = NEAR_TEXT_MODEL_ID
    api_base: str = NEAR_TEXT_API_BASE
    max_output_tokens: int = 1024
    timeout_seconds: float = 45.0
    credential_ref: str = NEAR_TEXT_CREDENTIAL_REF
    credential_fingerprint: str | None = None
    plaintext_egress_consent_revision: int | None = None


@dataclass(frozen=True)
class InferenceLaneConfig:
    """Queue and concurrency bounds of the one shared remote-inference lane (ADR-035).

    Since ADR-037 (#1284) the lane holds no money: spending limits live in the
    provider account. A stored ``spend_ceiling_microusd`` or
    ``request_reserve_review_microusd`` is read past and never compared.
    """

    spend_ceiling_microusd: int | None = None
    max_queued: int = _MAX_OPENROUTER_QUEUE
    max_inflight: int = 1
    max_outstanding_per_owner: int = _MAX_OPENROUTER_OWNER_OUTSTANDING
    max_retries: int = _MAX_OPENROUTER_RETRIES
    request_reserve_review_microusd: int | None = None
    schema_version: str = INFERENCE_LANE_SCHEMA_VERSION
    interactive_reserve: int | None = None
    concurrency_mode: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize while omitting unset legacy amounts and optional S1 fields."""
        payload = _without_unset_legacy_amounts(asdict(self))
        if self.interactive_reserve is None:
            payload.pop("interactive_reserve", None)
        if self.concurrency_mode is None:
            payload.pop("concurrency_mode", None)
        elif isinstance(self.concurrency_mode, LaneConcurrencyMode):
            payload["concurrency_mode"] = self.concurrency_mode.value
        return payload


@dataclass(frozen=True)
class NearTeeSlot:
    """One operator-chosen NEAR TEE-hosted model slot (ADR-035).

    ``temperature`` None keeps the caller's sampling temperature (Cordis
    presets stay unchanged). ``purpose_consent_revision`` is the revision-bound
    purpose consent, granted only with an explicit plaintext-to-NEAR
    acknowledgement.
    """

    model_id: str
    max_input_tokens: int
    max_output_tokens: int
    # Legacy (#1284): read past and never compared. A stored value stays part
    # of the slot (and so of its profile contract hash) so capability proofs
    # and consent recorded before the upgrade remain bound.
    request_cost_bound_microusd: int | None = None
    enabled: bool = False
    timeout_seconds: float = 30.0
    temperature: float | None = None
    catalog_ttl_hours: int = 24
    purpose_consent_revision: int | None = None
    # Embedding slot only: inputs per request (1-64). ``max_input_tokens`` is
    # then the conservative token bound of the whole batch.
    max_batch_size: int | None = None
    # Release 3 D4 (#1472): operator-only per-slot opt-in to admit OutOfDate TCB
    # ONLY on explicit non-sensitive chat routes (text slot only; tee_verified
    # remains False). Omitted from serialized config when False so existing
    # configuration digests stay byte-identical.
    allow_outdated_tcb: bool = False

    def to_dict(self) -> dict[str, object]:
        """Serialize while omitting unset legacy amounts and default False allow_outdated_tcb."""
        payload = _without_unset_legacy_amounts(asdict(self), "request_cost_bound_microusd")
        if not self.allow_outdated_tcb:
            payload.pop("allow_outdated_tcb", None)
        return payload


@dataclass(frozen=True)
class NearTeeSetup:
    """Closed, versioned NEAR TEE configuration. Disabled with no slot by default.

    The credential itself is absent: ``credential_ref`` names the write-only
    vault entry and ``credential_fingerprint`` is a short comparison value.
    The lane ceiling is the provider-neutral ``inference_lane``; NEAR TEE never
    funds its own.
    """

    schema_version: str = NEAR_TEE_SCHEMA_VERSION
    api_base: str = NEAR_TEE_API_BASE
    credential_ref: str = NEAR_TEE_CREDENTIAL_REF
    credential_fingerprint: str | None = None
    slots: dict[str, NearTeeSlot | None] | None = None


def near_tee_profile_id(slot: str) -> str:
    return f"near_tee.{slot}"


def near_tee_slot_for_profile(profile_id: object) -> str | None:
    if not isinstance(profile_id, str) or not profile_id.startswith("near_tee."):
        return None
    slot = profile_id.removeprefix("near_tee.")
    return slot if slot in NEAR_TEE_IMPLEMENTED_SLOTS else None


def validate_near_tee_slot(slot_name: str, slot: NearTeeSlot) -> None:
    if slot_name not in NEAR_TEE_IMPLEMENTED_SLOTS:
        raise ValueError("near_tee_slot_not_implemented")
    if not isinstance(slot, NearTeeSlot):
        raise ValueError("invalid NEAR TEE slot")
    allowlist = NEAR_TEE_SLOT_ALLOWLISTS[slot_name]
    if not isinstance(slot.model_id, str) or slot.model_id not in allowlist:
        raise ValueError("near_tee_model_not_allowlisted")
    if type(slot.enabled) is not bool:
        raise ValueError("invalid NEAR TEE enabled")
    for field, upper in (("max_input_tokens", allowlist[slot.model_id]),
            ("max_output_tokens", _MAX_NEAR_TEE_OUTPUT_TOKENS),
            ("catalog_ttl_hours", 24)):
        value = getattr(slot, field)
        if type(value) is not int or not 1 <= value <= upper:
            raise ValueError(f"invalid NEAR TEE {field}")
    _validate_legacy_amount(slot.request_cost_bound_microusd, "NEAR TEE request_cost_bound_microusd")
    timeout = slot.timeout_seconds
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= _MAX_NEAR_TEE_TIMEOUT_SECONDS:
        raise ValueError("invalid NEAR TEE timeout_seconds")
    temperature = slot.temperature
    if temperature is not None and (type(temperature) not in (int, float) or not math.isfinite(temperature) or not 0 <= temperature <= 2):
        raise ValueError("invalid NEAR TEE temperature")
    revision = slot.purpose_consent_revision
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("invalid NEAR TEE consent revision")
    if not slot.enabled and revision is not None:
        raise ValueError("disabled NEAR TEE slot has consent")
    batch = slot.max_batch_size
    if slot_name == "embedding":
        if type(batch) is not int or not 1 <= batch <= NEAR_TEE_EMBEDDING_MAX_BATCH:
            raise ValueError("invalid NEAR TEE max_batch_size")
        if slot.max_output_tokens != NEAR_TEE_EMBEDDING_OUTPUT_TOKENS:
            raise ValueError("invalid NEAR TEE embedding max_output_tokens")
        if temperature is not None:
            raise ValueError("NEAR TEE embedding slot has no temperature")
    elif batch is not None:
        raise ValueError("max_batch_size is embedding-only")
    if type(slot.allow_outdated_tcb) is not bool:
        raise ValueError("invalid NEAR TEE allow_outdated_tcb")
    if slot.allow_outdated_tcb and slot_name != "text":
        raise ValueError("near_tee_allow_outdated_tcb_text_slot_only")


def _validate_legacy_amount(value: object, label: str) -> None:
    """A legacy stored amount keeps its old shape; its size is never compared."""
    if value is not None and (type(value) is not int or not 0 <= value <= 1_000_000_000):
        raise ValueError(f"invalid {label}")


def validate_near_tee_setup(setup: NearTeeSetup) -> None:
    if not isinstance(setup, NearTeeSetup):
        raise ValueError("invalid NEAR TEE setup")
    for field, expected in (("schema_version", NEAR_TEE_SCHEMA_VERSION),
            ("api_base", NEAR_TEE_API_BASE), ("credential_ref", NEAR_TEE_CREDENTIAL_REF)):
        if getattr(setup, field) != expected:
            raise ValueError(f"invalid NEAR TEE {field}")
    if setup.credential_fingerprint is not None and (not isinstance(setup.credential_fingerprint, str)
            or re.fullmatch(r"[0-9a-f]{12}", setup.credential_fingerprint) is None):
        raise ValueError("invalid NEAR TEE credential fingerprint")
    slots = setup.slots or {}
    if not isinstance(slots, dict) or set(slots) - set(NEAR_TEE_SLOTS):
        raise ValueError("unsupported NEAR TEE slot")
    for name, slot in slots.items():
        if slot is not None:
            validate_near_tee_slot(name, slot)


def near_tee_slot(configuration: "ModelFabricConfiguration", slot: str) -> NearTeeSlot | None:
    setup = configuration.near_tee
    return None if setup is None else (setup.slots or {}).get(slot)


def near_tee_profile_for_slot(slot_name: str, slot: NearTeeSlot) -> ProviderProfile:
    """Deterministic profile; its contract hash binds proofs and catalog receipts."""
    validate_near_tee_slot(slot_name, slot)
    tasks = tuple(task for task in ("interactive_chat", "agent_reasoning", "report_synthesis", "memory_synthesis",
        "vision_analysis", "memory_embedding") if route_slot_for_task_class(task) == slot_name)
    controls = {"temperature": slot.temperature, "output_limit": slot.max_output_tokens,
        "timeout_seconds": float(slot.timeout_seconds), "input_limit": slot.max_input_tokens,
        "catalog_ttl_hours": slot.catalog_ttl_hours}
    if slot.request_cost_bound_microusd is not None:
        # Legacy slot only: keeps the pre-#1284 contract hash; never compared.
        controls["request_cost_bound_microusd"] = slot.request_cost_bound_microusd
    embedding = slot_name == "embedding"
    if embedding:
        controls["max_batch_size"] = slot.max_batch_size
    if slot_name == "vision":
        controls["max_images_per_request"] = NEAR_TEE_VISION_MAX_IMAGES_PER_REQUEST
    return ProviderProfile(id=near_tee_profile_id(slot_name), provider_kind=NEAR_TEE_PROVIDER_KIND,
        model=slot.model_id, routing_model=slot.model_id, api_base=NEAR_TEE_API_BASE,
        secret_env=NEAR_TEE_SECRET_REF, options={"_seraph_near_tee": controls},
        # Callers needing structured output, streaming, tool use or vision
        # still need that capability's fresh proof on this exact profile
        # (ADR-035); tool use also needs ``tools`` in the slot's current
        # catalog receipt. The vision slot declares no streaming/tool use.
        capabilities=NEAR_TEE_SLOT_CAPABILITIES[slot_name],
        task_class=tasks[0], task_classes=tasks, budget_class="medium",
        enabled=slot.enabled, keyless=False,
        transport_adapter="openai_compatible_embeddings" if embedding else "openai_compatible_chat",
        context_window_tokens=slot.max_input_tokens, max_output_tokens=slot.max_output_tokens,
        cost_microusd=slot.request_cost_bound_microusd,
        cost_source="near_tee_catalog_receipt" if slot.request_cost_bound_microusd is not None else None,
        # Display only (#1284): no cost is compared at dispatch.
        cost_source_updated_at=0.0 if slot.request_cost_bound_microusd is not None else None, max_latency_ms=int(slot.timeout_seconds * 1000),
        safety_notes=("TEE-hosted per NEAR catalog, not verified by Seraph; NEAR receives "
            "requests in plaintext; no end-to-end encryption."))


def near_tee_profiles(configuration: "ModelFabricConfiguration") -> tuple[ProviderProfile, ...]:
    setup = configuration.near_tee
    if setup is None:
        return ()
    return tuple(near_tee_profile_for_slot(name, slot) for name, slot in sorted((setup.slots or {}).items())
        if slot is not None and name in NEAR_TEE_IMPLEMENTED_SLOTS)


def carry_near_tee_consents(setup: NearTeeSetup | None, persisted: "ModelFabricConfiguration",
        revision: int) -> NearTeeSetup | None:
    """Carry a current, unchanged slot consent to the final revision; never resurrect.

    A slot keeps its purpose consent (moved to ``revision``) only when it is
    enabled, identical to the persisted slot apart from the consent revision,
    and the persisted slot was enabled and consented at the persisted revision
    while egress was not globally revoked. Every other slot is left without a
    consent, so this can only preserve consent, never create or widen it.
    """
    if setup is None:
        return None
    prior_setup = persisted.near_tee
    slots = {}
    for name, slot in (setup.slots or {}).items():
        prior = (prior_setup.slots or {}).get(name) if prior_setup is not None else None
        if slot is None:
            slots[name] = None
            continue
        unchanged = prior is not None and replace(prior, purpose_consent_revision=None) == replace(slot, purpose_consent_revision=None)
        current = (prior is not None and prior.enabled and not persisted.egress_revoked
            and prior.purpose_consent_revision == persisted.egress_revision)
        slots[name] = replace(slot, purpose_consent_revision=revision if slot.enabled and unchanged and current else None)
    return replace(setup, slots=slots)


def near_tee_slot_block_reason(configuration: "ModelFabricConfiguration", slot_name: str) -> str | None:
    """Local (no-contact) reason the slot cannot dispatch, or None."""
    if configuration.status != "ready":
        return configuration.error_code or "configuration_unreadable"
    if configuration.egress_revoked:
        return "provider_policy_revoked"
    setup = configuration.near_tee
    slot = near_tee_slot(configuration, slot_name)
    if setup is None or slot is None:
        return "near_tee_slot_unconfigured"
    if slot_provider(configuration, slot_name) != NEAR_TEE_PROVIDER_KIND:
        # ADR-040: the operator moved this slot to their own server.
        return "near_tee_slot_not_selected"
    if not slot.enabled:
        return "near_tee_slot_disabled"
    if slot_name == "embedding" and NEAR_TEE_EMBEDDING_ALIASING_EVIDENCE is None:
        # ADR-035 evidence gate; nothing local or catalog-derived clears it.
        return NEAR_TEE_EMBEDDING_EVIDENCE_REQUIRED
    if slot.purpose_consent_revision != configuration.egress_revision:
        return "near_tee_purpose_consent_required"
    if not setup.credential_fingerprint:
        return "near_tee_credential_required"
    return None


def near_tee_policy_for_runtime(configuration: "ModelFabricConfiguration", runtime_path: str) -> WorkloadPolicy | None:
    """The NEAR TEE route for a canonical runtime path, when usable."""
    from .caller_context import canonical_route_spec
    try:
        slot_name = route_slot_for_task_class(canonical_route_spec(runtime_path).task_class)
    except ValueError:
        return None
    if slot_name not in NEAR_TEE_IMPLEMENTED_SLOTS or near_tee_slot_block_reason(configuration, slot_name):
        return None
    return WorkloadPolicy(runtime_path=runtime_path, egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True, allowed_profile_ids=(near_tee_profile_id(slot_name),),
        allowed_provider_kinds=(NEAR_TEE_PROVIDER_KIND,), fallback_allowed=False)


async def capture_near_tee_credential(*, expected_revision: int, expected_fingerprint: str) -> str:
    """Read the write-only vault key with a fingerprint/revision fence; no env fallback."""
    from src.vault.repository import vault_repository
    configured = read_model_fabric_configuration()
    if (configured.egress_revision != expected_revision or configured.near_tee is None
            or configured.near_tee.credential_fingerprint != expected_fingerprint):
        raise PermissionError("near_tee_credential_revision_changed")
    value = await vault_repository.get(NEAR_TEE_VAULT_KEY)
    if not isinstance(value, str) or not value or len(value) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise PermissionError("near_tee_credential_unavailable")
    current = read_model_fabric_configuration()
    if (current.egress_revision != expected_revision or current.near_tee is None
            or _near_credential_fingerprint(value) != expected_fingerprint):
        raise PermissionError("near_tee_credential_revision_changed")
    return value


NEAR_TEE_CREDENTIAL_BINDING_SCHEMA = "seraph.near.tee.credential.binding.v1"


def _near_tee_credential_binding_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / "near-tee-credential-binding.json"


def _read_near_tee_credential_binding() -> dict | None:
    try:
        payload = json.loads(_near_tee_credential_binding_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(payload, dict) or payload.get("schema_version") != NEAR_TEE_CREDENTIAL_BINDING_SCHEMA
            or not _valid_binding(payload)):
        return None
    return payload


def _valid_binding(entry: object) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("fingerprint"), str)
        and type(entry.get("bound_since")) in (int, float) and math.isfinite(entry["bound_since"]))


def _write_near_tee_credential_binding(current: dict, previous: dict | None) -> None:
    path = _near_tee_credential_binding_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    payload = {"schema_version": NEAR_TEE_CREDENTIAL_BINDING_SCHEMA, "fingerprint": current["fingerprint"],
        "bound_since": float(current["bound_since"])}
    if previous is not None:
        payload["previous"] = {"fingerprint": previous["fingerprint"], "bound_since": float(previous["bound_since"])}
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def record_near_tee_credential_binding(fingerprint: str, *, now: float | None = None) -> float:
    """Record that NEAR TEE capability proofs are bound to ``fingerprint`` from now on.

    ADR-035 amendment 2026-11-14 (#1178): capability checks never expire by
    age, so a deliberate credential change is one of the binding changes that
    requires the one-time setup checks again. Proofs checked before
    ``bound_since`` belong to an earlier credential and no longer count. The
    replaced binding is kept as ``previous`` so a save that fails after this
    point (the configuration still names the old key) restores it instead of
    invalidating proofs for an unchanged key.
    """
    import time as _time
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{12}", fingerprint) is None:
        raise ValueError("invalid NEAR TEE credential fingerprint")
    since = _time.time() if now is None else float(now)
    existing = _read_near_tee_credential_binding()
    if existing is not None and existing["fingerprint"] == fingerprint:
        return float(existing["bound_since"])
    prior = existing.get("previous") if existing is not None else None
    if _valid_binding(prior) and prior["fingerprint"] == fingerprint:
        # Back to the key just replaced (e.g. re-saving key A after a failed
        # key-B save): its binding, and the proofs checked with it, return.
        since = float(prior["bound_since"])
    current = {"fingerprint": existing["fingerprint"], "bound_since": existing["bound_since"]} \
        if existing is not None else None
    _write_near_tee_credential_binding({"fingerprint": fingerprint, "bound_since": since}, current)
    return since


def near_tee_credential_bound_since(fingerprint: str | None = None) -> float | None:
    """Earliest ``checked_at`` a NEAR TEE proof needs for the current credential.

    ``None`` means no credential change has been recorded (proofs from before
    #1178 keep counting while their profile binding matches). This fails open
    on a missing or unreadable record on purpose: a wrong key is caught per
    request by NEAR's own auth refusal; the binding only tracks deliberate key
    changes. When the configured fingerprint is the recorded ``previous`` one
    (a key-change save that failed after recording), that binding is restored.
    Any other mismatch (a change recorded nowhere else) is re-recorded now.
    """
    if fingerprint is None:
        configured = read_model_fabric_configuration()
        fingerprint = configured.near_tee.credential_fingerprint if configured.near_tee is not None else None
    if not fingerprint:
        return None
    payload = _read_near_tee_credential_binding()
    if payload is None:
        return None
    if payload["fingerprint"] == fingerprint:
        return float(payload["bound_since"])
    try:
        # Restores the ``previous`` binding when it names this key.
        return record_near_tee_credential_binding(fingerprint)
    except (OSError, ValueError):
        # Fail open (see above): never a reason to block a request.
        return None


def _near_tee_slot_from_payload(raw: object) -> NearTeeSlot:
    declared = set(NearTeeSlot.__dataclass_fields__)
    required = {"model_id", "max_input_tokens", "max_output_tokens"}
    if not isinstance(raw, dict) or not required <= set(raw) <= declared:
        raise ValueError("NEAR TEE slot must contain exactly the declared fields")
    return NearTeeSlot(**raw)


def _near_tee_from_payload(raw: object) -> NearTeeSetup:
    if not isinstance(raw, dict) or set(raw) - set(NearTeeSetup.__dataclass_fields__):
        raise ValueError("invalid NEAR TEE setup fields")
    values = dict(raw)
    slots = values.get("slots")
    if slots is not None:
        if not isinstance(slots, dict):
            raise ValueError("invalid NEAR TEE slots")
        values["slots"] = {name: (None if item is None else _near_tee_slot_from_payload(item))
            for name, item in slots.items()}
    try:
        setup = NearTeeSetup(**values)
    except TypeError as exc:
        raise ValueError("invalid NEAR TEE setup") from exc
    validate_near_tee_setup(setup)
    return setup


_LEGACY_AMOUNT_FIELDS = ("spend_ceiling_microusd", "request_cost_bound_microusd", "request_reserve_review_microusd")


def _without_unset_legacy_amounts(payload: dict[str, object], *fields: str) -> dict[str, object]:
    """Omit legacy amount keys when none is set; a stored set is written back unchanged.

    A file saved before #1284 always carried its amounts (and a null reserve
    review), so its payload and policy digest stay byte-identical (#1284).
    """
    present = [field for field in (fields or _LEGACY_AMOUNT_FIELDS) if field in payload]
    if all(payload[field] is None for field in present):
        for field in present:
            del payload[field]
    return payload


def _near_tee_payload(setup: NearTeeSetup) -> dict[str, object]:
    payload = asdict(setup)
    payload["slots"] = {
        name: (None if slot is None else slot.to_dict())
        for name, slot in (setup.slots or {}).items()
    }
    return payload


def validate_inference_lane(lane: InferenceLaneConfig) -> None:
    if not isinstance(lane, InferenceLaneConfig) or lane.schema_version != INFERENCE_LANE_SCHEMA_VERSION:
        raise ValueError("unsupported inference lane schema")
    for field, lower, upper in (("max_queued", 1, _MAX_OPENROUTER_QUEUE), ("max_inflight", 1, _MAX_REMOTE_INFLIGHT),
            ("max_outstanding_per_owner", 1, _MAX_OPENROUTER_OWNER_OUTSTANDING),
            ("max_retries", 0, _MAX_OPENROUTER_RETRIES)):
        value = getattr(lane, field)
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f"invalid inference lane {field}")
    for field in ("spend_ceiling_microusd", "request_reserve_review_microusd"):
        _validate_legacy_amount(getattr(lane, field), f"inference lane {field}")
    mode_value: str | None = None
    if lane.concurrency_mode is not None:
        if isinstance(lane.concurrency_mode, LaneConcurrencyMode):
            mode_value = lane.concurrency_mode.value
        elif type(lane.concurrency_mode) is str and lane.concurrency_mode in {
            item.value for item in LaneConcurrencyMode
        }:
            mode_value = lane.concurrency_mode
        else:
            raise ValueError("invalid inference lane concurrency_mode")
    if lane.interactive_reserve is not None:
        if type(lane.interactive_reserve) is not int:
            raise ValueError("invalid inference lane interactive_reserve")
        if lane.max_inflight == 1:
            if lane.interactive_reserve != 0:
                raise ValueError("invalid inference lane interactive_reserve")
        elif not 0 <= lane.interactive_reserve < lane.max_inflight:
            raise ValueError("invalid inference lane interactive_reserve")
    if mode_value == LaneConcurrencyMode.SERIAL_LOCAL_GPU.value:
        if lane.max_inflight != 1:
            raise ValueError("invalid inference lane max_inflight for serial_local_gpu")
        if lane.interactive_reserve not in (None, 0):
            raise ValueError("invalid inference lane interactive_reserve for serial_local_gpu")


def _inference_lane_from_payload(payload: object) -> InferenceLaneConfig:
    declared = set(InferenceLaneConfig.__dataclass_fields__)
    if not isinstance(payload, dict) or set(payload) - declared:
        raise ValueError("inference lane must contain only the declared fields")
    values = dict(payload)
    if isinstance(values.get("concurrency_mode"), LaneConcurrencyMode):
        values["concurrency_mode"] = values["concurrency_mode"].value
    lane = InferenceLaneConfig(**values)
    validate_inference_lane(lane)
    return lane


def migrate_inference_lane(openrouter_setup: "OpenRouterSetup | None",
        near_text: "NearTextSetup | None") -> InferenceLaneConfig | None:
    """Pure projection of the legacy queue bounds into the neutral lane.

    Copies only the queue and concurrency bounds (#1284: no amount); it never
    touches ledgers, reservations or revisions, and makes no provider contact.
    """
    if openrouter_setup is not None:
        lane = InferenceLaneConfig(
            max_queued=openrouter_setup.max_queued,
            max_inflight=openrouter_setup.max_inflight,
            max_outstanding_per_owner=openrouter_setup.max_outstanding_per_owner,
            max_retries=openrouter_setup.max_retries,
        )
    elif near_text is not None:
        lane = InferenceLaneConfig()
    else:
        return None
    validate_inference_lane(lane)
    return lane


def default_lane_concurrency_mode(configuration: "ModelFabricConfiguration") -> LaneConcurrencyMode:
    """Derive default lane concurrency mode from the active slot provider class.

    Operator own-server routes default to ``SERIAL_LOCAL_GPU`` (single slot,
    cooperative preemption enabled). Cloud routes (NEAR TEE) and unconfigured
    routes default to ``CONCURRENT_REMOTE`` (local-GPU preemption disabled even
    when ``max_inflight == 1``).
    """
    if configuration.own_server is not None:
        for name in ("text", "vision", "embedding"):
            if (
                slot_provider(configuration, name) == OWN_SERVER_PROVIDER_KIND
                and own_server_slot(configuration, name) is not None
            ):
                return LaneConcurrencyMode.SERIAL_LOCAL_GPU
    return LaneConcurrencyMode.CONCURRENT_REMOTE


def effective_inference_lane(configuration: "ModelFabricConfiguration") -> InferenceLaneConfig | None:
    """The persisted lane, or its pure migration when not yet published."""
    if configuration.inference_lane is not None:
        return configuration.inference_lane
    return migrate_inference_lane(configuration.openrouter_setup, configuration.near_text)


def retire_openrouter_setup(setup: "OpenRouterSetup | None") -> "OpenRouterSetup | None":
    """Route-scoped revoke of stored OpenRouter routes (ADR-035).

    Disables every stored route, drops purpose consents and withdraws cloud
    egress acknowledgement, so an older binary cannot resume contact. Model
    ids, credential metadata and bounds stay readable for reconciliation.
    Global egress (and therefore NEAR) is not fenced by this projection.
    """
    if setup is None:
        return None
    routes = setup.routes
    if routes is not None:
        routes = {slot: (replace(route, enabled=False) if route is not None else None) for slot, route in routes.items()}
    return replace(setup, routes=routes,
        purpose_consents={} if setup.purpose_consents is not None or routes is not None else None,
        cloud_egress_acknowledged=False)


def openrouter_setup_is_retired(setup: "OpenRouterSetup | None") -> bool:
    return setup is not None and retire_openrouter_setup(setup) == setup


def validate_near_text_setup(setup: NearTextSetup) -> None:
    for field, expected in (("schema_version", NEAR_TEXT_SCHEMA_VERSION),
            ("profile_id", NEAR_TEXT_PROFILE_ID), ("model_id", NEAR_TEXT_MODEL_ID),
            ("api_base", NEAR_TEXT_API_BASE), ("credential_ref", NEAR_TEXT_CREDENTIAL_REF)):
        if getattr(setup, field) != expected:
            raise ValueError(f"invalid NEAR {field}")
    if type(setup.enabled) is not bool:
        raise ValueError("invalid NEAR enabled")
    value = setup.max_output_tokens
    if type(value) is not int or not 1 <= value <= 1024:
        raise ValueError("invalid NEAR max_output_tokens")
    for field in ("request_cost_bound_microusd", "spend_ceiling_microusd"):
        _validate_legacy_amount(getattr(setup, field), f"NEAR {field}")
    value = setup.timeout_seconds
    if type(value) not in (int, float) or not math.isfinite(value) or not 1 <= value <= 45:
        raise ValueError("invalid NEAR timeout_seconds")
    if setup.credential_fingerprint is not None and (not isinstance(setup.credential_fingerprint, str)
            or re.fullmatch(r"[0-9a-f]{12}", setup.credential_fingerprint) is None):
        raise ValueError("invalid NEAR credential fingerprint")
    revision = setup.plaintext_egress_consent_revision
    if revision is not None and (type(revision) is not int or revision < 1):
        raise ValueError("invalid NEAR consent revision")
    if not setup.enabled and revision is not None:
        raise ValueError("disabled NEAR route has consent")


def near_text_profile_for_setup(setup: NearTextSetup) -> ProviderProfile:
    validate_near_text_setup(setup)
    return ProviderProfile(id=NEAR_TEXT_PROFILE_ID, provider_kind="near", model=NEAR_TEXT_MODEL_ID,
        api_base=NEAR_TEXT_API_BASE, secret_env=NEAR_TEXT_CREDENTIAL_REF,
        capabilities=("text",), task_class="near_text_native", enabled=setup.enabled,
        max_output_tokens=setup.max_output_tokens, max_latency_ms=int(setup.timeout_seconds * 1000),
        safety_notes="NEAR receives plaintext over HTTPS; no TEE or E2EE verification.")


async def capture_near_text_credential(*, expected_revision: int, expected_fingerprint: str) -> str:
    from .effective_policy import current_near_text_policy
    from src.vault.repository import vault_repository
    configured, digest = current_near_text_policy()
    if configured.egress_revision != expected_revision or configured.near_text.credential_fingerprint != expected_fingerprint:
        raise PermissionError("near_text_credential_revision_changed")
    value = await vault_repository.get("near_text_api_key")
    if not isinstance(value, str) or not value or len(value) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise PermissionError("near_text_credential_unavailable")
    current, current_digest = current_near_text_policy()
    if current_digest != digest or current.egress_revision != expected_revision or _near_credential_fingerprint(value) != expected_fingerprint:
        raise PermissionError("near_text_credential_revision_changed")
    return value


def _near_credential_fingerprint(value: str) -> str:
    import hashlib
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


# ── ADR-040: the operator's own model server ─────────────────────────────
OWN_SERVER_SCHEMA_VERSION = "seraph.own_server.setup.v1"
OWN_SERVER_ENDPOINT_SCHEMA_VERSION = "seraph.own_server.endpoint.v1"
OWN_SERVER_PROVIDER_KIND = "own_server"
OWN_SERVER_CREDENTIAL_REF = "vault:own_server_api_key"
OWN_SERVER_VAULT_KEY = "own_server_api_key"
OWN_SERVER_SECRET_REF = "OWN_SERVER_API_KEY"
# Every slot can run on the operator's own server: ``text`` since ADR-040
# PR 2, ``vision`` and ``embedding`` since PR 4.
OWN_SERVER_SLOTS = ("text", "vision", "embedding")
OWN_SERVER_IMPLEMENTED_SLOTS = ("text", "vision", "embedding")
LOCAL_ONNX_PROVIDER_KIND = "local_onnx"
LOCAL_ONNX_IMPLEMENTED_SLOTS = ("embedding",)
LOCAL_ONNX_SCHEMA_VERSION = "seraph.local_onnx.embedding.v1"
LOCAL_ONNX_EMBEDDING_ALLOWLIST: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "BAAI/bge-small-en-v1.5": (384, 512),
        "intfloat/multilingual-e5-small": (384, 512),
    }
)
SLOT_PROVIDER_KINDS = (NEAR_TEE_PROVIDER_KIND, OWN_SERVER_PROVIDER_KIND, LOCAL_ONNX_PROVIDER_KIND)
OWN_SERVER_SLOT_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "text": ("text", "structured_output", "streaming", "tool_use"),
    # One screenshot per request; structured output is requested only when a
    # passing structured-output check exists for the exact profile.
    "vision": ("vision", "structured_output"),
    "embedding": ("embedding",),
}
OWN_SERVER_EMBEDDING_MAX_BATCH = 64
OWN_SERVER_EMBEDDING_DEFAULT_BATCH = 16
# ADR-040 "Test": the embedding slot needs one passing Test for its current
# binding (endpoint revision, model, profile hash) because the measured
# dimension keys the vector namespace. It never expires by age.
OWN_SERVER_EMBEDDING_TEST_REQUIRED = "own_server_embedding_test_required"
OWN_SERVER_TESTS_SCHEMA_VERSION = "seraph.own_server.tests.v1"
OWN_SERVER_MAX_INPUT_TOKENS = 2_097_152
OWN_SERVER_MAX_OUTPUT_TOKENS = 131_072
OWN_SERVER_MAX_TIMEOUT_SECONDS = 600.0
OWN_SERVER_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high"})
from .receipts import OWN_SERVER_COST_SOURCE, OWN_SERVER_PRICING_BASIS  # noqa: E402,F401  (one definition)


@dataclass(frozen=True)
class OwnServerSlot:
    """One slot served by the operator's own server (ADR-040).

    ``purpose_consent_revision`` is the revision-bound purpose consent;
    ``consent_endpoint_revision`` binds it to the checked endpoint revision.
    Consent is also bound to the provider and model: switching the slot's
    provider, a new endpoint revision or another model withdraws it.
    """

    model_id: str
    max_input_tokens: int
    max_output_tokens: int
    enabled: bool = False
    timeout_seconds: float = 120.0
    temperature: float | None = None
    purpose_consent_revision: int | None = None
    consent_endpoint_revision: int | None = None
    # Embedding slot only: inputs per ``/embeddings`` request (None: the default).
    max_batch_size: int | None = None
    # Non-embedding slots: optional OpenAI reasoning_effort hint (e.g. "none", "high").
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class OwnServerSetup:
    """Closed, versioned own-server policy. Absent (all slots NEAR AI) by default.

    ``slot_providers`` is the per-slot "Where models run" choice; an absent
    slot is NEAR AI. The checked endpoint record (resolved addresses, model
    list, endpoint revision) lives beside this policy in
    ``own-server-endpoint.json`` so a "Check server" click never republishes
    the provider policy. ``endpoint_revision_floor`` keeps the highest
    endpoint revision a save has seen, so a lost or deleted record never lets
    a revision repeat for the workspace.
    """

    schema_version: str = OWN_SERVER_SCHEMA_VERSION
    base_url: str | None = None
    credential_ref: str | None = None
    credential_fingerprint: str | None = None
    slot_providers: dict[str, str] | None = None
    slots: dict[str, OwnServerSlot | None] | None = None
    endpoint_revision_floor: int = 0


@dataclass(frozen=True)
class OwnServerEndpoint:
    """The stored result of the last successful "Check server" (ADR-040)."""

    base_url: str
    scheme: str
    host: str
    port: int
    path: str
    addresses: tuple[str, ...]
    checked_at: str
    revision: int
    models: tuple[str, ...] = ()
    models_dropped: int = 0
    # Highest revision ever issued here (>= ``revision``).
    last_revision: int = 0
    # Set when a request found another address set; cleared only by a check.
    address_changed: bool = False
    schema_version: str = OWN_SERVER_ENDPOINT_SCHEMA_VERSION
    # Optional per-model metadata discovered from Hangar GET /v1/models.
    model_metadata: dict[str, dict[str, object]] | None = None


def own_server_profile_id(slot: str) -> str:
    return f"own_server.{slot}"


def own_server_slot_for_profile(profile_id: object) -> str | None:
    if not isinstance(profile_id, str) or not profile_id.startswith("own_server."):
        return None
    slot = profile_id.removeprefix("own_server.")
    return slot if slot in OWN_SERVER_IMPLEMENTED_SLOTS else None


def slot_provider(configuration: "ModelFabricConfiguration", slot: str) -> str:
    """The operator's provider choice for ``slot`` (NEAR AI unless chosen)."""
    setup = getattr(configuration, "own_server", None)
    if setup is not None and slot in (setup.slot_providers or {}):
        return (setup.slot_providers or {})[slot]
    if slot == "embedding":
        local_onnx = getattr(configuration, "local_onnx_embedding", None)
        if local_onnx is not None and local_onnx.enabled:
            return LOCAL_ONNX_PROVIDER_KIND
    return NEAR_TEE_PROVIDER_KIND


def validate_slot_provider(slot_name: str, provider_kind: str) -> None:
    """Validate that a provider kind is supported for the named slot."""
    if slot_name not in OWN_SERVER_SLOTS:
        raise ValueError("unsupported slot")
    if provider_kind not in SLOT_PROVIDER_KINDS:
        raise ValueError("unsupported slot provider")
    if provider_kind == OWN_SERVER_PROVIDER_KIND and slot_name not in OWN_SERVER_IMPLEMENTED_SLOTS:
        raise ValueError("own_server_slot_not_implemented")
    if provider_kind == LOCAL_ONNX_PROVIDER_KIND and slot_name not in LOCAL_ONNX_IMPLEMENTED_SLOTS:
        raise ValueError("local_onnx_slot_not_implemented")


@dataclass(frozen=True)
class LocalOnnxEmbeddingSlot:
    """Local CPU ONNX embedding model slot (zero network / provider egress)."""

    model_id: str
    model_dir: str | None = None
    expected_sha256: str | None = None
    batch_size: int = 32
    enabled: bool = False
    schema_version: str = LOCAL_ONNX_SCHEMA_VERSION


def validate_local_onnx_embedding_slot(slot: LocalOnnxEmbeddingSlot) -> None:
    """Validate local CPU ONNX embedding configuration without loading weights."""
    if not isinstance(slot, LocalOnnxEmbeddingSlot):
        raise ValueError("invalid local_onnx embedding slot")
    if slot.schema_version != LOCAL_ONNX_SCHEMA_VERSION:
        raise ValueError("unsupported local_onnx embedding schema")
    if not isinstance(slot.model_id, str) or slot.model_id not in LOCAL_ONNX_EMBEDDING_ALLOWLIST:
        raise ValueError("local_onnx_model_not_allowlisted")
    if type(slot.enabled) is not bool:
        raise ValueError("invalid local_onnx enabled")
    if type(slot.batch_size) is not int or not 1 <= slot.batch_size <= 64:
        raise ValueError("invalid local_onnx batch_size")
    if slot.model_dir is not None:
        if (
            not isinstance(slot.model_dir, str)
            or not slot.model_dir.strip()
            or len(slot.model_dir) > 1024
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in slot.model_dir)
            or ".." in Path(slot.model_dir).parts
        ):
            raise ValueError("invalid local_onnx model_dir")
    if slot.expected_sha256 is not None:
        if (
            not isinstance(slot.expected_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", slot.expected_sha256) is None
        ):
            raise ValueError("invalid local_onnx expected_sha256")


def _local_onnx_embedding_from_payload(raw: object) -> LocalOnnxEmbeddingSlot:
    declared = set(LocalOnnxEmbeddingSlot.__dataclass_fields__)
    if not isinstance(raw, dict) or "model_id" not in raw or set(raw) - declared:
        raise ValueError("local_onnx embedding slot must contain only the declared fields")
    try:
        slot = LocalOnnxEmbeddingSlot(**raw)
    except TypeError as exc:
        raise ValueError("invalid local_onnx embedding slot") from exc
    validate_local_onnx_embedding_slot(slot)
    return slot


def _fingerprint_ok(value: object) -> bool:
    return value is None or (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12}", value) is not None)


def validate_own_server_slot(slot_name: str, slot: OwnServerSlot) -> None:
    from .own_server_endpoint import bounded_model_id
    if slot_name not in OWN_SERVER_SLOTS:
        raise ValueError("unsupported own server slot")
    if not isinstance(slot, OwnServerSlot):
        raise ValueError("invalid own server slot")
    if bounded_model_id(slot.model_id) is None:
        raise ValueError("invalid own server model_id")
    if type(slot.enabled) is not bool:
        raise ValueError("invalid own server enabled")
    for field, upper in (("max_input_tokens", OWN_SERVER_MAX_INPUT_TOKENS),
            ("max_output_tokens", OWN_SERVER_MAX_OUTPUT_TOKENS)):
        value = getattr(slot, field)
        if type(value) is not int or not 1 <= value <= upper:
            raise ValueError(f"invalid own server {field}")
    timeout = slot.timeout_seconds
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= OWN_SERVER_MAX_TIMEOUT_SECONDS:
        raise ValueError("invalid own server timeout_seconds")
    temperature = slot.temperature
    if temperature is not None and (type(temperature) not in (int, float) or not math.isfinite(temperature)
            or not 0 <= temperature <= 2):
        raise ValueError("invalid own server temperature")
    for field in ("purpose_consent_revision", "consent_endpoint_revision"):
        value = getattr(slot, field)
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"invalid own server {field}")
    if (slot.purpose_consent_revision is None) != (slot.consent_endpoint_revision is None):
        raise ValueError("own server consent must name its endpoint revision")
    if not slot.enabled and slot.purpose_consent_revision is not None:
        raise ValueError("disabled own server slot has consent")
    if slot_name not in OWN_SERVER_IMPLEMENTED_SLOTS and (slot.enabled or slot.purpose_consent_revision is not None):
        raise ValueError("own_server_slot_not_implemented")
    batch = slot.max_batch_size
    if slot_name == "embedding":
        if batch is not None and (type(batch) is not int or not 1 <= batch <= OWN_SERVER_EMBEDDING_MAX_BATCH):
            raise ValueError("invalid own server max_batch_size")
    elif batch is not None:
        raise ValueError("max_batch_size is embedding-only")
    if slot.reasoning_effort is not None:
        if slot_name == "embedding":
            raise ValueError("reasoning_effort is not supported for embedding")
        if type(slot.reasoning_effort) is not str or slot.reasoning_effort not in OWN_SERVER_REASONING_EFFORTS:
            raise ValueError("invalid own server reasoning_effort")


def own_server_batch_size(slot: OwnServerSlot) -> int:
    """Inputs per embeddings request for an own-server embedding slot."""
    return int(slot.max_batch_size or OWN_SERVER_EMBEDDING_DEFAULT_BATCH)


def validate_own_server_setup(setup: OwnServerSetup) -> None:
    from .own_server_endpoint import OwnServerError, address_refusal, parse_base_url
    if not isinstance(setup, OwnServerSetup) or setup.schema_version != OWN_SERVER_SCHEMA_VERSION:
        raise ValueError("invalid own server setup")
    if setup.base_url is not None:
        try:
            base = parse_base_url(setup.base_url)
        except OwnServerError as exc:
            raise ValueError(exc.code) from None
        if base.base_url != setup.base_url:
            raise ValueError("own server base_url is not normalized")
        if base.ip_literal and (reason := address_refusal(base.host, base.port, seraph_ports=frozenset())):
            # Seraph's own loopback ports are judged again at check time.
            raise ValueError(reason)
    if (setup.credential_ref is None) != (setup.credential_fingerprint is None):
        raise ValueError("own server credential reference and fingerprint go together")
    if setup.credential_ref not in (None, OWN_SERVER_CREDENTIAL_REF) or not _fingerprint_ok(setup.credential_fingerprint):
        raise ValueError("invalid own server credential")
    if type(setup.endpoint_revision_floor) is not int or setup.endpoint_revision_floor < 0:
        raise ValueError("invalid own server endpoint revision floor")
    providers = setup.slot_providers or {}
    if not isinstance(providers, dict) or set(providers) - set(OWN_SERVER_SLOTS):
        raise ValueError("unsupported own server slot provider")
    for name, provider in providers.items():
        if provider not in SLOT_PROVIDER_KINDS:
            raise ValueError("unsupported slot provider")
        if provider == OWN_SERVER_PROVIDER_KIND and name not in OWN_SERVER_IMPLEMENTED_SLOTS:
            raise ValueError("own_server_slot_not_implemented")
        if provider == LOCAL_ONNX_PROVIDER_KIND and name not in LOCAL_ONNX_IMPLEMENTED_SLOTS:
            raise ValueError("local_onnx_slot_not_implemented")
    slots = setup.slots or {}
    if not isinstance(slots, dict) or set(slots) - set(OWN_SERVER_SLOTS):
        raise ValueError("unsupported own server slot")
    for name, slot in slots.items():
        if slot is not None:
            validate_own_server_slot(name, slot)
            if slot.purpose_consent_revision is not None and providers.get(name) != OWN_SERVER_PROVIDER_KIND:
                raise ValueError("own server consent requires the own server provider")


def _own_server_slot_from_payload(raw: object) -> OwnServerSlot:
    declared = set(OwnServerSlot.__dataclass_fields__)
    required = {"model_id", "max_input_tokens", "max_output_tokens"}
    if not isinstance(raw, dict) or not required <= set(raw) <= declared:
        raise ValueError("own server slot must contain exactly the declared fields")
    return OwnServerSlot(**raw)


def _own_server_from_payload(raw: object) -> OwnServerSetup:
    if not isinstance(raw, dict) or set(raw) - set(OwnServerSetup.__dataclass_fields__):
        raise ValueError("invalid own server setup fields")
    values = dict(raw)
    slots = values.get("slots")
    if slots is not None:
        if not isinstance(slots, dict):
            raise ValueError("invalid own server slots")
        values["slots"] = {name: (None if item is None else _own_server_slot_from_payload(item))
            for name, item in slots.items()}
    try:
        setup = OwnServerSetup(**values)
    except TypeError as exc:
        raise ValueError("invalid own server setup") from exc
    validate_own_server_setup(setup)
    return setup


def _own_server_payload(setup: OwnServerSetup) -> dict[str, object]:
    payload = asdict(setup)
    payload["slots"] = {name: (None if slot is None else _own_server_slot_payload(slot))
        for name, slot in (setup.slots or {}).items()}
    return payload


def _own_server_slot_payload(slot: OwnServerSlot) -> dict[str, object]:
    payload = asdict(slot)
    if payload.get("max_batch_size") is None:
        # Absent unless set, so a stored text slot (and its policy digest)
        # reads back exactly as before PR 4.
        payload.pop("max_batch_size", None)
    if payload.get("reasoning_effort") is None:
        payload.pop("reasoning_effort", None)
    return payload


def own_server_endpoint_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / "own-server-endpoint.json"


def _endpoint_from_payload(payload: object) -> OwnServerEndpoint | None:
    from .own_server_endpoint import OwnServerError, _sanitize_model_metadata, bounded_model_id, parse_base_url, sorted_addresses
    if not isinstance(payload, dict) or set(payload) - set(OwnServerEndpoint.__dataclass_fields__):
        return None
    try:
        values = dict(payload)
        values["addresses"] = tuple(values.get("addresses") or ())
        values["models"] = tuple(values.get("models") or ())
        record = OwnServerEndpoint(**values)
        base = parse_base_url(record.base_url)
    except (TypeError, ValueError, OwnServerError):
        return None
    if (record.schema_version != OWN_SERVER_ENDPOINT_SCHEMA_VERSION or base.base_url != record.base_url
            or (base.scheme, base.host, base.port, base.path) != (record.scheme, record.host, record.port, record.path)
            or type(record.revision) is not int or record.revision < 1
            or type(record.last_revision) is not int or record.last_revision < record.revision
            or type(record.models_dropped) is not int or record.models_dropped < 0
            or type(record.address_changed) is not bool or not isinstance(record.checked_at, str)
            or len(record.models) > 256 or any(bounded_model_id(model) != model for model in record.models)):
        return None
    if record.model_metadata is not None:
        if (not isinstance(record.model_metadata, dict) or len(record.model_metadata) > 256
                or any(
                    not isinstance(k, str)
                    or k not in record.models
                    or not isinstance(v, dict)
                    or not v
                    or v != _sanitize_model_metadata(v)
                    for k, v in record.model_metadata.items()
                )):
            return None
    try:
        if not record.addresses or sorted_addresses(record.addresses) != record.addresses:
            return None
    except ValueError:
        return None
    return record


# One process-wide lock around every endpoint-record read-modify-write: a
# check (event loop) and an address-change marker (worker threads) compare
# under it, so a newer record is never overwritten by an older one.
_OWN_SERVER_ENDPOINT_LOCK = RLock()


def own_server_candidate_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / "own-server-endpoint-candidate.json"


def _read_endpoint_file(path: Path) -> OwnServerEndpoint | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _endpoint_from_payload(payload)


def read_own_server_endpoint() -> OwnServerEndpoint | None:
    """The stored endpoint record, or None (missing or unreadable: not checked)."""
    return _read_endpoint_file(own_server_endpoint_path())


def read_own_server_candidate() -> OwnServerEndpoint | None:
    """The last check of an address that is not the saved one, or None."""
    return _read_endpoint_file(own_server_candidate_path())


def own_server_last_revision() -> int:
    """The highest endpoint revision on disk (saved and candidate), even when unusable."""
    highest = 0
    for path in (own_server_endpoint_path(), own_server_candidate_path()):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        value = payload.get("last_revision") if isinstance(payload, dict) else None
        if type(value) is int and value > highest:
            highest = value
    return highest


def _write_endpoint_file(path: Path, record: OwnServerEndpoint) -> None:
    if _endpoint_from_payload(_endpoint_payload(record)) != record:
        raise ValueError("invalid own server endpoint record")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Unique per process, thread and write; the declared ``.<name>.<digits>.tmp`` staging shape.
    temporary = path.with_name(f".{path.name}.{os.getpid()}{threading.get_ident()}{secrets.randbelow(10**9):09d}.tmp")
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(_endpoint_payload(record), handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_own_server_endpoint(record: OwnServerEndpoint, *, candidate: bool = False) -> None:
    """Store a checked endpoint record; never replaces a newer one.

    ``candidate`` stores the check of an address that is not saved yet, so a
    working saved slot keeps its own record until the save (ADR-040).
    Raises ``ValueError`` when the stored record is newer.
    """
    path = own_server_candidate_path() if candidate else own_server_endpoint_path()
    with _OWN_SERVER_ENDPOINT_LOCK:
        if record.last_revision < own_server_last_revision():
            raise ValueError("own_server_endpoint_record_newer")
        current = _read_endpoint_file(path)
        if current is not None and current.revision > record.revision:
            raise ValueError("own_server_endpoint_record_newer")
        _write_endpoint_file(path, record)


def promote_own_server_candidate(base_url: str) -> OwnServerEndpoint | None:
    """Make the candidate check of ``base_url`` the saved record (after the save).

    None when there is no candidate for ``base_url`` (nothing changes).
    """
    with _OWN_SERVER_ENDPOINT_LOCK:
        candidate = read_own_server_candidate()
        if candidate is None or candidate.base_url != base_url:
            return None
        current = read_own_server_endpoint()
        if current is not None and current.base_url == base_url and current.revision >= candidate.revision:
            return current
        record = replace(candidate, last_revision=max(candidate.last_revision, own_server_last_revision()))
        _write_endpoint_file(own_server_endpoint_path(), record)
        own_server_candidate_path().unlink(missing_ok=True)
        return record


def _endpoint_payload(record: OwnServerEndpoint) -> dict[str, object]:
    payload = asdict(record)
    payload["addresses"] = list(record.addresses)
    payload["models"] = list(record.models)
    if payload.get("model_metadata") is None:
        payload.pop("model_metadata", None)
    return payload


def mark_own_server_address_changed(record: OwnServerEndpoint) -> None:
    """Block the slot with ``own_server_address_changed`` until the next check.

    Compared and written under the endpoint lock, and only while the stored
    record is still the one the request pinned, so a concurrent check is
    never overwritten by a stale marker.
    """
    with _OWN_SERVER_ENDPOINT_LOCK:
        current = read_own_server_endpoint()
        if current is None or current.address_changed or (current.revision, current.addresses, current.base_url) != (
                record.revision, record.addresses, record.base_url):
            return
        try:
            _write_endpoint_file(own_server_endpoint_path(), replace(current, address_changed=True))
        except (OSError, ValueError):
            # The request itself is refused either way; the marker only keeps it so.
            pass


def own_server_slot(configuration: "ModelFabricConfiguration", slot: str) -> OwnServerSlot | None:
    setup = getattr(configuration, "own_server", None)
    return None if setup is None else (setup.slots or {}).get(slot)


def own_server_endpoint_for(configuration: "ModelFabricConfiguration",
                            record: OwnServerEndpoint | None = None) -> OwnServerEndpoint | None:
    """The stored record when it belongs to the configured base URL."""
    setup = getattr(configuration, "own_server", None)
    if setup is None or setup.base_url is None:
        return None
    record = read_own_server_endpoint() if record is None else record
    return record if record is not None and record.base_url == setup.base_url else None


def own_server_profile_for_slot(slot_name: str, slot: OwnServerSlot, setup: OwnServerSetup,
                                endpoint: OwnServerEndpoint | None = None) -> ProviderProfile:
    """Deterministic profile for one own-server slot (no contact)."""
    validate_own_server_slot(slot_name, slot)
    if slot_name not in OWN_SERVER_IMPLEMENTED_SLOTS:
        raise ValueError("own_server_slot_not_implemented")
    if setup.base_url is None:
        raise ValueError("own_server_base_url_required")
    tasks = tuple(task for task in ("interactive_chat", "agent_reasoning", "report_synthesis", "memory_synthesis",
        "vision_analysis", "memory_embedding") if route_slot_for_task_class(task) == slot_name)
    embedding = slot_name == "embedding"
    controls: dict[str, object] = {
        "temperature": None if embedding else slot.temperature,
        "output_limit": slot.max_output_tokens,
        "timeout_seconds": float(slot.timeout_seconds),
        "input_limit": slot.max_input_tokens,
        "endpoint_revision": endpoint.revision if endpoint is not None else None,
    }
    if embedding:
        controls["max_batch_size"] = own_server_batch_size(slot)
    elif slot.reasoning_effort is not None:
        controls["reasoning_effort"] = slot.reasoning_effort
    if slot_name == "vision":
        controls["max_images_per_request"] = NEAR_TEE_VISION_MAX_IMAGES_PER_REQUEST
    keyed = setup.credential_fingerprint is not None
    timeout_ms = int(slot.timeout_seconds * 1000)
    return ProviderProfile(id=own_server_profile_id(slot_name), provider_kind=OWN_SERVER_PROVIDER_KIND,
        model=slot.model_id, routing_model=slot.model_id, api_base=setup.base_url,
        secret_env=OWN_SERVER_SECRET_REF if keyed else "", keyless=not keyed,
        options={"_seraph_own_server": controls}, capabilities=OWN_SERVER_SLOT_CAPABILITIES[slot_name],
        task_class=tasks[0], task_classes=tasks, budget_class="medium", enabled=slot.enabled,
        transport_adapter="openai_compatible_embeddings" if embedding else "openai_compatible_chat",
        context_window_tokens=slot.max_input_tokens,
        max_output_tokens=slot.max_output_tokens, max_latency_ms=timeout_ms, local_resource_ms=timeout_ms,
        safety_notes=own_server_label(setup.base_url, slot_name) or "")


def own_server_label(base_url: str | None, slot_name: str = "text") -> str | None:
    """The honest label: what happens to the data, never what Seraph hopes."""
    if base_url is None:
        return None
    from .own_server_endpoint import parse_base_url
    base = parse_base_url(base_url)
    what = {"vision": "screenshots", "embedding": "memory text"}.get(slot_name, "text")
    verb = "are" if slot_name == "vision" else "is"
    how = "over HTTPS" if base.scheme == "https" else "unencrypted"
    return f"Your own server — {what} {verb} sent {how} to {base.host}"


def own_server_profiles(configuration: "ModelFabricConfiguration") -> tuple[ProviderProfile, ...]:
    setup = getattr(configuration, "own_server", None)
    if setup is None or setup.base_url is None:
        return ()
    endpoint = own_server_endpoint_for(configuration)
    return tuple(own_server_profile_for_slot(name, slot, setup, endpoint)
        for name, slot in sorted((setup.slots or {}).items())
        if slot is not None and name in OWN_SERVER_IMPLEMENTED_SLOTS)


def own_server_slot_block_reason(configuration: "ModelFabricConfiguration", slot_name: str,
                                 endpoint: OwnServerEndpoint | None = None) -> str | None:
    """Local (no-contact) reason an own-server slot cannot dispatch, or None."""
    if configuration.status != "ready":
        return configuration.error_code or "configuration_unreadable"
    if configuration.egress_revoked:
        return "provider_policy_revoked"
    setup = getattr(configuration, "own_server", None)
    if setup is None or slot_provider(configuration, slot_name) != OWN_SERVER_PROVIDER_KIND:
        return "own_server_slot_not_selected"
    if slot_name not in OWN_SERVER_IMPLEMENTED_SLOTS:
        return "own_server_slot_not_implemented"
    slot = own_server_slot(configuration, slot_name)
    if slot is None:
        return "own_server_slot_unconfigured"
    if not slot.enabled:
        return "own_server_slot_disabled"
    if setup.base_url is None:
        return "own_server_base_url_required"
    record = own_server_endpoint_for(configuration, endpoint)
    if record is None:
        return "own_server_not_checked"
    if record.address_changed:
        return "own_server_address_changed"
    if slot.model_id not in record.models:
        return "own_server_model_not_listed"
    if (slot.purpose_consent_revision != configuration.egress_revision
            or slot.consent_endpoint_revision != record.revision):
        return "own_server_purpose_consent_required"
    return None


def own_server_route_block_reason(configuration: "ModelFabricConfiguration", slot_name: str,
                                  endpoint: OwnServerEndpoint | None = None) -> str | None:
    """The slot's block reason, plus the embedding slot's one-time Test gate.

    ``own_server_slot_block_reason`` stays the gate of the Test itself (the
    Test is what clears ``own_server_embedding_test_required``).
    """
    if reason := own_server_slot_block_reason(configuration, slot_name, endpoint):
        return reason
    if slot_name == "embedding" and own_server_embedding_test(configuration, endpoint) is None:
        return OWN_SERVER_EMBEDDING_TEST_REQUIRED
    return None


def own_server_slot_policy(runtime_path: str, slot_name: str) -> WorkloadPolicy:
    return WorkloadPolicy(runtime_path=runtime_path, egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True, allowed_profile_ids=(own_server_profile_id(slot_name),),
        allowed_provider_kinds=(OWN_SERVER_PROVIDER_KIND,), fallback_allowed=False)


def own_server_policy_for_runtime(configuration: "ModelFabricConfiguration", runtime_path: str) -> WorkloadPolicy | None:
    """The own-server route for a canonical runtime path, when usable."""
    from .caller_context import canonical_route_spec
    try:
        slot_name = route_slot_for_task_class(canonical_route_spec(runtime_path).task_class)
    except ValueError:
        return None
    if own_server_route_block_reason(configuration, slot_name):
        return None
    return own_server_slot_policy(runtime_path, slot_name)


# ── Own-server Test results (ADR-040 "Test") ─────────────────────────────
# One small workspace file beside the endpoint record. Each entry is bound to
# the exact profile (its contract hash carries the endpoint revision, model
# and slot settings), the endpoint revision and the model, so any of those
# changing makes the entry stale; nothing expires by age.


def own_server_tests_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / "own-server-tests.json"


def read_own_server_tests() -> dict[str, dict]:
    try:
        payload = json.loads(own_server_tests_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != OWN_SERVER_TESTS_SCHEMA_VERSION:
        return {}
    entries = payload.get("entries")
    return {key: value for key, value in entries.items() if isinstance(value, dict)} if isinstance(entries, dict) else {}


def record_own_server_test(key: str, entry: dict[str, object]) -> None:
    """Store the latest Test of ``key`` (``embedding`` or ``vision_structured_output``)."""
    with _OWN_SERVER_ENDPOINT_LOCK:
        entries = read_own_server_tests()
        entries[key] = dict(entry)
        path = own_server_tests_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}{threading.get_ident()}{secrets.randbelow(10**9):09d}.tmp")
        try:
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(descriptor, "w") as handle:
                json.dump({"schema_version": OWN_SERVER_TESTS_SCHEMA_VERSION, "entries": entries}, handle,
                    sort_keys=True, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _current_test_entry(configuration: "ModelFabricConfiguration", slot_name: str, key: str,
                        endpoint: OwnServerEndpoint | None = None) -> dict | None:
    """The stored Test entry when it is bound to the slot's current profile."""
    setup = getattr(configuration, "own_server", None)
    slot = own_server_slot(configuration, slot_name)
    record = own_server_endpoint_for(configuration, endpoint)
    if setup is None or slot is None or record is None or setup.base_url is None:
        return None
    entry = read_own_server_tests().get(key)
    if entry is None:
        return None
    try:
        profile = own_server_profile_for_slot(slot_name, slot, setup, record)
    except ValueError:
        return None
    if (entry.get("profile_hash") != profile.contract_hash or entry.get("endpoint_revision") != record.revision
            or entry.get("model") != slot.model_id):
        return None
    return entry


def own_server_embedding_test(configuration: "ModelFabricConfiguration",
                              endpoint: OwnServerEndpoint | None = None) -> dict | None:
    """The passing embedding Test of the current binding (with its measured dimension), or None."""
    entry = _current_test_entry(configuration, "embedding", "embedding", endpoint)
    if entry is None or entry.get("passed") is not True:
        return None
    dimension = entry.get("dimension")
    if type(dimension) is not int or not 1 <= dimension <= 65_536:
        return None
    return entry


def own_server_vision_structured(configuration: "ModelFabricConfiguration",
                                 endpoint: OwnServerEndpoint | None = None) -> dict | None:
    """The passing structured-output check of the exact vision profile, or None.

    Without one the vision slot uses strictly validated prompt JSON (ADR-040).
    A later failed check of the same profile replaces it.
    """
    entry = _current_test_entry(configuration, "vision", "vision_structured_output", endpoint)
    return entry if entry is not None and entry.get("passed") is True else None


def carry_own_server_consents(setup: OwnServerSetup | None, persisted: "ModelFabricConfiguration",
                              revision: int) -> OwnServerSetup | None:
    """Carry a current, unchanged own-server consent to ``revision``; never resurrect.

    A slot keeps its consent only when it is enabled, identical to the
    persisted slot apart from the consent revision, still served by the own
    server on the same base URL, bound to the current endpoint revision, and
    the persisted consent was current while egress was not revoked.
    """
    if setup is None:
        return None
    prior_setup = getattr(persisted, "own_server", None)
    record = own_server_endpoint_for(replace(persisted, own_server=setup)) if setup.base_url is not None else None
    slots = {}
    for name, slot in (setup.slots or {}).items():
        if slot is None:
            slots[name] = None
            continue
        prior = (prior_setup.slots or {}).get(name) if prior_setup is not None else None
        unchanged = prior is not None and replace(prior, purpose_consent_revision=None) == replace(
            slot, purpose_consent_revision=None)
        current = (prior is not None and prior.enabled and not persisted.egress_revoked
            and prior.purpose_consent_revision == persisted.egress_revision)
        same_route = (prior_setup is not None and prior_setup.base_url == setup.base_url
            and (prior_setup.slot_providers or {}).get(name) == OWN_SERVER_PROVIDER_KIND
            and (setup.slot_providers or {}).get(name) == OWN_SERVER_PROVIDER_KIND
            and record is not None and slot.consent_endpoint_revision == record.revision)
        keep = slot.enabled and unchanged and current and same_route
        slots[name] = replace(slot, purpose_consent_revision=revision if keep else None,
            consent_endpoint_revision=slot.consent_endpoint_revision if keep else None)
    return replace(setup, slots=slots)


async def capture_own_server_credential(*, expected_revision: int, expected_fingerprint: str | None) -> str | None:
    """The write-only vault key with a fingerprint/revision fence (None: no key)."""
    from src.vault.repository import vault_repository
    configured = read_model_fabric_configuration()
    setup = configured.own_server
    if configured.egress_revision != expected_revision or setup is None or setup.credential_fingerprint != expected_fingerprint:
        raise PermissionError("own_server_credential_revision_changed")
    if expected_fingerprint is None:
        return None
    value = await vault_repository.get(OWN_SERVER_VAULT_KEY)
    if not isinstance(value, str) or not value or len(value) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise PermissionError("own_server_credential_unavailable")
    current = read_model_fabric_configuration()
    if (current.egress_revision != expected_revision or current.own_server is None
            or _near_credential_fingerprint(value) != expected_fingerprint):
        raise PermissionError("own_server_credential_revision_changed")
    return value


@dataclass(frozen=True)
class ModelFabricConfiguration:
    profiles: tuple[ProviderProfile, ...] = ()
    workload_policies: tuple[WorkloadPolicy, ...] = ()
    status: str = "missing"
    error_code: str | None = None
    updated_at: str | None = None
    openrouter_setup: OpenRouterSetup | None = None
    near_text: NearTextSetup | None = None
    egress_revision: int = 1
    egress_revoked: bool = False
    egress_revocation_key: str | None = None
    v1_rollback_snapshot: dict[str, object] | None = None
    audio_metadata_access: dict[str, object] | None = None
    inference_lane: InferenceLaneConfig | None = None
    near_tee: NearTeeSetup | None = None
    # ADR-040: absent unless the operator configured their own server.
    own_server: OwnServerSetup | None = None
    # Local CPU ONNX embedding slot (omitted when None for digest stability).
    local_onnx_embedding: LocalOnnxEmbeddingSlot | None = None


def openrouter_policy_for_setup(setup: OpenRouterSetup, runtime_path: str) -> WorkloadPolicy:
    """Derive one effective route policy from the persisted OpenRouter setup.

    The setup is the operator-owned source of truth for the active OpenRouter
    route.  Keeping this derivation here prevents readiness and caller-side
    admission from falling back to mutable legacy environment controls.
    """
    if runtime_path == "audio_transcription" and setup.schema_version != OPENROUTER_SETUP_V3_SCHEMA_VERSION:
        raise ValueError("audio_setup_v3_required")
    profile_id = setup.profile_id
    if setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
        from .caller_context import canonical_route_spec
        slot = route_slot_for_task_class(canonical_route_spec(runtime_path).task_class, schema_version=setup.schema_version)
        route = (setup.routes or {}).get(slot)
        if route is None or not route.enabled or slot != "text" and slot not in (setup.purpose_consents or {}):
            return WorkloadPolicy(runtime_path=runtime_path)
        profile_id = f"openrouter.{slot}"
    return WorkloadPolicy(
        runtime_path=runtime_path,
        egress_class=setup.egress_class,
        cloud_egress_acknowledged=setup.cloud_egress_acknowledged,
        allowed_profile_ids=(profile_id,),
        allowed_provider_kinds=(OPENROUTER_PROVIDER_KIND,),
        fallback_allowed=False,
    )


def model_fabric_configuration_path() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve() / "model-fabric-settings.json"


def read_model_fabric_configuration() -> ModelFabricConfiguration:
    path = model_fabric_configuration_path()
    if not path.exists():
        return ModelFabricConfiguration()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        configured = _configuration_from_payload(payload)
        if (configured.openrouter_setup is not None or configured.near_text is not None or configured.inference_lane is not None
                or configured.near_tee is not None or configured.own_server is not None
                or configured.local_onnx_embedding is not None):
            from src.workspace.accounting_witness import policy_continuity
            from src.workspace.production import ProductionWorkspace
            try:
                valid, retained = policy_continuity(ProductionWorkspace(host_root=path.parent), payload)
            except (RuntimeError, ValueError):
                valid, retained = False, None
            if not valid:
                return replace(configured, status="degraded", error_code="provider_policy_continuity_unavailable",
                    egress_revoked=True, egress_revision=max(configured.egress_revision, (retained or {}).get("revision", 0)))
        return configured
    except (OSError, ValueError, json.JSONDecodeError):
        return ModelFabricConfiguration(status="degraded", error_code="configuration_unreadable")


async def hydrate_openrouter_credential() -> bool:
    """Load the configured vault credential before canonical route resolution.

    A persisted vault reference is authoritative; legacy environment values
    cannot satisfy it.  The secret stays in the settings object and is never
    returned, logged, or sent by this helper; the transport remains responsible
    for the eventual provider call.
    """
    persisted = read_model_fabric_configuration()
    setup = persisted.openrouter_setup if persisted.status == "ready" else None
    if setup is not None and setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF:
        # A vault reference is authoritative.  A mutable environment value
        # must not make a persisted vault-backed setup appear hydrated.
        configured = str(settings.openrouter_api_key or "").strip()
        if configured:
            return True
        from src.vault.repository import vault_repository

        credential = str(await vault_repository.get("openrouter_api_key") or "").strip()
        if not credential:
            return False
        settings.openrouter_api_key = credential
        return True

    configured = str(settings.openrouter_api_key or os.getenv("OPENROUTER_API_KEY", "") or "").strip()
    if configured:
        if not settings.openrouter_api_key:
            settings.openrouter_api_key = configured
        return True
    return False


def write_model_fabric_configuration(configuration: ModelFabricConfiguration, *, expected_revision: int | None = None, publication_workspace=None) -> None:
    """Persist a structurally valid configuration, including legacy profiles.

    Active route eligibility is checked by the selector and by
    ``validate_active_model_fabric_configuration``.  Keeping this write path
    provider-agnostic lets an operator read and retain historical settings
    while the active selector fails closed on them.
    """
    validated = _configuration_from_payload(_configuration_payload(configuration))
    path = model_fabric_configuration_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    def publish(publication):
        # Accounting is already held for governed branches. Never acquire it
        # underneath this process lock; STATE exchanges remain short/pure.
        from src.operator.home_projection import home_projection
        with _policy_publication_lock:
            generation = home_projection.begin_policy_publication()
            publication()
            home_projection.finish_policy_publication(generation,validated)
    if (validated.openrouter_setup is not None or validated.near_text is not None or validated.inference_lane is not None
            or validated.near_tee is not None or validated.own_server is not None
            or validated.local_onnx_embedding is not None):
        from src.workspace.accounting_witness import _publish_policy_locked, maintenance_accounting_lock
        if publication_workspace is None:
            with maintenance_accounting_lock(path.parent) as workspace:
                publish(lambda: _publish_policy_locked(workspace,_configuration_payload(validated),
                    target_path=path,expected_revision=expected_revision))
        else:
            if publication_workspace.host_root != path.parent:
                raise ValueError("publication workspace does not match configuration")
            publish(lambda: _publish_policy_locked(publication_workspace,_configuration_payload(validated),
                target_path=path,expected_revision=expected_revision))
        return
    def publish_legacy():
        # ``.<name>.<pid>.tmp`` is a declared staging name (#1141).
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(_configuration_payload(validated),indent=2,sort_keys=True),encoding="utf-8")
        temporary.chmod(0o600)
        os.replace(temporary,path)
        path.chmod(0o600)
    publish(publish_legacy)


def validate_active_model_fabric_configuration(
    configuration: ModelFabricConfiguration,
) -> None:
    """Validate that a newly supplied configuration cannot activate legacy routes."""
    validated = _configuration_from_payload(_configuration_payload(configuration))
    for profile in validated.profiles:
        # Retained OpenRouter profiles stay structurally valid and readable;
        # retirement is enforced at every route, not by refusing the file.
        if reason := openrouter_contract_exclusion_reason(profile):
            raise ValueError(f"model-fabric profile is ineligible: {reason}")
        if (reason := profile_exclusion_reason(profile)) and reason != OPENROUTER_RETIRED_REASON:
            raise ValueError(f"model-fabric profile is ineligible: {reason}")
    for policy in validated.workload_policies:
        if policy.fallback_allowed:
            raise ValueError("active model-fabric policies must disable fallback")
        if policy.allowed_provider_kinds and set(policy.allowed_provider_kinds) != {"openrouter"}:
            raise ValueError("stored model-fabric policies may allow only openrouter; NEAR TEE routes derive from near_tee")
    if validated.openrouter_setup is not None:
        validate_openrouter_setup(validated.openrouter_setup,
            allow_unconsented=validated.near_text is not None or validated.inference_lane is not None)
    if validated.near_text is not None:
        validate_near_text_setup(validated.near_text)
    if validated.inference_lane is not None:
        validate_inference_lane(validated.inference_lane)
    if validated.near_tee is not None:
        validate_near_tee_setup(validated.near_tee)
    if validated.own_server is not None:
        validate_own_server_setup(validated.own_server)
    if validated.local_onnx_embedding is not None:
        validate_local_onnx_embedding_slot(validated.local_onnx_embedding)


_openrouter_route_revoke_status: dict[str, object] = {"status": "not_run", "reason_code": None}


def openrouter_route_revoke_status() -> dict[str, object]:
    return dict(_openrouter_route_revoke_status)


def _retired_openrouter_profiles(profiles: tuple[ProviderProfile, ...]) -> tuple[ProviderProfile, ...]:
    return tuple(replace(profile, enabled=False) if profile.provider_kind == OPENROUTER_PROVIDER_KIND else profile
        for profile in profiles)


BOOT_ROUTE_REVOKE_KEY_PREFIX = "boot:openrouter_route_revoke:"


def _boot_revoke_plan(configured: "ModelFabricConfiguration") -> tuple[str, "ModelFabricConfiguration | None", int]:
    """Classify the stored configuration for the boot revoke.

    Returns ("noop" | "publish" | "complete" | "degraded:<code>", final, base).
    ``complete`` finishes an interrupted boot publication whose revoked
    intermediate (r+1) carries this publication's own revocation key.
    """
    if configured.status == "missing":
        return "noop", None, 0
    if configured.status != "ready":
        return "degraded:" + (configured.error_code or "configuration_unavailable"), None, 0
    key = configured.egress_revocation_key or ""
    if configured.egress_revoked and key.startswith(BOOT_ROUTE_REVOKE_KEY_PREFIX):
        prior = key.removeprefix(BOOT_ROUTE_REVOKE_KEY_PREFIX)
        if (prior not in {"active", "revoked"} or not openrouter_setup_is_retired(configured.openrouter_setup)
                or _retired_openrouter_profiles(configured.profiles) != configured.profiles
                or configured.inference_lane is None):
            return "degraded:openrouter_route_revoke_interrupted", None, 0
        # The intermediate already holds the final values (NEAR text and
        # NEAR TEE slot consents were carried to r+2 under the existing rule
        # when it was planned); only the revoke flag and this publication's
        # key are restored. Consent is never re-derived here, so an
        # intermediate that lacks a carried consent stays fenced.
        final = replace(configured, egress_revision=configured.egress_revision + 1,
            egress_revoked=prior == "revoked", egress_revocation_key=None,
            updated_at=datetime.now(timezone.utc).isoformat())
        return "complete", final, configured.egress_revision
    setup = configured.openrouter_setup
    profiles = _retired_openrouter_profiles(configured.profiles)
    if profiles == configured.profiles and (setup is None or openrouter_setup_is_retired(setup)):
        return "noop", None, 0
    revision = configured.egress_revision
    final_revision = revision + 2
    near = configured.near_text
    if (near is not None and near.enabled and not configured.egress_revoked
            and near.plaintext_egress_consent_revision == revision):
        near = replace(near, plaintext_egress_consent_revision=final_revision)
    final = replace(configured, openrouter_setup=retire_openrouter_setup(setup), profiles=profiles,
        near_text=near, near_tee=carry_near_tee_consents(configured.near_tee, configured, final_revision),
        own_server=carry_own_server_consents(configured.own_server, configured, final_revision),
        inference_lane=effective_inference_lane(configured),
        egress_revision=final_revision, egress_revocation_key=None,
        updated_at=datetime.now(timezone.utc).isoformat())
    return "publish", final, revision


def publish_openrouter_route_revoke() -> dict[str, object]:
    """One-shot, idempotent, witnessed boot publication of the ADR-035 revoke.

    Disables the stored OpenRouter routes and profiles and withdraws their
    consents so an older binary cannot resume contact, without waiting for an
    operator save. Publishes revoked (r+1, keyed as this publication) then
    final (r+2) under the maintenance accounting lock with revision CAS, and
    re-reads the configuration under that lock so concurrent workers no-op.
    A crash between r+1 and r+2 is completed on the next boot when the
    witnessed intermediate carries this publication's key; anything else is
    reported as ``openrouter_route_revoke_interrupted``. It never touches the
    ledger; when no lane is published yet, the migrated lane (identical
    ceiling and bounds) is published with it so the retained, unconsented
    OpenRouter object stays a valid readable configuration. Global egress
    revocation is preserved, never set or cleared. A current NEAR text
    consent and each current, unchanged NEAR TEE slot purpose consent
    (``carry_near_tee_consents``, the settings-save rule) are carried to the
    final revision, so consented NEAR routes are not fenced; consent is only
    preserved, never created, and nothing is carried while egress is
    globally revoked.
    """
    global _openrouter_route_revoke_status
    if not openrouter_retired():
        result = {"status": "skipped", "reason_code": "openrouter_not_retired"}
    else:
        path = model_fabric_configuration_path()
        if not path.exists():
            result = {"status": "noop", "reason_code": None}
        else:
            from src.workspace.accounting_witness import maintenance_accounting_lock
            with maintenance_accounting_lock(path.parent) as workspace:
                plan, final, base = _boot_revoke_plan(read_model_fabric_configuration())
                if plan == "publish":
                    marker = BOOT_ROUTE_REVOKE_KEY_PREFIX + ("revoked" if final.egress_revoked else "active")
                    write_model_fabric_configuration(replace(final, egress_revision=base + 1, egress_revoked=True,
                        egress_revocation_key=marker), expected_revision=base, publication_workspace=workspace)
                    write_model_fabric_configuration(final, expected_revision=base + 1,
                        publication_workspace=workspace)
                elif plan == "complete":
                    write_model_fabric_configuration(final, expected_revision=base, publication_workspace=workspace)
            if plan in {"publish", "complete"}:
                result = {"status": "published" if plan == "publish" else "completed", "reason_code": None,
                    "revision": final.egress_revision}
            elif plan.startswith("degraded:"):
                result = {"status": "degraded", "reason_code": plan.removeprefix("degraded:")}
            else:
                result = {"status": "noop", "reason_code": None}
    _openrouter_route_revoke_status = result
    return dict(result)


def run_openrouter_route_revoke_at_boot() -> dict[str, object]:
    """Startup wrapper: never raises; a failure stays visible as degraded."""
    global _openrouter_route_revoke_status
    try:
        return publish_openrouter_route_revoke()
    except Exception:
        import logging
        logging.getLogger(__name__).warning("OpenRouter route-scoped revoke publication failed; "
            "OpenRouter stays retired at every route", exc_info=True)
        _openrouter_route_revoke_status = {"status": "degraded", "reason_code": "openrouter_route_revoke_unavailable"}
        return dict(_openrouter_route_revoke_status)


def effective_provider_profiles(legacy_profiles: dict[str, ProviderProfile]) -> dict[str, ProviderProfile]:
    """Apply persisted canonical profiles over legacy compatibility inputs."""
    configured = read_model_fabric_configuration()
    profiles = dict(legacy_profiles)
    if configured.status == "ready":
        profiles.update({profile.id: profile for profile in configured.profiles})
        profiles.update({profile.id: profile for profile in near_tee_profiles(configured)})
        profiles.update({profile.id: profile for profile in own_server_profiles(configured)})
        from .remote_inference_admission import configure_remote_inference_admission

        lane = effective_inference_lane(configured)
        inferred_mode = default_lane_concurrency_mode(configured)
        if lane is not None:
            # The admission broker is process-local by design, but its limits
            # are still canonical policy. Apply the provider-neutral lane on
            # every profile resolution so a restart or a settings update
            # cannot leave the shared lane using stale defaults.
            if lane.concurrency_mode is not None:
                effective_mode: LaneConcurrencyMode | str = lane.concurrency_mode
            elif lane.max_inflight > 1:
                effective_mode = LaneConcurrencyMode.CONCURRENT_REMOTE
            else:
                effective_mode = inferred_mode
            configure_remote_inference_admission(
                max_queued=lane.max_queued,
                max_inflight=lane.max_inflight,
                interactive_reserve=lane.interactive_reserve,
                concurrency_mode=effective_mode,
                max_outstanding_per_owner=lane.max_outstanding_per_owner,
                max_retries=lane.max_retries,
            )
        else:
            # Reset defaults cleanly so stale limits from a prior config never linger.
            configure_remote_inference_admission(
                max_inflight=1,
                interactive_reserve=0,
                concurrency_mode=inferred_mode,
            )
    else:
        from .remote_inference_admission import configure_remote_inference_admission

        configure_remote_inference_admission()
    return profiles


def effective_workload_policy(runtime_path: str) -> WorkloadPolicy:
    configured = read_model_fabric_configuration()
    if configured.egress_revoked:
        return WorkloadPolicy(runtime_path=runtime_path)
    if configured.own_server is not None:
        # ADR-040: a slot the operator moved to their own server is served
        # only by it. Unusable, it fails closed; it never falls back to NEAR.
        from .caller_context import canonical_route_spec
        try:
            slot_name = route_slot_for_task_class(canonical_route_spec(runtime_path).task_class)
        except ValueError:
            slot_name = None
        if slot_name is not None and slot_provider(configured, slot_name) == OWN_SERVER_PROVIDER_KIND:
            return own_server_policy_for_runtime(configured, runtime_path) or WorkloadPolicy(runtime_path=runtime_path)
    if configured.near_tee is not None:
        # ADR-035: a configured NEAR TEE slot is the only active provider of
        # its canonical routes. Unusable slots fail closed, never fall back.
        policy = near_tee_policy_for_runtime(configured, runtime_path)
        if policy is not None or openrouter_retired():
            return policy or WorkloadPolicy(runtime_path=runtime_path)
    if openrouter_retired():
        # Retired by policy and no NEAR TEE slot: no canonical route has an
        # active provider. Fail closed, never fall back.
        return WorkloadPolicy(runtime_path=runtime_path)
    if configured.status == "ready":
        if configured.openrouter_setup is not None:
            if not configured.openrouter_setup.cloud_egress_acknowledged:
                return WorkloadPolicy(runtime_path=runtime_path)
            if configured.openrouter_setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
                from .caller_context import canonical_route_spec
                slot = route_slot_for_task_class(canonical_route_spec(runtime_path).task_class, schema_version=configured.openrouter_setup.schema_version)
                if slot != "text" and (configured.openrouter_setup.purpose_consents or {}).get(slot) != configured.egress_revision:
                    return WorkloadPolicy(runtime_path=runtime_path)
            return openrouter_policy_for_setup(configured.openrouter_setup, runtime_path)
        for policy in configured.workload_policies:
            if policy.runtime_path == runtime_path:
                return policy
    return WorkloadPolicy(runtime_path=runtime_path)


def _configuration_from_payload(payload: object) -> ModelFabricConfiguration:
    if not isinstance(payload, dict) or payload.get("schema_version") != CONFIG_SCHEMA_VERSION:
        raise ValueError("unsupported model-fabric configuration schema")
    if type(payload.get("egress_revision", 1)) is not int or payload.get("egress_revision", 1) < 1 or type(payload.get("egress_revoked", False)) is not bool:
        raise ValueError("invalid model-fabric egress revision")
    raw_profiles = payload.get("profiles", [])
    raw_policies = payload.get("workload_policies", [])
    if not isinstance(raw_profiles, list) or not isinstance(raw_policies, list):
        raise ValueError("model-fabric configuration collections must be lists")
    profiles = tuple(_profile_from_payload(item) for item in raw_profiles)
    policies = tuple(_policy_from_payload(item) for item in raw_policies)
    if len({profile.id for profile in profiles}) != len(profiles):
        raise ValueError("model-fabric profile ids must be unique")
    if len({policy.runtime_path for policy in policies}) != len(policies):
        raise ValueError("model-fabric workload policies must be unique")
    raw_near = payload.get("near_text")
    near = None
    if raw_near is not None:
        if not isinstance(raw_near, dict) or set(raw_near) - set(NearTextSetup.__dataclass_fields__):
            raise ValueError("invalid NEAR setup fields")
        try:
            near = NearTextSetup(**raw_near)
        except TypeError as exc:
            raise ValueError("invalid NEAR setup") from exc
        validate_near_text_setup(near)
    raw_lane = payload.get("inference_lane")
    lane = _inference_lane_from_payload(raw_lane) if raw_lane is not None else None
    raw_tee = payload.get("near_tee")
    tee = _near_tee_from_payload(raw_tee) if raw_tee is not None else None
    raw_own = payload.get("own_server")
    own = _own_server_from_payload(raw_own) if raw_own is not None else None
    raw_local_onnx = payload.get("local_onnx_embedding")
    local_onnx = _local_onnx_embedding_from_payload(raw_local_onnx) if raw_local_onnx is not None else None
    raw_setup = payload.get("openrouter_setup")
    setup = (_openrouter_setup_from_payload(raw_setup, allow_unconsented=near is not None or lane is not None)
        if raw_setup is not None else None)
    configuration = ModelFabricConfiguration(
        profiles=profiles,
        workload_policies=policies,
        status="ready",
        updated_at=str(payload.get("updated_at") or "") or None,
        openrouter_setup=setup,
        near_text=near,
        egress_revision=payload.get("egress_revision", 1),
        egress_revoked=payload.get("egress_revoked", False),
        egress_revocation_key=payload.get("egress_revocation_key"),
        v1_rollback_snapshot=payload.get("v1_rollback_snapshot"),
        audio_metadata_access=payload.get("audio_metadata_access"),
        inference_lane=lane,
        near_tee=tee,
        own_server=own,
        local_onnx_embedding=local_onnx,
    )
    if tee is not None:
        validate_near_tee_setup(tee)
    if configuration.audio_metadata_access is not None:
        from .audio_documentation import AudioMetadataAccessV1
        AudioMetadataAccessV1.model_validate(configuration.audio_metadata_access)
    return configuration


def _profile_from_payload(payload: object) -> ProviderProfile:
    if not isinstance(payload, dict):
        raise ValueError("model-fabric profile must be an object")
    allowed = set(ProviderProfile.__dataclass_fields__)
    if set(payload) - allowed:
        raise ValueError("model-fabric profile contains unsupported fields")
    values = dict(payload)
    for field_name in ("capabilities", "task_classes", "fallback_models"):
        values[field_name] = tuple(values.get(field_name) or ())
    profile = ProviderProfile(**values)
    routing_model = profile.routing_model or profile.model
    exact_model = transport_model_for_provider(profile.provider_kind, routing_model)
    if profile.routing_model and profile.model != exact_model:
        raise ValueError("model-fabric profile model does not match its exact transport model")
    if not profile.routing_model:
        profile = replace(profile, model=exact_model, routing_model=routing_model)
    if profile.schema_version != MODEL_FABRIC_SCHEMA_VERSION or _SAFE_ID.fullmatch(profile.id) is None:
        raise ValueError("invalid model-fabric profile identity")
    if profile.follow_redirects:
        raise ValueError("model-fabric redirects are forbidden")
    if profile.transport_adapter not in SUPPORTED_TRANSPORT_ADAPTERS:
        raise ValueError("model-fabric transport adapter is unsupported")
    parsed_endpoint = urlsplit(str(profile.api_base or "").strip())
    if (
        parsed_endpoint.scheme not in {"http", "https"}
        or not parsed_endpoint.hostname
        or parsed_endpoint.username
        or parsed_endpoint.password
        or parsed_endpoint.query
        or parsed_endpoint.fragment
    ):
        raise ValueError("model-fabric endpoint must be an absolute credential-free HTTP(S) URL")
    endpoint_class = classify_endpoint(transport_endpoint(profile))
    if endpoint_class is EndpointClass.INVALID:
        raise ValueError("model-fabric endpoint class is invalid")
    if endpoint_class is EndpointClass.REMOTE and parsed_endpoint.scheme != "https":
        raise ValueError("remote model-fabric endpoints require HTTPS")
    if profile.transport_adapter == "openai_compatible_embeddings" and "embedding" not in profile.capabilities:
        raise ValueError("embedding transport requires the embedding capability")
    if "embedding" in profile.capabilities and profile.transport_adapter != "openai_compatible_embeddings":
        raise ValueError("embedding capability requires the embeddings transport")
    if not credential_ref_allowed(profile):
        raise ValueError("model-fabric credential reference is not allowed for this provider")
    if has_inline_secret_options(profile.options or {}):
        raise ValueError("model-fabric options must use credential references")
    pricing_fields = (
        profile.cost_microusd is not None,
        bool(profile.cost_source),
        profile.cost_source_updated_at is not None,
    )
    if any(pricing_fields) and not all(pricing_fields):
        raise ValueError("model-fabric pricing requires cost, source, and source timestamp")
    if profile.cost_source is not None:
        safe_code(profile.cost_source, field_name="cost source")
    if profile.cost_source_updated_at is not None and (
        not math.isfinite(profile.cost_source_updated_at) or profile.cost_source_updated_at < 0
    ):
        raise ValueError("model-fabric pricing timestamp must be finite and nonnegative")
    return profile


def _policy_from_payload(payload: object) -> WorkloadPolicy:
    if not isinstance(payload, dict):
        raise ValueError("workload policy must be an object")
    allowed = set(WorkloadPolicy.__dataclass_fields__)
    if set(payload) - allowed:
        raise ValueError("workload policy contains unsupported fields")
    values = dict(payload)
    values["egress_class"] = EgressClass(values.get("egress_class", EgressClass.LOCAL_ONLY))
    values["allowed_profile_ids"] = tuple(values.get("allowed_profile_ids") or ())
    values["allowed_provider_kinds"] = tuple(values.get("allowed_provider_kinds") or ())
    policy = WorkloadPolicy(**values)
    if _SAFE_ID.fullmatch(policy.runtime_path) is None:
        raise ValueError("invalid workload policy runtime path")
    if policy.egress_class is not EgressClass.LOCAL_ONLY and not policy.cloud_egress_acknowledged:
        raise ValueError("cloud egress requires explicit operator acknowledgement")
    # ``max_cost_microusd`` is a legacy field (#1284): optional, never compared.
    if policy.max_cost_microusd is not None and (type(policy.max_cost_microusd) is not int or policy.max_cost_microusd < 0):
        raise ValueError("workload policy cost field must be a nonnegative integer")
    return policy


def _configuration_payload(configuration: ModelFabricConfiguration) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "egress_revision": configuration.egress_revision,
        "egress_revoked": configuration.egress_revoked,
        "egress_revocation_key": configuration.egress_revocation_key,
        "updated_at": configuration.updated_at or datetime.now(timezone.utc).isoformat(),
        "profiles": [_profile_payload(profile) for profile in configuration.profiles],
        "workload_policies": [
            {
                **asdict(policy),
                "egress_class": policy.egress_class.value,
                "allowed_profile_ids": list(policy.allowed_profile_ids),
                "allowed_provider_kinds": list(policy.allowed_provider_kinds),
            }
            for policy in configuration.workload_policies
        ],
    }
    if configuration.v1_rollback_snapshot is not None:
        payload["v1_rollback_snapshot"] = configuration.v1_rollback_snapshot
    if configuration.audio_metadata_access is not None:
        payload["audio_metadata_access"] = configuration.audio_metadata_access
    if configuration.openrouter_setup is not None:
        payload["openrouter_setup"] = _openrouter_setup_payload(configuration.openrouter_setup)
    if configuration.near_text is not None:
        payload["near_text"] = _without_unset_legacy_amounts(asdict(configuration.near_text))
    if configuration.inference_lane is not None:
        payload["inference_lane"] = configuration.inference_lane.to_dict()
    if configuration.near_tee is not None:
        payload["near_tee"] = _near_tee_payload(configuration.near_tee)
    if configuration.own_server is not None:
        payload["own_server"] = _own_server_payload(configuration.own_server)
    if configuration.local_onnx_embedding is not None:
        payload["local_onnx_embedding"] = asdict(configuration.local_onnx_embedding)
    return payload


def _profile_payload(profile: ProviderProfile) -> dict[str, object]:
    payload = asdict(profile)
    payload["capabilities"] = list(profile.capabilities)
    payload["task_classes"] = list(profile.task_classes)
    payload["fallback_models"] = list(profile.fallback_models)
    return payload


def normalize_openrouter_model_id(value: object) -> str:
    """Normalize an operator model id to ``openrouter/provider/model``."""
    candidate = str(value or "").strip()
    if candidate.startswith("openrouter/"):
        candidate = candidate.removeprefix("openrouter/")
    if (
        not candidate
        or "/" not in candidate
        or len(candidate) > 256
        or candidate.count("/") != 1
        or _SAFE_OPENROUTER_MODEL.fullmatch(candidate) is None
        or any(character.isspace() or ord(character) < 32 for character in candidate)
    ):
        raise ValueError("OpenRouter model ids must be a bounded provider/model value")
    provider, _, model = candidate.partition("/")
    if not provider or not model or provider.lower() in {"local", "ollama", "openai-compatible", "openai_compatible"}:
        raise ValueError("OpenRouter model ids must name an OpenRouter provider and model")
    return f"openrouter/{candidate}"


def route_slot_for_task_class(task_class: str, *, schema_version: str | None = None) -> str:
    if task_class == "audio_transcription" and schema_version != OPENROUTER_SETUP_V3_SCHEMA_VERSION:
        raise ValueError("audio_setup_v3_required")
    mapping = {"interactive_chat": "text", "agent_reasoning": "text",
        "report_synthesis": "text", "memory_synthesis": "text",
        "vision_analysis": "vision", "memory_embedding": "embedding", "audio_transcription": "audio"}
    if task_class not in mapping:
        raise ValueError("route_slot_unmapped")
    return mapping[task_class]


def openrouter_profile_id_for_runtime_path(runtime_path: str) -> str:
    configured = read_model_fabric_configuration()
    if runtime_path == "audio_transcription" and (configured.openrouter_setup is None or configured.openrouter_setup.schema_version != OPENROUTER_SETUP_V3_SCHEMA_VERSION):
        raise ValueError("audio_setup_v3_required")
    if configured.openrouter_setup is not None and configured.openrouter_setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
        from .caller_context import canonical_route_spec
        return f"openrouter.{route_slot_for_task_class(canonical_route_spec(runtime_path).task_class, schema_version=configured.openrouter_setup.schema_version)}"
    return "openrouter"


def _legacy_setup_for_route(setup: OpenRouterSetup, route: OpenRouterRoute) -> OpenRouterSetup:
    return replace(setup, schema_version=OPENROUTER_SETUP_SCHEMA_VERSION,
        routes=None, purpose_consents=None, profile_id="openrouter",
        model_ids=(route.model_id,), capabilities=route.capabilities,
        allowed_upstreams=route.allowed_upstreams, temperature=route.temperature,
        max_output_tokens=route.max_output_tokens, timeout_seconds=route.timeout_seconds,
        zero_data_retention=route.zero_data_retention,
        request_cost_bound_microusd=route.request_cost_bound_microusd,
        context_window_tokens=route.context_window_tokens)


def _validate_openrouter_route(setup: OpenRouterSetup, slot: str, route: OpenRouterRoute, *, allow_unconsented: bool = False) -> None:
    if not isinstance(route, OpenRouterRoute) or type(route.enabled) is not bool or type(route.zero_data_retention) is not bool:
        raise ValueError("OpenRouter route booleans must be literal")
    if type(route.max_output_tokens) is not int:
        raise ValueError("OpenRouter route integers must be strict")
    _validate_legacy_amount(route.request_cost_bound_microusd, "OpenRouter route request_cost_bound_microusd")
    for field in ("temperature", "timeout_seconds"):
        if type(getattr(route, field)) not in {float, int}:
            raise ValueError("OpenRouter route numbers must be finite")
    if not 0 <= route.temperature <= 2 or not 1 <= route.timeout_seconds <= _MAX_OPENROUTER_TIMEOUT_SECONDS:
        raise ValueError("OpenRouter route numbers must be within declared bounds")
    if slot == "audio":
        from .audio_contracts import validate_exact_audio_endpoint_slug
        if setup.schema_version != OPENROUTER_SETUP_V3_SCHEMA_VERSION:
            raise ValueError("audio_setup_v3_required")
        if len(route.capabilities) != 2 or set(route.capabilities) != {"text", "audio_input"}:
            raise ValueError("audio_capabilities_invalid")
        if len(route.allowed_upstreams) != 1:
            raise ValueError("audio_endpoint_not_exact")
        validate_exact_audio_endpoint_slug(route.allowed_upstreams[0])
        normalize_openrouter_model_id(route.model_id)
        if not math.isfinite(route.temperature) or not math.isfinite(route.timeout_seconds) or not 1 <= route.timeout_seconds <= 60 or not 1 <= route.max_output_tokens <= 8192 or route.zero_data_retention is not True:
            raise ValueError("audio_route_bounds_invalid")
        return
    required = {"text": {"text"}, "vision": {"text", "vision"}, "embedding": {"embedding"}}[slot]
    if not required.issubset(route.capabilities) or slot != "embedding" and "embedding" in route.capabilities or slot == "text" and "vision" in route.capabilities:
        raise ValueError("OpenRouter route capabilities do not match its purpose")
    if slot != "text" and route.zero_data_retention is not True:
        raise ValueError("vision and embedding workloads require zero-data-retention policy")
    validate_openrouter_setup(_legacy_setup_for_route(setup, route), allow_unconsented=allow_unconsented)


def migrate_openrouter_setup_v1_to_v2(setup: OpenRouterSetup, *, egress_revision: int = 1, allow_unconsented: bool = False) -> OpenRouterSetup:
    """Pure projection; no publication, provider contact or proof migration."""
    if setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
        return setup
    validate_openrouter_setup(setup, allow_unconsented=allow_unconsented)
    route = OpenRouterRoute(model_id=setup.model_ids[0], enabled=True,
        capabilities=setup.capabilities, allowed_upstreams=setup.allowed_upstreams,
        temperature=setup.temperature, max_output_tokens=setup.max_output_tokens,
        timeout_seconds=setup.timeout_seconds, zero_data_retention=setup.zero_data_retention,
        request_cost_bound_microusd=setup.request_cost_bound_microusd or setup.spend_ceiling_microusd,
        context_window_tokens=setup.context_window_tokens)
    routes = {slot: None for slot in OPENROUTER_ROUTE_SLOTS}
    consents = {}
    if setup.capabilities == ("embedding",):
        routes["embedding"] = route
        consents["embedding"] = egress_revision
    else:
        routes["text"] = route
        if "vision" in setup.capabilities and setup.cloud_egress_acknowledged and setup.zero_data_retention:
            routes["vision"] = route
            consents["vision"] = egress_revision
    return replace(setup, schema_version=OPENROUTER_SETUP_V2_SCHEMA_VERSION,
        model_ids=(), capabilities=(), allowed_upstreams=(), routes=routes,
        purpose_consents=consents, context_window_tokens=None)


def openrouter_profiles_for_setup(setup: OpenRouterSetup, *, existing: tuple[ProviderProfile, ...] = ()) -> tuple[ProviderProfile, ...]:
    if setup.schema_version == OPENROUTER_SETUP_SCHEMA_VERSION:
        return (openrouter_profile_for_setup(setup),)
    validate_openrouter_setup(setup)
    profiles = []
    for slot in route_slots_for_setup(setup):
        route = (setup.routes or {}).get(slot)
        if route is None:
            continue
        profile = (_profile_for_validated_setup(_legacy_setup_for_route(setup, route))
            if slot == "audio" else openrouter_profile_for_setup(_legacy_setup_for_route(setup, route)))
        tasks = tuple(task for task in ("interactive_chat", "agent_reasoning", "report_synthesis", "memory_synthesis", "vision_analysis", "memory_embedding", "audio_transcription") if (task != "audio_transcription" or setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION) and route_slot_for_task_class(task, schema_version=setup.schema_version) == slot)
        controls = dict(profile.options[OPENROUTER_RUNTIME_CONTROLS_KEY])
        controls["request_cost_bound_microusd"] = route.request_cost_bound_microusd
        profile = replace(profile, id=f"openrouter.{slot}", enabled=route.enabled,
            task_class=tasks[0], task_classes=tasks,
            options={**profile.options, OPENROUTER_RUNTIME_CONTROLS_KEY: controls})
        previous = next((item for item in existing if item.id == profile.id), None)
        if previous is not None and replace(profile, cost_source_updated_at=previous.cost_source_updated_at).contract_hash == previous.contract_hash:
            profile = replace(profile, cost_source_updated_at=previous.cost_source_updated_at)
        profiles.append(profile)
    return tuple(profiles)


def validate_openrouter_setup(setup: OpenRouterSetup, *, allow_unconsented: bool = False) -> None:
    """Validate the complete user-facing OpenRouter setup contract."""
    # A retained revoked OR object is inspectable beside NEAR, never authority.
    # Only complete dual-provider configuration parsing uses this mode.
    if not isinstance(setup.schema_version, str) or setup.schema_version not in {OPENROUTER_SETUP_SCHEMA_VERSION, OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
        raise ValueError("unsupported OpenRouter setup schema")
    if setup.profile_id != "openrouter":
        raise ValueError("OpenRouter setup must use the canonical openrouter profile")
    v2 = setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}
    if v2:
        # Persisted JSON has no Pydantic boundary. Reject malformed shared
        # shapes before numeric conversion, hashing, or collection operations.
        for field, lower, upper in (("temperature", 0, 2), ("timeout_seconds", 1, _MAX_OPENROUTER_TIMEOUT_SECONDS)):
            value = getattr(setup, field)
            if type(value) not in {int, float} or not lower <= value <= upper:
                raise ValueError("OpenRouter setup numbers must be within declared bounds")
        for field, lower, upper in (("max_output_tokens", 1, _MAX_OPENROUTER_OUTPUT_TOKENS),
            ("max_queued", 1, _MAX_OPENROUTER_QUEUE), ("max_inflight", 1, 1),
            ("max_outstanding_per_owner", 1, _MAX_OPENROUTER_OWNER_OUTSTANDING),
            ("max_retries", 0, _MAX_OPENROUTER_RETRIES)):
            value = getattr(setup, field)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError("OpenRouter setup integers must be within declared bounds")
        if any(type(getattr(setup, field)) is not bool for field in
            ("allow_fallbacks", "require_parameters", "zero_data_retention", "cloud_egress_acknowledged")):
            raise ValueError("OpenRouter setup booleans must be literal")
        if not isinstance(setup.credential_ref, str) or setup.credential_fingerprint is not None and not isinstance(setup.credential_fingerprint, str):
            raise ValueError("OpenRouter setup credential metadata must be strings")
        if not isinstance(setup.routes, dict) or set(setup.routes) - set(route_slots_for_setup(setup)):
            raise ValueError("unsupported OpenRouter route slot")
        if setup.purpose_consents is not None and (
            not isinstance(setup.purpose_consents, dict)
            or set(setup.purpose_consents) - ({"vision", "embedding", "audio"} if setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION else {"vision", "embedding"})
            or any(type(value) is not int or value < 1 for value in setup.purpose_consents.values())
        ):
            raise ValueError("invalid OpenRouter purpose consent")
        for slot, route in setup.routes.items():
            if route is not None:
                _validate_openrouter_route(setup, slot, route, allow_unconsented=allow_unconsented)
    if not v2 and not setup.model_ids:
        raise ValueError("one OpenRouter model id is required")
    if len(setup.model_ids) > 1:
        raise ValueError("multiple OpenRouter model ids are unsupported until governed model selection exists")
    normalized_models = tuple(normalize_openrouter_model_id(item) for item in setup.model_ids)
    if len(set(normalized_models)) != len(normalized_models):
        raise ValueError("OpenRouter model ids must be unique")
    if not v2 and not setup.capabilities:
        raise ValueError("at least one model capability is required")
    if any(item not in _OPENROUTER_CAPABILITIES for item in setup.capabilities):
        raise ValueError("unsupported OpenRouter model capability")
    if len(setup.capabilities) != len(set(setup.capabilities)):
        raise ValueError("OpenRouter capabilities must be unique")
    if ModelCapability.EMBEDDING.value in setup.capabilities and len(setup.capabilities) != 1:
        raise ValueError("embedding setup must be selected as its own capability")
    if not math.isfinite(float(setup.temperature)) or not 0 <= float(setup.temperature) <= 2:
        raise ValueError("OpenRouter temperature must be between 0 and 2")
    if not 1 <= int(setup.max_output_tokens) <= _MAX_OPENROUTER_OUTPUT_TOKENS:
        raise ValueError("OpenRouter max output tokens must be between 1 and 131072")
    if not math.isfinite(float(setup.timeout_seconds)) or not 1 <= float(setup.timeout_seconds) <= _MAX_OPENROUTER_TIMEOUT_SECONDS:
        raise ValueError("OpenRouter timeout must be between 1 and 120 seconds")
    if not v2 and not setup.allowed_upstreams or len(setup.allowed_upstreams) > 32:
        raise ValueError("an explicit OpenRouter upstream allow-list is required")
    if any(_SAFE_OPENROUTER_UPSTREAM.fullmatch(item) is None for item in setup.allowed_upstreams):
        raise ValueError("OpenRouter upstream ids must be bounded safe identifiers")
    if len(set(setup.allowed_upstreams)) != len(setup.allowed_upstreams):
        raise ValueError("OpenRouter upstream allow-list entries must be unique")
    if setup.allow_fallbacks is not False:
        raise ValueError("OpenRouter fallbacks must be disabled")
    if setup.require_parameters is not True:
        raise ValueError("OpenRouter requests must require declared parameters")
    if setup.data_collection != "deny" or setup.data_retention_policy != "deny":
        raise ValueError("OpenRouter data collection and retention must be denied")
    if any(item in {ModelCapability.VISION.value, ModelCapability.EMBEDDING.value} for item in setup.capabilities) and setup.zero_data_retention is not True:
        raise ValueError("vision and embedding workloads require zero-data-retention policy")
    if setup.egress_class is EgressClass.LOCAL_ONLY or not setup.cloud_egress_acknowledged and not (allow_unconsented and setup.cloud_egress_acknowledged is False):
        raise ValueError("OpenRouter setup requires explicit cloud egress acknowledgement")
    # Retired provider (ADR-035); its stored amounts are read past (#1284).
    _validate_legacy_amount(setup.spend_ceiling_microusd, "OpenRouter spend_ceiling_microusd")
    _validate_legacy_amount(setup.request_cost_bound_microusd, "OpenRouter request_cost_bound_microusd")
    if setup.max_inflight != 1:
        raise ValueError("OpenRouter admission allows exactly one in-flight request")
    if not 1 <= int(setup.max_queued) <= _MAX_OPENROUTER_QUEUE:
        raise ValueError("OpenRouter queue bound must be between 1 and 64")
    if not 1 <= int(setup.max_outstanding_per_owner) <= _MAX_OPENROUTER_OWNER_OUTSTANDING:
        raise ValueError("OpenRouter owner outstanding bound must be between 1 and 16")
    if not 0 <= int(setup.max_retries) <= _MAX_OPENROUTER_RETRIES:
        raise ValueError("OpenRouter retry bound must be between 0 and 2")
    if setup.credential_ref not in {OPENROUTER_VAULT_CREDENTIAL_REF, OPENROUTER_ENV_CREDENTIAL_REF, "OPENROUTER_API_KEY"}:
        raise ValueError("OpenRouter credential reference must use the trusted vault or env reference")
    if setup.credential_fingerprint is not None and re.fullmatch(r"[0-9a-f]{12}", setup.credential_fingerprint) is None:
        raise ValueError("OpenRouter credential fingerprint is invalid")
    window = setup.context_window_tokens
    if window is not None and (type(window) is not int or not _MIN_OPENROUTER_CONTEXT_WINDOW_TOKENS <= window <= _MAX_OPENROUTER_CONTEXT_WINDOW_TOKENS):
        raise ValueError("OpenRouter context window must be between 1024 and 2097152 tokens")


def _openrouter_setup_from_payload(payload: object, *, allow_unconsented: bool = False) -> OpenRouterSetup:
    if not isinstance(payload, dict):
        raise ValueError("OpenRouter setup must be an object")
    allowed = set(OpenRouterSetup.__dataclass_fields__)
    if set(payload) - allowed:
        raise ValueError("OpenRouter setup contains unsupported fields")
    values = dict(payload)
    if values.get("schema_version") in (OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION):
        if "credential_ref" in values and not isinstance(values["credential_ref"], str):
            raise ValueError("OpenRouter setup credential reference must be a string")
        raw_routes = values.get("routes")
        if not isinstance(raw_routes, dict):
            raise ValueError("OpenRouter routes must be an object")
        routes = {}
        for slot, raw in raw_routes.items():
            if slot not in (OPENROUTER_V3_ROUTE_SLOTS if values.get("schema_version") == OPENROUTER_SETUP_V3_SCHEMA_VERSION else OPENROUTER_ROUTE_SLOTS):
                raise ValueError("unsupported OpenRouter route slot")
            if raw is None:
                routes[slot] = None
                continue
            declared = set(OpenRouterRoute.__dataclass_fields__)
            if not isinstance(raw, dict) or not declared - _OPENROUTER_ROUTE_OPTIONAL_FIELDS <= set(raw) <= declared:
                raise ValueError("OpenRouter route must contain exactly the declared fields")
            raw = dict(raw)
            for field in ("capabilities", "allowed_upstreams"):
                if not isinstance(raw[field], (list, tuple)) or any(not isinstance(value, str) for value in raw[field]):
                    raise ValueError("OpenRouter route collections must contain strings")
                raw[field] = tuple(raw[field])
            raw["model_id"] = normalize_openrouter_model_id(raw["model_id"])
            routes[slot] = OpenRouterRoute(**raw)
        values["routes"] = routes
    for field_name in ("model_ids", "capabilities", "allowed_upstreams"):
        raw_value = values.get(field_name) or ()
        if not isinstance(raw_value, (list, tuple)):
            raise ValueError(f"OpenRouter setup {field_name} must be a list")
        values[field_name] = tuple(str(item).strip() for item in raw_value)
    values["egress_class"] = EgressClass(values.get("egress_class", EgressClass.LOCAL_ONLY))
    values["credential_ref"] = str(values.get("credential_ref") or OPENROUTER_VAULT_CREDENTIAL_REF).strip()
    if values["credential_ref"] == "OPENROUTER_API_KEY":
        values["credential_ref"] = OPENROUTER_ENV_CREDENTIAL_REF
    if "model_ids" in values:
        values["model_ids"] = tuple(normalize_openrouter_model_id(item) for item in values["model_ids"])
    setup = OpenRouterSetup(**values)
    validate_openrouter_setup(setup, allow_unconsented=allow_unconsented)
    return setup


def _openrouter_setup_payload(setup: OpenRouterSetup) -> dict[str, object]:
    payload = {
        **asdict(setup),
        "model_ids": list(setup.model_ids),
        "capabilities": list(setup.capabilities),
        "allowed_upstreams": list(setup.allowed_upstreams),
        "egress_class": setup.egress_class.value,
    }
    if setup.schema_version == OPENROUTER_SETUP_SCHEMA_VERSION:
        payload.pop("routes", None)
        payload.pop("purpose_consents", None)
        if setup.context_window_tokens is None:
            payload.pop("context_window_tokens", None)
    else:
        for field in ("model_ids", "capabilities", "temperature", "max_output_tokens", "timeout_seconds", "allowed_upstreams", "zero_data_retention", "request_cost_bound_microusd", "context_window_tokens"):
            payload.pop(field, None)
        payload["routes"] = {slot: _openrouter_route_payload(route) if route is not None else None for slot, route in (setup.routes or {}).items()}
    return payload


def _openrouter_route_payload(route: OpenRouterRoute) -> dict[str, object]:
    # Omit an unset optional field so previously persisted routes keep their
    # exact serialized form (and policy-continuity digests) until re-saved.
    payload = asdict(route)
    if route.context_window_tokens is None:
        payload.pop("context_window_tokens")
    return payload


def openrouter_context_window_tokens(setup: OpenRouterSetup) -> int:
    """Return the declared prompt window, independent of the output cap."""
    if setup.context_window_tokens is not None:
        return int(setup.context_window_tokens)
    return max(DEFAULT_OPENROUTER_CONTEXT_WINDOW_TOKENS, int(setup.max_output_tokens))


def openrouter_profile_for_setup(setup: OpenRouterSetup) -> ProviderProfile:
    """Build the existing canonical profile from one validated setup."""
    validate_openrouter_setup(setup)
    return _profile_for_validated_setup(setup)


def _profile_for_validated_setup(setup: OpenRouterSetup) -> ProviderProfile:
    routing_model = setup.model_ids[0]
    transport_model = transport_model_for_provider(OPENROUTER_PROVIDER_KIND, routing_model)
    runtime_controls = {
        "model_ids": list(setup.model_ids),
        "temperature": float(setup.temperature),
        "output_limit": int(setup.max_output_tokens),
        "timeout_seconds": float(setup.timeout_seconds),
        "allowed_upstreams": list(setup.allowed_upstreams),
        "allow_fallbacks": False,
        "require_parameters": True,
        "data_collection": "deny",
        "data_retention_policy": "deny",
        "zero_data_retention": bool(setup.zero_data_retention),
        "egress_class": setup.egress_class.value,
        "cloud_egress_acknowledged": bool(setup.cloud_egress_acknowledged),
        "max_queued": int(setup.max_queued),
        "max_inflight": int(setup.max_inflight),
        "max_outstanding_per_owner": int(setup.max_outstanding_per_owner),
        "max_retries": int(setup.max_retries),
        "spend_ceiling_microusd": int(setup.spend_ceiling_microusd or 0),
    }
    return ProviderProfile(
        id=setup.profile_id,
        provider_kind=OPENROUTER_PROVIDER_KIND,
        model=transport_model,
        routing_model=routing_model,
        api_base=OPENROUTER_API_BASE,
        secret_env="OPENROUTER_API_KEY",
        options={
            "provider": {
                "only": list(setup.allowed_upstreams),
                "allow_fallbacks": False,
                "require_parameters": True,
                "data_collection": "deny",
                "data_retention_policy": "deny",
                "zdr": bool(setup.zero_data_retention),
            },
            OPENROUTER_RUNTIME_CONTROLS_KEY: runtime_controls,
        },
        capabilities=setup.capabilities,
        task_class="interactive_chat",
        task_classes=("interactive_chat", "vision_analysis", "report_synthesis", "memory_synthesis", "agent_reasoning"),
        budget_class="medium",
        fallback_models=(),
        enabled=True,
        keyless=False,
        safety_notes="Operator-configured OpenRouter profile; credentials stay in the trusted backend source.",
        transport_adapter=(
            "openai_compatible_embeddings"
            if setup.capabilities == (ModelCapability.EMBEDDING.value,)
            else "openai_compatible_chat"
        ),
        context_window_tokens=openrouter_context_window_tokens(setup),
        max_output_tokens=setup.max_output_tokens,
        # Legacy display fields only (#1284): set when a stored amount exists.
        cost_microusd=setup.spend_ceiling_microusd,
        cost_source="operator_spend_ceiling" if setup.spend_ceiling_microusd is not None else None,
        cost_source_updated_at=(datetime.now(timezone.utc).timestamp()
            if setup.spend_ceiling_microusd is not None else None),
        max_latency_ms=max(int(setup.timeout_seconds * 1000), 1),
    )


def route_slots_for_setup(setup: OpenRouterSetup) -> tuple[str, ...]:
    return OPENROUTER_V3_ROUTE_SLOTS if setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION else OPENROUTER_ROUTE_SLOTS


def migrate_openrouter_setup_to_v3(setup: OpenRouterSetup, *, egress_revision: int = 1, allow_unconsented: bool = False) -> OpenRouterSetup:
    """Pure optional projection; preserves all original receipts and consent."""
    if setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION:
        validate_openrouter_setup(setup, allow_unconsented=allow_unconsented)
        return setup
    projected = migrate_openrouter_setup_v1_to_v2(setup, egress_revision=egress_revision, allow_unconsented=allow_unconsented)
    return replace(projected, schema_version=OPENROUTER_SETUP_V3_SCHEMA_VERSION,
        routes={**projected.routes, "audio": None})
