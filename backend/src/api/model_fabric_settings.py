"""Operator configuration, status, and bounded manual model-fabric canaries."""

from __future__ import annotations

import asyncio

import base64
from datetime import datetime, timezone
from decimal import Decimal
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Literal
from uuid import uuid4

import httpx
from config.settings import settings
from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
# #1179 retired voice input; only the stored metadata-access readback remains.
from src.model_fabric.audio_documentation import MetadataSelection, access_readback
from src.utils.http_body import closing_body

from src.approval.runtime import get_current_trust_principal
from src.llm_runtime import provider_profiles
from src.model_fabric import (
    ModelCapability,
    ProviderProfile,
    candidate_from_profile,
    finalized_openai_compatible_body,
    finalized_openai_compatible_embeddings_body,
)
from src.model_fabric.caller_context import CANONICAL_ROUTE_SPECS
from src.model_fabric.caller_context import canonical_route_spec
from src.model_fabric.configuration import (
    ModelFabricConfiguration,
    OPENROUTER_ENV_CREDENTIAL_REF,
    OPENROUTER_SETUP_SCHEMA_VERSION,
    OPENROUTER_SETUP_V2_SCHEMA_VERSION,
    OPENROUTER_SETUP_V3_SCHEMA_VERSION,
    OPENROUTER_V3_ROUTE_SLOTS,
    route_slots_for_setup,
    migrate_openrouter_setup_to_v3,
    OPENROUTER_ROUTE_SLOTS,
    OPENROUTER_VAULT_CREDENTIAL_REF,
    OpenRouterSetup,
    OpenRouterRoute,
    NearTextSetup,
    NearTeeSetup,
    NearTeeSlot,
    NEAR_TEE_IMPLEMENTED_SLOTS,
    NEAR_TEE_SLOT_ALLOWLISTS,
    NEAR_TEE_VAULT_KEY,
    carry_near_tee_consents as _carry_near_tee_consents,
    carry_own_server_consents as _carry_own_server_consents,
    near_tee_profile_for_slot,
    near_tee_slot_block_reason,
    near_tee_policy_for_runtime,
    validate_near_tee_setup,
    NEAR_TEE_PROVIDER_KIND,
    OWN_SERVER_PROVIDER_KIND,
    near_tee_profile_id,
    near_tee_slot,
    own_server_profile_id,
    own_server_route_block_reason,
    route_slot_for_task_class,
    slot_provider,
    InferenceLaneConfig,
    INFERENCE_LANE_SCHEMA_VERSION,
    LaneConcurrencyMode,
    DEFAULT_CONCURRENT_REMOTE_INTERACTIVE_RESERVE,
    DEFAULT_CONCURRENT_REMOTE_MAX_INFLIGHT,
    effective_inference_lane,
    retire_openrouter_setup,
    validate_inference_lane,
    validate_near_text_setup,
    WorkloadPolicy,
    credential_ref_allowed,
    effective_workload_policy,
    normalize_openrouter_model_id,
    openrouter_policy_for_setup,
    openrouter_profile_for_setup,
    openrouter_profiles_for_setup,
    migrate_openrouter_setup_v1_to_v2,
    hydrate_openrouter_credential,
    _openrouter_setup_payload,
    _configuration_payload,
    read_model_fabric_configuration,
    validate_active_model_fabric_configuration,
    validate_openrouter_setup,
    write_model_fabric_configuration,
)
from src.model_fabric.contracts import (
    MODEL_FABRIC_SCHEMA_VERSION,
    OPENROUTER_API_BASE,
    OPENROUTER_PROVIDER_KIND,
    InferenceRequestContext,
    InferenceRequirements,
    InferenceWorkload,
    transport_endpoint,
)
from src.model_fabric.probe import CapabilityProbeObservation, run_capability_probe
from src.model_fabric.proofs import proof_aged_out, proof_is_fresh
from src.model_fabric.receipts import sanitized_endpoint
from src.model_fabric.repository import model_fabric_repository
from src.model_fabric.runtime_status import latest_receipt_persistence, publish_receipt_persistence
from src.model_fabric.retirement import (
    OPENROUTER_RETIRED_LABEL,
    OPENROUTER_RETIRED_REASON,
    NO_ACTIVE_PROVIDER_REASON,
    inference_block_reason,
    openrouter_retired,
)
from src.model_fabric.selector import (
    active_provider_exclusion_reason,
)
from src.vault.repository import vault_repository
from src.model_fabric.remote_inference_admission import (
    get_remote_inference_admission_broker,
)
from src.security.trust_contract import (
    AuthorityGrant,
    ContentOrigin,
    DigestSentinel,
    EgressClass,
    PrincipalType,
    TrustProvenance,
    canonical_digest,
)
from src.model_fabric.near_attestation_evidence import latest_near_attestation_status_for_slot
from src.model_fabric.near_attestation_policy import (
    OUTDATED_TCB_AMBER_DISCLOSURE,
    TcbVerificationStatus,
    invalidate_near_attestation_cache,
    project_near_attestation_status,
)


router = APIRouter()
_CANARY_VERSION = "seraph.manual-canary.v2"
_MANUAL_CANARY_LOCK = threading.Lock()
_MAX_CANARY_TIMEOUT_SECONDS = 180
_DEFAULT_PROOF_TTL_SECONDS = 3600
_MAX_PROOF_TTL_SECONDS = 86400
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PROBE_CAPABILITIES = {
    *(capability.value for capability in ModelCapability if capability is not ModelCapability.AUDIO_INPUT),
    "latency_ms",
    "health",
}
_EMPIRICAL_PROOF_CAPABILITIES = frozenset(_PROBE_CAPABILITIES)
_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nGQAAAAASUVORK5CYII="
)


class ModelFabricProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    provider_kind: str
    model: str
    api_base: str
    secret_env: str = ""
    options: dict[str, object] | None = None
    capabilities: tuple[str, ...] = ()
    cost_tier: str | None = None
    latency_tier: str | None = None
    task_class: str | None = None
    task_classes: tuple[str, ...] = ()
    budget_class: str | None = None
    fallback_models: tuple[str, ...] = ()
    enabled: bool = True
    keyless: bool = False
    safety_notes: str = ""
    transport_adapter: str = "openai_compatible_chat"
    context_window_tokens: int | None = Field(default=None, ge=0)
    max_output_tokens: int | None = Field(default=None, ge=0)
    cost_microusd: int | None = Field(default=None, ge=0)
    cost_source: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
    )
    cost_source_updated_at: float | None = Field(default=None, ge=0)
    local_resource_ms: int | None = Field(default=None, ge=0)
    max_latency_ms: int | None = Field(default=None, ge=0)
    follow_redirects: bool = False
    schema_version: str = "seraph.model-fabric.v1"


class WorkloadPolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_path: str
    egress_class: EgressClass = EgressClass.LOCAL_ONLY
    cloud_egress_acknowledged: bool = False
    allowed_profile_ids: tuple[str, ...] = ()
    allowed_provider_kinds: tuple[str, ...] = ()
    fallback_allowed: bool = False
    max_cost_microusd: int | None = Field(default=None, ge=0)


class OpenRouterRouteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model_id: str
    enabled: bool
    capabilities: list[str]
    allowed_upstreams: list[str]
    temperature: float = Field(ge=0, le=2, allow_inf_nan=False)
    max_output_tokens: int = Field(ge=1, le=131_072)
    timeout_seconds: float = Field(ge=1, le=120, allow_inf_nan=False)
    zero_data_retention: bool
    # Legacy (#1284): accepted from an older client, never compared.
    request_cost_bound_microusd: int | None = Field(default=None, ge=1, le=1_000_000_000)
    # Optional for older clients; an unset window uses the documented default
    # instead of being derived from the output cap.
    context_window_tokens: int | None = Field(default=None, ge=1_024, le=2_097_152)


class OpenRouterRouteSlotsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: OpenRouterRouteInput | None = None
    vision: OpenRouterRouteInput | None = None
    embedding: OpenRouterRouteInput | None = None


class OpenRouterRouteSlotsV3Input(OpenRouterRouteSlotsInput):
    audio: OpenRouterRouteInput | None = None


class OpenRouterSetupInput(BaseModel):
    """Write-only operator setup fields for the fixed OpenRouter route."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["seraph.openrouter.setup.v1", "seraph.openrouter.setup.v2", "seraph.openrouter.setup.v3"] = OPENROUTER_SETUP_SCHEMA_VERSION
    routes: OpenRouterRouteSlotsV3Input | OpenRouterRouteSlotsInput | None = None
    audio_egress_acknowledged: bool = Field(default=False, strict=True)
    vision_egress_acknowledged: bool = Field(default=False, strict=True)
    embedding_egress_acknowledged: bool = Field(default=False, strict=True)

    profile_id: str = "openrouter"
    provider_kind: str = OPENROUTER_PROVIDER_KIND
    api_base: str = OPENROUTER_API_BASE
    model_ids: tuple[str, ...] = ()
    # ``models`` and ``model_id`` keep the API forgiving for clients that use
    # singular or concise naming, while the persisted contract is always
    # ``model_ids``.
    models: tuple[str, ...] | None = None
    model_id: str | None = None
    capabilities: tuple[str, ...] = ()
    modalities: tuple[str, ...] | None = None
    temperature: float = Field(default=0.7, ge=0, le=2)
    max_output_tokens: int = Field(default=4096, ge=1, le=131_072)
    timeout_seconds: float = Field(default=120.0, ge=1, le=120)
    timeout: float | None = Field(default=None, ge=1, le=120)
    allowed_upstreams: tuple[str, ...] = ()
    allow_fallbacks: bool = False
    # Keep the policy name used by WorkloadPolicy available at the request
    # edge; the canonical setup stores only allow_fallbacks.
    fallback_allowed: bool | None = None
    require_parameters: bool = True
    # These are intentionally required at the request boundary.  Persisted
    # dataclasses keep safe defaults for backwards-compatible readback, but a
    # new operator save must explicitly acknowledge the deny policy.
    data_collection: str = Field(..., min_length=1)
    data_retention_policy: str = Field(..., min_length=1)
    zero_data_retention: bool = False
    egress_class: EgressClass = EgressClass.LOCAL_ONLY
    cloud_egress: EgressClass | None = None
    cloud_egress_acknowledged: bool = False
    spend_ceiling_microusd: int | None = Field(default=None, ge=1, le=1_000_000_000, strict=True)
    request_cost_bound_microusd: int | None = Field(default=None, ge=1, le=1_000_000_000, strict=True)
    max_cost_microusd: int | None = Field(default=None, ge=1, le=1_000_000_000, strict=True)
    max_queued: int = Field(default=64, ge=1, le=64)
    max_queue_size: int | None = Field(default=None, ge=1, le=64)
    max_inflight: int = Field(default=1, ge=1, le=1)
    max_outstanding_per_owner: int = Field(default=16, ge=1, le=16)
    max_retries: int = Field(default=2, ge=0, le=2)
    credential_ref: str | None = None
    # SecretStr prevents accidental repr/model dump exposure. The value is
    # consumed only by the trusted PUT handler and never enters a response.
    api_key: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="before")
    @classmethod
    def closed_v2_contract(cls, data):
        if isinstance(data, dict) and data.get("schema_version") != OPENROUTER_SETUP_V3_SCHEMA_VERSION:
            if "audio_egress_acknowledged" in data or isinstance(data.get("routes"), dict) and "audio" in data["routes"]:
                raise ValueError("audio_setup_v3_required")
        if isinstance(data, dict) and data.get("schema_version") == OPENROUTER_SETUP_V3_SCHEMA_VERSION:
            # #1179 retired voice input: a stored v3 setup still saves, but the
            # audio slot can never be enabled or acknowledged again.
            audio = data.get("routes", {}).get("audio") if isinstance(data.get("routes"), dict) else None
            if data.get("audio_egress_acknowledged") is True or isinstance(audio, dict) and audio.get("enabled") is not False:
                raise ValueError("audio_route_retired")
        if isinstance(data, dict) and data.get("schema_version") in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
            legacy = {"model_ids", "models", "model_id", "capabilities", "modalities", "temperature", "max_output_tokens", "timeout_seconds", "timeout", "allowed_upstreams", "zero_data_retention", "request_cost_bound_microusd", "cloud_egress", "max_cost_microusd", "max_queue_size", "fallback_allowed"}
            if legacy.intersection(data):
                raise ValueError("v2 route fields belong inside routes")
            if not isinstance(data.get("routes"), dict):
                raise ValueError("v2 requires routes")
            for field in ("cloud_egress_acknowledged", "allow_fallbacks", "require_parameters"):
                if field in data and type(data[field]) is not bool:
                    raise ValueError("v2 shared booleans must be literal")
            for field in ("max_queued", "max_inflight", "max_outstanding_per_owner", "max_retries"):
                if field in data and type(data[field]) is not int:
                    raise ValueError("v2 shared integers must be strict")
        return data


class NearTextSetupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["seraph.near.text.v1"] = "seraph.near.text.v1"
    enabled: bool = Field(default=False, strict=True)
    profile_id: Literal["near.text"] = "near.text"
    model_id: Literal["z-ai/glm-5.3-flash"] = "z-ai/glm-5.3-flash"
    api_base: Literal["https://cloud-api.near.ai/v1"] = "https://cloud-api.near.ai/v1"
    max_output_tokens: int = Field(default=1024, strict=True, ge=1, le=1024)
    timeout_seconds: float = Field(default=45, ge=1, le=45, allow_inf_nan=False)
    # Accepted from a browser tab loaded before #1284 and dropped.
    request_cost_bound_microusd: int | None = Field(default=None, strict=True, ge=1, le=1_000_000_000)
    spend_ceiling_microusd: int | None = Field(default=None, strict=True, ge=1, le=1_000_000_000)
    plaintext_provider_egress_acknowledged: bool = Field(default=False, strict=True)
    api_key: SecretStr | None = Field(default=None, repr=False)

    @model_validator(mode="before")
    @classmethod
    def literal_timeout(cls, value):
        if isinstance(value, dict) and "timeout_seconds" in value and type(value["timeout_seconds"]) not in (int, float):
            raise ValueError("NEAR timeout must be numeric")
        return value


class NearTeeSlotInput(BaseModel):
    """One NEAR TEE slot (ADR-035); the model comes from the closed allowlist."""

    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(min_length=1, max_length=128)
    enabled: bool = Field(default=False, strict=True)
    max_input_tokens: int = Field(strict=True, ge=1, le=1_048_576)
    max_output_tokens: int = Field(strict=True, ge=1, le=65_536)
    timeout_seconds: float = Field(default=30, ge=1, le=120, allow_inf_nan=False)
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    # Accepted from a browser tab loaded before #1284 and dropped; a stored
    # slot keeps its legacy value only to keep its proofs and consent bound.
    request_cost_bound_microusd: int | None = Field(default=None, strict=True, ge=1, le=1_000_000_000)
    # Background catalog refresh cadence hint in hours (#1178); not an expiry.
    catalog_ttl_hours: int = Field(default=24, strict=True, ge=1, le=24)
    # Embedding slot only (1-64 inputs per request).
    max_batch_size: int | None = Field(default=None, strict=True, ge=1, le=64)
    plaintext_provider_egress_acknowledged: bool = Field(default=False, strict=True)
    # Vision only: the separate screenshot purpose consent. Screenshots reach
    # the NEAR gateway in plaintext (ADR-035); never implied by the text slot.
    screenshot_plaintext_egress_acknowledged: bool = Field(default=False, strict=True)
    # Release 3 D4 (#1472): operator-only per-slot toggle permitting OutOfDate
    # TCB ONLY on explicit non-sensitive chat routes (text slot only; keeps
    # tee_verified=False). Never toggleable by an agent, tool, or SESSION_LOW_RISK grant.
    allow_outdated_tcb: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def literal_numbers(cls, value):
        if isinstance(value, dict):
            for key in ("timeout_seconds", "temperature"):
                if key in value and value[key] is not None and type(value[key]) not in (int, float):
                    raise ValueError("NEAR TEE numbers must be numeric")
        return value


class NearTeeSlotsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Text (PR3b), embedding (PR3d) and vision (PR4) are accepted. An omitted
    # slot keeps its stored value; an explicit null removes it.
    text: NearTeeSlotInput | None = None
    vision: NearTeeSlotInput | None = None
    embedding: NearTeeSlotInput | None = None


class NearTeeSetupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["seraph.near.tee.setup.v1"] = "seraph.near.tee.setup.v1"
    api_base: Literal["https://cloud-api.near.ai/v1"] = "https://cloud-api.near.ai/v1"
    slots: NearTeeSlotsInput = Field(default_factory=NearTeeSlotsInput)
    api_key: SecretStr | None = Field(default=None, repr=False)


class NearTeeCatalogCheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_policy_revision: int = Field(ge=1, strict=True)


class OwnServerSlotInput(BaseModel):
    """One slot served by the operator's own server (ADR-040)."""

    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(min_length=1, max_length=256)
    enabled: bool = Field(default=False, strict=True)
    max_input_tokens: int = Field(strict=True, ge=1, le=2_097_152)
    max_output_tokens: int = Field(strict=True, ge=1, le=131_072)
    timeout_seconds: float = Field(default=120, ge=1, le=600, allow_inf_nan=False)
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    # Embedding slot only (ADR-040 PR 4): inputs per /embeddings request.
    max_batch_size: int | None = Field(default=None, strict=True, ge=1, le=64)
    # Optional OpenAI-compatible reasoning_effort for text/vision slots.
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None
    # The explicit acknowledgement: this slot's data goes to the operator's
    # server as sent (plain HTTP or HTTPS, as the label says).
    data_egress_acknowledged: bool = Field(default=False, strict=True)

    @model_validator(mode="before")
    @classmethod
    def literal_numbers(cls, value):
        if isinstance(value, dict):
            for key in ("timeout_seconds", "temperature"):
                if key in value and value[key] is not None and type(value[key]) not in (int, float):
                    raise ValueError("own server numbers must be numeric")
        return value


class OwnServerSlotsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # An omitted slot keeps its stored value; an explicit null removes it.
    text: OwnServerSlotInput | None = None
    vision: OwnServerSlotInput | None = None
    embedding: OwnServerSlotInput | None = None


class SlotProvidersInput(BaseModel):
    """The per-slot "Where models run" choice; an omitted slot keeps its choice."""

    model_config = ConfigDict(extra="forbid")
    text: Literal["near_tee", "own_server"] | None = None
    vision: Literal["near_tee", "own_server"] | None = None
    embedding: Literal["near_tee", "own_server", "local_onnx"] | None = None


class OwnServerSetupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["seraph.own_server.setup.v1"] = "seraph.own_server.setup.v1"
    # Omitted keeps the stored address; null removes it.
    base_url: str | None = Field(default=None, max_length=512)
    slot_providers: SlotProvidersInput = Field(default_factory=SlotProvidersInput)
    slots: OwnServerSlotsInput = Field(default_factory=OwnServerSlotsInput)
    # Write-only: stored in the vault, never returned (fingerprint only).
    api_key: SecretStr | None = Field(default=None, repr=False)
    clear_api_key: bool = Field(default=False, strict=True)


class OwnServerCheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_policy_revision: int = Field(ge=1, strict=True)
    # Omitted: the saved address. The stored key goes only to the saved
    # address; a key typed for another address travels with this check only.
    base_url: str | None = Field(default=None, max_length=512)
    api_key: SecretStr | None = Field(default=None, repr=False)


class InferenceLaneInput(BaseModel):
    """Provider-neutral shared-lane queue bounds (ADR-035); no money (ADR-037)."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["seraph.inference.lane.v1"] = INFERENCE_LANE_SCHEMA_VERSION
    # Accepted from an older client and dropped (#1284).
    spend_ceiling_microusd: int | None = Field(default=None, strict=True, ge=1, le=1_000_000_000)
    max_queued: int = Field(default=64, strict=True, ge=1, le=64)
    max_inflight: int = Field(default=1, strict=True, ge=1, le=8)
    max_outstanding_per_owner: int = Field(default=16, strict=True, ge=1, le=16)
    max_retries: int = Field(default=2, strict=True, ge=0, le=2)
    interactive_reserve: int | None = Field(default=None, strict=True, ge=0, le=7)
    concurrency_mode: LaneConcurrencyMode | None = None
    request_reserve_review_microusd: int | None = Field(default=None, strict=True, ge=1, le=1_000_000_000)

    @model_validator(mode="after")
    def _validate_concurrency_bounds(self) -> "InferenceLaneInput":
        if self.concurrency_mode is LaneConcurrencyMode.CONCURRENT_REMOTE:
            if "max_inflight" not in self.model_fields_set:
                self.max_inflight = DEFAULT_CONCURRENT_REMOTE_MAX_INFLIGHT
            if "interactive_reserve" not in self.model_fields_set:
                self.interactive_reserve = min(
                    DEFAULT_CONCURRENT_REMOTE_INTERACTIVE_RESERVE,
                    max(self.max_inflight - 1, 0),
                )
        elif self.concurrency_mode is LaneConcurrencyMode.SERIAL_LOCAL_GPU:
            if self.max_inflight != 1:
                raise ValueError("serial_local_gpu requires max_inflight == 1")
            if self.interactive_reserve not in (None, 0):
                raise ValueError("serial_local_gpu requires interactive_reserve == 0")
        if self.interactive_reserve is not None:
            if self.max_inflight == 1 and self.interactive_reserve != 0:
                raise ValueError("interactive_reserve must be 0 when max_inflight == 1")
            if self.max_inflight > 1 and not (0 <= self.interactive_reserve < self.max_inflight):
                raise ValueError("interactive_reserve must satisfy 0 <= interactive_reserve < max_inflight")
        return self


class ModelFabricConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profiles: tuple[ModelFabricProfileInput, ...] = ()
    workload_policies: tuple[WorkloadPolicyInput, ...] = ()
    openrouter: OpenRouterSetupInput | None = None
    openrouter_setup: OpenRouterSetupInput | None = None
    near_text: NearTextSetupInput | None = None
    near_tee: NearTeeSetupInput | None = None
    own_server: OwnServerSetupInput | None = None
    inference_lane: InferenceLaneInput | None = None
    expected_policy_revision: int | None = Field(default=None, ge=1, strict=True)
    audio_metadata_access: MetadataSelection | None = None

    @model_validator(mode="after")
    def one_openrouter_setup_field(self):
        if self.openrouter is not None and self.openrouter_setup is not None:
            raise ValueError("send only one OpenRouter setup object")
        if "near_text" in self.model_fields_set:
            if self.near_text is None:
                raise ValueError("disable NEAR with enabled=false, not null")
            if self.openrouter is not None or self.openrouter_setup is not None:
                raise ValueError("send only one provider setup mutation")
        if "near_tee" in self.model_fields_set:
            if self.near_tee is None:
                raise ValueError("disable NEAR TEE slots with enabled=false, not null")
            if {"openrouter", "openrouter_setup", "near_text", "inference_lane", "profiles", "workload_policies"}.intersection(self.model_fields_set):
                raise ValueError("send NEAR TEE as its own mutation")
        if "own_server" in self.model_fields_set:
            if self.own_server is None:
                raise ValueError("move slots back to NEAR AI with slot_providers, not null")
            if {"openrouter", "openrouter_setup", "near_text", "near_tee", "inference_lane", "profiles",
                    "workload_policies"}.intersection(self.model_fields_set):
                raise ValueError("send your own server as its own mutation")
        if "inference_lane" in self.model_fields_set:
            if self.inference_lane is None:
                raise ValueError("the inference lane cannot be deleted")
            if {"openrouter", "openrouter_setup", "near_text", "profiles", "workload_policies"}.intersection(self.model_fields_set):
                raise ValueError("send the inference lane as its own mutation")
        return self


class CapabilityCanaryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_id: str
    capability: str
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=_MAX_CANARY_TIMEOUT_SECONDS)
    # Stored as the proof's ``expires_at``. Advisory for NEAR TEE slot
    # profiles, whose capability checks never expire by age (#1178); still
    # accepted so older clients keep working.
    proof_ttl_seconds: int = Field(default=_DEFAULT_PROOF_TTL_SECONDS, ge=60, le=_MAX_PROOF_TTL_SECONDS)
    transformation_digest: str = DigestSentinel.NO_TRANSFORMATION
    redaction_applied: bool = False
    # NEAR TEE vision ``structured_output`` only (#1167): which request mode
    # the check exercises. Omitted, the slot's effective mode (json_schema
    # when the catalog lists structured outputs or a current json_schema proof
    # established it, otherwise prompt-JSON). ``json_schema`` asks a live check
    # to establish json_schema when NEAR's catalog omits the feature.
    structured_mode: Literal["json_schema", "prompt_json"] | None = None


def _openrouter_setup_from_input(
    body: OpenRouterSetupInput,
    *,
    existing: OpenRouterSetup | None = None,
) -> OpenRouterSetup:
    """Convert request aliases into the canonical persisted setup shape."""
    if body.provider_kind != OPENROUTER_PROVIDER_KIND:
        raise ValueError("OpenRouter setup accepts only the openrouter provider")
    if body.api_base.rstrip("/") != OPENROUTER_API_BASE:
        raise ValueError("OpenRouter endpoint is fixed to https://openrouter.ai/api/v1")
    raw_models = tuple(body.model_ids)
    if body.models is not None:
        if raw_models and tuple(body.models) != raw_models:
            raise ValueError("OpenRouter model_ids and models disagree")
        raw_models = tuple(body.models)
    if body.model_id is not None:
        if raw_models and raw_models != (body.model_id,):
            raise ValueError("OpenRouter model_id and model_ids disagree")
        raw_models = (body.model_id,)
    model_ids = tuple(normalize_openrouter_model_id(value) for value in raw_models)
    capabilities = tuple(body.modalities if body.modalities is not None else body.capabilities)
    if body.fallback_allowed is True:
        raise ValueError("OpenRouter fallbacks must be disabled")
    if body.fallback_allowed is False and body.allow_fallbacks:
        raise ValueError("OpenRouter fallback policy fields disagree")
    egress_class = body.cloud_egress or body.egress_class
    spend_ceiling = body.spend_ceiling_microusd
    if body.max_cost_microusd is not None:
        if spend_ceiling is not None and body.max_cost_microusd != spend_ceiling:
            raise ValueError("OpenRouter spend ceiling fields disagree")
        spend_ceiling = body.max_cost_microusd
    credential_ref = body.credential_ref
    if credential_ref == "OPENROUTER_API_KEY":
        credential_ref = OPENROUTER_ENV_CREDENTIAL_REF
    supplied_key = body.api_key.get_secret_value() if body.api_key is not None else ""
    if (
        existing is not None
        and not supplied_key.strip()
        and body.credential_ref is not None
        and credential_ref != existing.credential_ref
    ):
        raise ValueError("blank API key input cannot replace the persisted credential reference")
    return OpenRouterSetup(
        profile_id=body.profile_id,
        model_ids=model_ids,
        capabilities=capabilities,
        temperature=body.temperature,
        max_output_tokens=body.max_output_tokens,
        timeout_seconds=body.timeout if body.timeout is not None else body.timeout_seconds,
        allowed_upstreams=tuple(item.strip() for item in body.allowed_upstreams),
        allow_fallbacks=body.allow_fallbacks,
        require_parameters=body.require_parameters,
        data_collection=body.data_collection.strip().lower(),
        data_retention_policy=body.data_retention_policy.strip().lower(),
        zero_data_retention=body.zero_data_retention,
        egress_class=egress_class,
        cloud_egress_acknowledged=body.cloud_egress_acknowledged,
        spend_ceiling_microusd=spend_ceiling,
        request_cost_bound_microusd=body.request_cost_bound_microusd,
        max_queued=body.max_queue_size if body.max_queue_size is not None else body.max_queued,
        max_inflight=body.max_inflight,
        max_outstanding_per_owner=body.max_outstanding_per_owner,
        max_retries=body.max_retries,
        credential_ref=credential_ref or (
            existing.credential_ref if existing is not None else OPENROUTER_VAULT_CREDENTIAL_REF
        ),
        credential_fingerprint=existing.credential_fingerprint if existing is not None else None,
        schema_version=body.schema_version,
        routes={slot: OpenRouterRoute(**{**route.model_dump(),
            "model_id": normalize_openrouter_model_id(route.model_id),
            "capabilities": tuple(route.capabilities), "allowed_upstreams": tuple(route.allowed_upstreams)}) if route is not None else None
            for slot, route in ((slot, getattr(body.routes, slot)) for slot in (OPENROUTER_V3_ROUTE_SLOTS if body.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION else OPENROUTER_ROUTE_SLOTS))} if body.routes is not None else None,
        purpose_consents=existing.purpose_consents if existing is not None and body.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION} else None,
    )


def _configured_openrouter_key() -> str:
    """Read the trusted process configuration without including it in output."""
    return str(settings.openrouter_api_key or os.getenv("OPENROUTER_API_KEY", "") or "").strip()


def _fingerprint_secret(value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


async def _store_setup_credential(
    setup: OpenRouterSetup,
    api_key: SecretStr | None,
) -> OpenRouterSetup:
    """Store a newly supplied key in the existing encrypted vault."""
    raw_key = api_key.get_secret_value() if api_key is not None else ""
    if not raw_key.strip():
        # A blank write means "keep the current credential".  In particular,
        # an already hydrated vault credential must remain vault-backed; it
        # must never be silently relabelled as an environment secret.
        configured_key = (
            str(settings.openrouter_api_key or "").strip()
            if setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF
            else _configured_openrouter_key()
        )
        if not configured_key and setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF:
            try:
                configured_key = str(await vault_repository.get("openrouter_api_key") or "").strip()
            except Exception:
                # Policy-only keyless saves remain safe when the vault is
                # temporarily unavailable.  Preserve the prior reference and
                # fingerprint so status can report configuration_required.
                configured_key = ""
        if configured_key and setup.credential_ref in {
            OPENROUTER_VAULT_CREDENTIAL_REF,
            OPENROUTER_ENV_CREDENTIAL_REF,
        }:
            return OpenRouterSetup(
                **{
                    **setup.__dict__,
                    "credential_fingerprint": _fingerprint_secret(configured_key),
                }
            )
        return setup
    if len(raw_key) > 512 or any(ord(character) < 32 or ord(character) == 127 for character in raw_key):
        raise ValueError("OpenRouter API key contains unsafe characters")
    if setup.credential_ref not in {OPENROUTER_VAULT_CREDENTIAL_REF, OPENROUTER_ENV_CREDENTIAL_REF}:
        raise ValueError("OpenRouter credential reference must use the trusted vault or env reference")
    try:
        await vault_repository.store(
            "openrouter_api_key",
            raw_key,
            description="Seraph OpenRouter API key (write-only settings input)",
        )
    except Exception as exc:
        raise RuntimeError("OpenRouter credential persistence failed") from exc
    # Keep the current process usable after save. The persisted source remains
    # the encrypted vault; this assignment is never returned or logged here.
    settings.openrouter_api_key = raw_key
    return OpenRouterSetup(
        **{
            **setup.__dict__,
            "credential_ref": OPENROUTER_VAULT_CREDENTIAL_REF,
            "credential_fingerprint": _fingerprint_secret(raw_key),
        }
    )


async def _snapshot_setup_credential() -> str | None:
    """Read the prior vault value for a compensating credential update."""
    try:
        return await vault_repository.get("openrouter_api_key")
    except Exception as exc:
        # Do not write a replacement when the previous value cannot be
        # recovered.  That would make a later configuration failure unable to
        # restore the operator's credential safely.
        raise RuntimeError("OpenRouter credential snapshot failed") from exc


async def _restore_setup_credential(
    previous_vault_value: str | None,
    previous_process_value: str,
) -> None:
    """Restore both credential sources after a failed configuration write."""
    try:
        if previous_vault_value is None:
            await vault_repository.delete("openrouter_api_key")
        else:
            await vault_repository.store(
                "openrouter_api_key",
                previous_vault_value,
                description="Seraph OpenRouter API key (write-only settings input)",
            )
    except Exception as exc:
        settings.openrouter_api_key = previous_process_value
        raise RuntimeError("OpenRouter credential rollback failed") from exc
    settings.openrouter_api_key = previous_process_value


def _setup_configuration(
    setup: OpenRouterSetup,
    *,
    profiles: tuple[ModelFabricProfileInput, ...],
    policies: tuple[WorkloadPolicyInput, ...],
    existing_profiles: tuple[ProviderProfile, ...] = (),
) -> ModelFabricConfiguration:
    generated_profiles = openrouter_profiles_for_setup(setup, existing=existing_profiles)
    if profiles:
        raise ValueError(
            "OpenRouter setup owns the canonical profile; omit API-supplied profiles"
        )
    else:
        configured_profiles = generated_profiles
    if policies:
        raise ValueError(
            "OpenRouter setup owns the canonical workload policies; omit API-supplied policies"
        )
    else:
        configured_policies = tuple(
            openrouter_policy_for_setup(setup, runtime_path)
            for runtime_path in CANONICAL_ROUTE_SPECS
            if runtime_path != "audio_transcription" or setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION
        )
    return ModelFabricConfiguration(
        profiles=configured_profiles,
        workload_policies=configured_policies,
        status="ready",
        openrouter_setup=setup,
    )


def _carry_near_consent(setup, persisted, revision):
    if setup is None:
        return None
    prior = persisted.near_text
    # Legacy amounts (#1284) never decide whether the route changed.
    ignored = dict(spend_ceiling_microusd=None, request_cost_bound_microusd=None, plaintext_egress_consent_revision=None)
    unchanged = prior is not None and replace(prior, **ignored) == replace(setup, **ignored)
    current = prior is not None and prior.enabled and not persisted.egress_revoked and prior.plaintext_egress_consent_revision == persisted.egress_revision
    return replace(setup, plaintext_egress_consent_revision=revision if setup.enabled and unchanged and current else None)


def _consented_near_tee_slots(setup, revision):
    """Enabled NEAR TEE slots whose purpose consent is current at ``revision``;
    only these can contact NEAR."""
    if setup is None:
        return []
    return [slot for slot in (setup.slots or {}).values()
        if slot is not None and slot.enabled and slot.purpose_consent_revision == revision]


def _require_operator_for_outdated_tcb_toggle(request: Request) -> None:
    """Enforce that only an authenticated operator may toggle allow_outdated_tcb.

    Agents, tools, service/runtime/anonymous principals, and SESSION_LOW_RISK
    grants are always refused with HTTP 403 (ADR-042 Release 3 D4).
    """
    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="near_tee_allow_outdated_tcb_operator_only")

    def _is_direct_operator(principal: object) -> bool:
        if principal is None:
            return False
        if not getattr(principal, "authenticated", False) or getattr(principal, "revoked", False):
            return False
        raw_type = getattr(principal, "principal_type", None)
        try:
            principal_type = PrincipalType(raw_type)
        except (TypeError, ValueError):
            return False
        if principal_type is not PrincipalType.OPERATOR:
            return False
        grants = {
            str(getattr(grant, "value", grant)).strip().lower()
            for grant in (getattr(principal, "grants", ()) or ())
        }
        if "session_low_risk" in grants:
            return False
        return True

    context_principal = get_current_trust_principal()
    if context_principal is not None and not _is_direct_operator(context_principal):
        raise HTTPException(status_code=403, detail="near_tee_allow_outdated_tcb_operator_only")
    request_principal = getattr(getattr(request.state, "operator", None), "principal", None)
    effective_principal = request_principal or context_principal
    if not _is_direct_operator(effective_principal):
        raise HTTPException(status_code=403, detail="near_tee_allow_outdated_tcb_operator_only")
    raw_grant_scope = getattr(request.state, "grant_scope", None)
    grant_scope = str(getattr(raw_grant_scope, "value", raw_grant_scope) or "").strip().upper()
    if (
        grant_scope == "SESSION_LOW_RISK"
        or str(request.headers.get("x-seraph-grant-scope", "") or "").strip().upper() == "SESSION_LOW_RISK"
        or bool(getattr(request.state, "agent_invoked", False))
        or bool(getattr(request.state, "tool_invoked", False))
        or str(request.headers.get("x-seraph-agent-tool", "") or "").strip().lower() in {"1", "true", "yes"}
    ):
        raise HTTPException(status_code=403, detail="near_tee_allow_outdated_tcb_operator_only")


async def _put_near_tee(body, persisted, request):
    """Witnessed revoke (r+1) -> credential/accounting -> activate (r+2), with CAS."""
    from src.workspace.accounting_witness import maintenance_accounting_lock, PolicyRevisionConflict, configuration_digest, policy_continuity
    from src.workspace.production import read_lifecycle_receipt
    from src.workflows.job_runtime import durable_job_repository
    revision = persisted.egress_revision
    if body.expected_policy_revision != revision or persisted.status == "degraded":
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
    if {"profiles", "workload_policies"}.intersection(body.model_fields_set):
        raise HTTPException(status_code=422, detail="NEAR TEE owns its slot routes")
    incoming = body.near_tee
    prior = persisted.near_tee
    sent = incoming.slots.model_fields_set
    slots: dict[str, NearTeeSlot | None] = {}
    acknowledged: dict[str, bool] = {}
    omitted: set[str] = set()
    screenshot_withdrawn = False
    for name in NEAR_TEE_IMPLEMENTED_SLOTS:
        if name not in sent:
            omitted.add(name)
            # Additive slot mutations: an omitted slot keeps its stored value.
            # Its consent carries only when it is still current; it is never
            # newly granted without a fresh acknowledgement (no resurrection).
            prior_slot = (prior.slots or {}).get(name) if prior is not None else None
            if prior_slot is not None:
                slots[name] = prior_slot
            continue
        prior_slot = (prior.slots or {}).get(name) if prior is not None else None
        slot_input = getattr(incoming.slots, name)
        if slot_input is None:
            if prior_slot is not None and prior_slot.allow_outdated_tcb:
                _require_operator_for_outdated_tcb_toggle(request)
            slots[name] = None
            continue
        if slot_input.model_id not in NEAR_TEE_SLOT_ALLOWLISTS[name]:
            raise HTTPException(status_code=422, detail="near_tee_model_not_allowlisted")
        if name != "vision" and slot_input.screenshot_plaintext_egress_acknowledged:
            raise HTTPException(status_code=422, detail="near_tee_screenshot_consent_vision_only")
        if slot_input.allow_outdated_tcb and name != "text":
            raise HTTPException(status_code=422, detail="near_tee_allow_outdated_tcb_text_slot_only")
        prior_allow_outdated = bool(prior_slot.allow_outdated_tcb) if prior_slot is not None else False
        if (
            slot_input.allow_outdated_tcb != prior_allow_outdated
            or ("allow_outdated_tcb" in slot_input.model_fields_set and slot_input.allow_outdated_tcb)
        ):
            _require_operator_for_outdated_tcb_toggle(request)
        fields = slot_input.model_dump(exclude={"plaintext_provider_egress_acknowledged",
            "screenshot_plaintext_egress_acknowledged", "request_cost_bound_microusd"})
        # A sent amount is dropped (#1284). The stored slot's legacy amount is
        # carried while its model is unchanged, so its profile contract (and
        # the proofs and consent bound to it) stay exactly as they were.
        legacy = (prior_slot.request_cost_bound_microusd
            if prior_slot is not None and prior_slot.model_id == slot_input.model_id else None)
        slots[name] = NearTeeSlot(**fields, request_cost_bound_microusd=legacy)
        acknowledged[name] = slot_input.plaintext_provider_egress_acknowledged and (
            name != "vision" or slot_input.screenshot_plaintext_egress_acknowledged)
        if (name == "vision" and "screenshot_plaintext_egress_acknowledged" in slot_input.model_fields_set
                and not slot_input.screenshot_plaintext_egress_acknowledged):
            # An explicit false withdraws the screenshot consent, even on an
            # otherwise unchanged slot whose consent would carry.
            screenshot_withdrawn = True
    setup = NearTeeSetup(credential_fingerprint=prior.credential_fingerprint if prior else None, slots=slots)
    raw_key = incoming.api_key.get_secret_value() if incoming.api_key is not None else ""
    if raw_key.strip():
        if len(raw_key) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in raw_key):
            raise HTTPException(status_code=422, detail="NEAR API key contains unsafe characters")
        setup = replace(setup, credential_fingerprint=_fingerprint_secret(raw_key))
    try:
        validate_near_tee_setup(setup)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    final_revision = revision + 2
    setup = _carry_near_tee_consents(setup, persisted, final_revision)
    consented = {}
    for name, slot in (setup.slots or {}).items():
        if name == "vision" and screenshot_withdrawn and slot is not None and slot.purpose_consent_revision is not None:
            # Saved, but blocked on near_tee_purpose_consent_required.
            consented[name] = replace(slot, purpose_consent_revision=None)
            continue
        if slot is not None and slot.enabled and slot.purpose_consent_revision is None:
            if name in omitted:
                # An omitted slot whose consent cannot be carried stays as
                # stored but blocked (near_tee_purpose_consent_required); it
                # never blocks saving another slot.
                consented[name] = slot
                continue
            if not acknowledged.get(name):
                raise HTTPException(status_code=403, detail=("near_tee_screenshot_acknowledgement_required"
                    if name == "vision" else "near_tee_plaintext_acknowledgement_required"))
            slot = replace(slot, purpose_consent_revision=final_revision)
        consented[name] = slot
    setup = replace(setup, slots=consented)
    # Only enabled slots with current consent can contact NEAR: they alone
    # lift a revocation.
    usable = [slot for slot in consented.values() if slot is not None and slot.enabled
        and slot.purpose_consent_revision == final_revision]
    any_enabled = bool(usable)
    near_text = _carry_near_consent(persisted.near_text, persisted, final_revision)
    old_or = retire_openrouter_setup(persisted.openrouter_setup) if openrouter_retired() else persisted.openrouter_setup
    target = replace(persisted, near_tee=setup, near_text=near_text, openrouter_setup=old_or,
        own_server=_carry_own_server_consents(persisted.own_server, persisted, final_revision),
        profiles=_retired_profiles(persisted.profiles), status="ready", error_code=None,
        egress_revision=final_revision, egress_revoked=persisted.egress_revoked and not any_enabled,
        egress_revocation_key=None, updated_at=datetime.now(timezone.utc).isoformat())
    try:
        validate_active_model_fabric_configuration(target)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    previous_key = await vault_repository.get(NEAR_TEE_VAULT_KEY) if raw_key.strip() else None
    if setup.credential_fingerprint and setup.credential_fingerprint != (prior.credential_fingerprint if prior else None):
        # ADR-035 amendment #1178: capability checks are a one-time setup gate
        # bound to the credential; a new key needs them again. Recorded before
        # publication, so a failed save errs towards a re-check.
        from src.model_fabric.configuration import record_near_tee_credential_binding
        try:
            record_near_tee_credential_binding(setup.credential_fingerprint)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=503, detail="provider_policy_publication_unavailable") from exc
    mutated = False
    root = Path(settings.workspace_dir).resolve()
    try:
        try:
            with maintenance_accounting_lock(root) as workspace:
                write_model_fabric_configuration(replace(target, egress_revision=revision + 1, egress_revoked=True),
                    expected_revision=revision, publication_workspace=workspace)
                try:
                    if raw_key.strip():
                        mutated = True
                        await vault_repository.store(NEAR_TEE_VAULT_KEY, raw_key,
                            description="Seraph NEAR TEE key (write-only settings input)")
                    await _ensure_spend_ledger(durable_job_repository, workspace)
                    write_model_fabric_configuration(target, expected_revision=revision + 1, publication_workspace=workspace)
                except Exception:
                    if mutated:
                        path = root / "model-fabric-settings.json"
                        actual = json.loads(path.read_text()) if path.is_file() else None
                        witness = read_lifecycle_receipt(workspace) or {}
                        active = isinstance(actual, dict) and configuration_digest(actual) == configuration_digest(_configuration_payload(target)) and policy_continuity(workspace, actual)[0]
                        if not active and isinstance(actual, dict) and actual.get("egress_revoked") is True and witness.get("provider_policy", {}).get("state") == "revoked":
                            if previous_key is None:
                                await vault_repository.delete(NEAR_TEE_VAULT_KEY)
                            else:
                                await vault_repository.store(NEAR_TEE_VAULT_KEY, previous_key)
                    raise
        except PolicyRevisionConflict as exc:
            raise HTTPException(status_code=409, detail="provider_policy_revision_changed") from exc
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(status_code=503, detail="provider_policy_publication_unavailable") from exc
    finally:
        # Always invalidate cached route attestation bindings on any two-step
        # NEAR TEE publication attempt so a partial write or CAS conflict never
        # leaves stale/revoked or toggled bindings in memory.
        invalidate_near_attestation_cache()
    return await model_fabric_settings_payload()


def _own_server_key_input(secret: SecretStr | None) -> str:
    raw = secret.get_secret_value() if secret is not None else ""
    if raw.strip() and (len(raw) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in raw)):
        raise HTTPException(status_code=422, detail="own_server_api_key_invalid")
    return raw if raw.strip() else ""


async def _put_own_server(body, persisted):
    """ADR-040: the operator's own server. Witnessed revoke (r+1) -> key ->
    activate (r+2) with CAS, exactly like the NEAR TEE save.

    Consent is bound to the provider, the checked endpoint revision and the
    model: switching a slot's provider, a new endpoint revision or another
    model withdraws it; a global revoke covers it.
    """
    from src.model_fabric.configuration import (LOCAL_ONNX_PROVIDER_KIND, OWN_SERVER_CREDENTIAL_REF,
        OWN_SERVER_IMPLEMENTED_SLOTS, OWN_SERVER_PROVIDER_KIND, OWN_SERVER_SLOTS, OWN_SERVER_VAULT_KEY,
        OwnServerSetup, OwnServerSlot, own_server_last_revision, promote_own_server_candidate,
        read_own_server_candidate, read_own_server_endpoint, validate_own_server_setup)
    from src.model_fabric.own_server_endpoint import OwnServerError, parse_base_url
    from src.workspace.accounting_witness import maintenance_accounting_lock, PolicyRevisionConflict, configuration_digest, policy_continuity
    from src.workspace.production import read_lifecycle_receipt
    from src.workflows.job_runtime import durable_job_repository
    revision = persisted.egress_revision
    if body.expected_policy_revision != revision or persisted.status == "degraded":
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
    incoming = body.own_server
    prior = persisted.own_server or OwnServerSetup()
    base_url = prior.base_url
    if "base_url" in incoming.model_fields_set:
        if incoming.base_url is None:
            base_url = None
        else:
            try:
                base_url = parse_base_url(incoming.base_url).base_url
            except OwnServerError as exc:
                raise HTTPException(status_code=422, detail=exc.code) from None
    providers = dict(prior.slot_providers or {})
    for name in incoming.slot_providers.model_fields_set:
        choice = getattr(incoming.slot_providers, name)
        if choice is None or choice == "near_tee":
            providers.pop(name, None)
        elif choice == LOCAL_ONNX_PROVIDER_KIND:
            raise HTTPException(status_code=422, detail="local_onnx_own_server_save_unsupported")
        elif name not in OWN_SERVER_IMPLEMENTED_SLOTS:
            raise HTTPException(status_code=422, detail="own_server_slot_not_implemented")
        else:
            providers[name] = OWN_SERVER_PROVIDER_KIND
    slots = dict(prior.slots or {})
    acknowledged: dict[str, bool] = {}
    for name in incoming.slots.model_fields_set:
        slot_input = getattr(incoming.slots, name)
        if slot_input is None:
            slots[name] = None
            continue
        if name not in OWN_SERVER_IMPLEMENTED_SLOTS and slot_input.enabled:
            raise HTTPException(status_code=422, detail="own_server_slot_not_implemented")
        if name == "embedding" and slot_input.temperature is not None:
            raise HTTPException(status_code=422, detail="own_server_embedding_temperature_unsupported")
        if name != "embedding" and slot_input.max_batch_size is not None:
            raise HTTPException(status_code=422, detail="own_server_batch_size_embedding_only")
        if name == "embedding" and slot_input.reasoning_effort is not None:
            raise HTTPException(status_code=422, detail="own_server_embedding_reasoning_unsupported")
        prior_slot = slots.get(name)
        fields = slot_input.model_dump(exclude={"data_egress_acknowledged"})
        slots[name] = OwnServerSlot(**fields,
            purpose_consent_revision=prior_slot.purpose_consent_revision if prior_slot is not None else None,
            consent_endpoint_revision=prior_slot.consent_endpoint_revision if prior_slot is not None else None)
        acknowledged[name] = slot_input.data_egress_acknowledged
    raw_key = _own_server_key_input(incoming.api_key)
    if raw_key and incoming.clear_api_key:
        raise HTTPException(status_code=422, detail="own_server_api_key_conflict")
    credential_ref, fingerprint = prior.credential_ref, prior.credential_fingerprint

    def origin(url):
        if url is None:
            return None
        parsed = parse_base_url(url)
        return parsed.scheme, parsed.host, parsed.port

    # The stored key belongs to the address it was entered for: a new scheme,
    # host or port drops it unless this same save supplies a key.
    origin_changed = prior.credential_fingerprint is not None and origin(prior.base_url) != origin(base_url)
    drop_key = bool(incoming.clear_api_key) or (origin_changed and not raw_key)
    if raw_key:
        credential_ref, fingerprint = OWN_SERVER_CREDENTIAL_REF, _fingerprint_secret(raw_key)
    elif drop_key:
        credential_ref = fingerprint = None
    record = read_own_server_endpoint()
    matching = record if record is not None and base_url is not None and record.base_url == base_url else None
    if matching is None and base_url is not None:
        # A checked address not saved yet: its candidate record becomes the
        # saved one only after this save is published.
        candidate = read_own_server_candidate()
        matching = candidate if candidate is not None and candidate.base_url == base_url else None
    floor = max(prior.endpoint_revision_floor, own_server_last_revision())
    setup = OwnServerSetup(base_url=base_url, credential_ref=credential_ref, credential_fingerprint=fingerprint,
        slot_providers=providers or None, slots=slots or None, endpoint_revision_floor=floor)
    final_revision = revision + 2
    setup = _carry_own_server_consents(setup, persisted, final_revision)
    if fingerprint != prior.credential_fingerprint:
        # A new or removed key is a new credential binding: consent again.
        setup = replace(setup, slots={name: (None if slot is None else replace(slot, purpose_consent_revision=None,
            consent_endpoint_revision=None)) for name, slot in (setup.slots or {}).items()} or None)
    consented: dict[str, OwnServerSlot | None] = {}
    for name, slot in (setup.slots or {}).items():
        if (slot is not None and slot.enabled and slot.purpose_consent_revision is None
                and providers.get(name) == OWN_SERVER_PROVIDER_KIND and name in acknowledged):
            if base_url is None:
                raise HTTPException(status_code=409, detail="own_server_base_url_required")
            if matching is None:
                raise HTTPException(status_code=409, detail="own_server_not_checked")
            if matching.address_changed:
                raise HTTPException(status_code=409, detail="own_server_address_changed")
            if slot.model_id not in matching.models:
                raise HTTPException(status_code=422, detail="own_server_model_not_listed")
            if not acknowledged[name]:
                raise HTTPException(status_code=403, detail="own_server_acknowledgement_required")
            slot = replace(slot, purpose_consent_revision=final_revision, consent_endpoint_revision=matching.revision)
        consented[name] = slot
    setup = replace(setup, slots=consented or None)
    try:
        validate_own_server_setup(setup)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    usable = [name for name, slot in consented.items() if slot is not None and slot.enabled
        and providers.get(name) == OWN_SERVER_PROVIDER_KIND and slot.purpose_consent_revision == final_revision]
    near_tee = _carry_near_tee_consents(persisted.near_tee, persisted, final_revision)
    switched = {name for name in OWN_SERVER_SLOTS
        if (prior.slot_providers or {}).get(name) != providers.get(name)}
    if near_tee is not None and switched:
        # Switching a slot's provider withdraws its NEAR consent as well.
        near_tee = replace(near_tee, slots={name: (replace(slot, purpose_consent_revision=None)
            if slot is not None and name in switched else slot) for name, slot in (near_tee.slots or {}).items()})
    old_or = retire_openrouter_setup(persisted.openrouter_setup) if openrouter_retired() else persisted.openrouter_setup
    stored = setup if setup != OwnServerSetup() else None
    target = replace(persisted, own_server=stored, near_tee=near_tee,
        near_text=_carry_near_consent(persisted.near_text, persisted, final_revision), openrouter_setup=old_or,
        profiles=_retired_profiles(persisted.profiles), status="ready", error_code=None,
        egress_revision=final_revision, egress_revoked=persisted.egress_revoked and not usable,
        egress_revocation_key=None, updated_at=datetime.now(timezone.utc).isoformat())
    try:
        validate_active_model_fabric_configuration(target)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    previous_key = await vault_repository.get(OWN_SERVER_VAULT_KEY) if raw_key or drop_key else None
    mutated = False
    root = Path(settings.workspace_dir).resolve()
    try:
        with maintenance_accounting_lock(root) as workspace:
            write_model_fabric_configuration(replace(target, egress_revision=revision + 1, egress_revoked=True),
                expected_revision=revision, publication_workspace=workspace)
            try:
                if raw_key:
                    mutated = True
                    await vault_repository.store(OWN_SERVER_VAULT_KEY, raw_key,
                        description="Seraph own model server key (write-only settings input)")
                elif drop_key and previous_key is not None:
                    mutated = True
                    await vault_repository.delete(OWN_SERVER_VAULT_KEY)
                await _ensure_spend_ledger(durable_job_repository, workspace)
                write_model_fabric_configuration(target, expected_revision=revision + 1, publication_workspace=workspace)
            except Exception:
                if mutated:
                    path = root / "model-fabric-settings.json"
                    actual = json.loads(path.read_text()) if path.is_file() else None
                    witness = read_lifecycle_receipt(workspace) or {}
                    active = isinstance(actual, dict) and configuration_digest(actual) == configuration_digest(_configuration_payload(target)) and policy_continuity(workspace, actual)[0]
                    if not active and isinstance(actual, dict) and actual.get("egress_revoked") is True and witness.get("provider_policy", {}).get("state") == "revoked":
                        if previous_key is None:
                            await vault_repository.delete(OWN_SERVER_VAULT_KEY)
                        else:
                            await vault_repository.store(OWN_SERVER_VAULT_KEY, previous_key)
                raise
    except PolicyRevisionConflict as exc:
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed") from exc
    except (RuntimeError, OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="provider_policy_publication_unavailable") from exc
    if base_url is not None and (record is None or record.base_url != base_url):
        try:
            # The saved address now has its checked record; a failure leaves the
            # slot fail-closed (own_server_not_checked) until the next check.
            promote_own_server_candidate(base_url)
        except (OSError, ValueError):
            pass
    return await model_fabric_settings_payload()


async def _put_near_text(body, persisted):
    from src.workspace.accounting_witness import maintenance_accounting_lock, PolicyRevisionConflict, configuration_digest, policy_continuity
    from src.workspace.production import read_lifecycle_receipt
    from src.workflows.job_runtime import durable_job_repository
    revision = persisted.egress_revision
    if body.expected_policy_revision != revision or persisted.status == "degraded":
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
    if {"profiles", "workload_policies"}.intersection(body.model_fields_set):
        raise HTTPException(status_code=422, detail="NEAR owns its fixed dedicated route")
    incoming = body.near_text
    # Sent amounts are dropped (#1284).
    fields = incoming.model_dump(exclude={"api_key", "plaintext_provider_egress_acknowledged",
        "request_cost_bound_microusd", "spend_ceiling_microusd"})
    prior = persisted.near_text
    setup = NearTextSetup(**fields, credential_fingerprint=prior.credential_fingerprint if prior else None)
    raw_key = incoming.api_key.get_secret_value() if incoming.api_key is not None else ""
    if raw_key.strip():
        if len(raw_key) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in raw_key):
            raise HTTPException(status_code=422, detail="NEAR API key contains unsafe characters")
        setup = replace(setup, credential_fingerprint=_fingerprint_secret(raw_key))
    validate_near_text_setup(setup)
    # The lane holds queue bounds only (#1284); a NEAR text save leaves it as is.
    lane = persisted.inference_lane
    final_revision = revision + 2
    setup = _carry_near_consent(setup, persisted, final_revision)
    if setup.enabled and setup.plaintext_egress_consent_revision is None:
        if not incoming.plaintext_provider_egress_acknowledged:
            raise HTTPException(status_code=403, detail="near_text_plaintext_acknowledgement_required")
        setup = replace(setup, plaintext_egress_consent_revision=final_revision)
    old_or = persisted.openrouter_setup
    if old_or is not None and openrouter_retired():
        # ADR-035 route-scoped revoke published with this save.
        old_or = retire_openrouter_setup(old_or)
    elif old_or is not None:
        consents = {slot: final_revision for slot, epoch in (old_or.purpose_consents or {}).items()
            if not persisted.egress_revoked and epoch == revision}
        old_or = replace(old_or, purpose_consents=consents if old_or.routes is not None else old_or.purpose_consents,
            cloud_egress_acknowledged=old_or.cloud_egress_acknowledged and not persisted.egress_revoked)
    target = replace(persisted, near_text=setup, openrouter_setup=old_or, inference_lane=lane,
        near_tee=_carry_near_tee_consents(persisted.near_tee, persisted, final_revision),
        own_server=_carry_own_server_consents(persisted.own_server, persisted, final_revision),
        profiles=_retired_profiles(persisted.profiles), status="ready", error_code=None,
        egress_revision=final_revision, egress_revoked=persisted.egress_revoked and not setup.enabled,
        egress_revocation_key=None, updated_at=datetime.now(timezone.utc).isoformat())
    validate_active_model_fabric_configuration(target)
    previous_key = await vault_repository.get("near_text_api_key") if raw_key.strip() else None
    mutated = False
    root = Path(settings.workspace_dir).resolve()
    try:
        with maintenance_accounting_lock(root) as workspace:
            write_model_fabric_configuration(replace(target, egress_revision=revision + 1, egress_revoked=True),
                expected_revision=revision, publication_workspace=workspace)
            try:
                if raw_key.strip():
                    mutated = True
                    await vault_repository.store("near_text_api_key", raw_key, description="Seraph NEAR key (write-only settings input)")
                await _ensure_spend_ledger(durable_job_repository, workspace)
                write_model_fabric_configuration(target, expected_revision=revision + 1, publication_workspace=workspace)
            except Exception:
                if mutated:
                    path = root / "model-fabric-settings.json"
                    actual = json.loads(path.read_text()) if path.is_file() else None
                    witness = read_lifecycle_receipt(workspace) or {}
                    active = isinstance(actual, dict) and configuration_digest(actual) == configuration_digest(_configuration_payload(target)) and policy_continuity(workspace, actual)[0]
                    if not active and isinstance(actual, dict) and actual.get("egress_revoked") is True and witness.get("provider_policy", {}).get("state") == "revoked":
                        if previous_key is None:
                            await vault_repository.delete("near_text_api_key")
                        else:
                            await vault_repository.store("near_text_api_key", previous_key)
                raise
    except PolicyRevisionConflict as exc:
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed") from exc
    except (RuntimeError, OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="provider_policy_publication_unavailable") from exc
    return await model_fabric_settings_payload()


def _retired_profiles(profiles):
    """Disable stored OpenRouter profiles with the route-scoped revoke."""
    if not openrouter_retired():
        return profiles
    return tuple(replace(profile, enabled=False) if profile.provider_kind == OPENROUTER_PROVIDER_KIND else profile
        for profile in profiles)


async def _put_inference_lane(body, persisted):
    """Publish the provider-neutral lane: witnessed revoke→ledger→activate.

    The lane holds queue and concurrency bounds only (ADR-037); any sent
    amount is dropped. Copies nothing from a request into OpenRouter; the same
    save publishes the ADR-035 route-scoped revoke of stored OpenRouter
    routes. The spend ledger is only ensured, never reset. Global egress
    revocation is neither set nor cleared.
    """
    from src.workspace.accounting_witness import maintenance_accounting_lock, PolicyRevisionConflict
    from src.workflows.job_runtime import durable_job_repository
    revision = persisted.egress_revision
    if body.expected_policy_revision != revision or persisted.status == "degraded":
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
    lane_fields = body.inference_lane.model_dump(
        exclude={"spend_ceiling_microusd", "request_reserve_review_microusd"}
    )
    if isinstance(lane_fields.get("concurrency_mode"), LaneConcurrencyMode):
        lane_fields["concurrency_mode"] = lane_fields["concurrency_mode"].value
    lane = InferenceLaneConfig(**lane_fields)
    try:
        validate_inference_lane(lane)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    final_revision = revision + 2
    near = persisted.near_text
    if near is not None:
        near = _carry_near_consent(near, persisted, final_revision)
    old_or = retire_openrouter_setup(persisted.openrouter_setup) if openrouter_retired() else persisted.openrouter_setup
    target = replace(persisted, inference_lane=lane, near_text=near, openrouter_setup=old_or,
        near_tee=_carry_near_tee_consents(persisted.near_tee, persisted, final_revision),
        own_server=_carry_own_server_consents(persisted.own_server, persisted, final_revision),
        profiles=_retired_profiles(persisted.profiles), status="ready", error_code=None,
        egress_revision=final_revision, egress_revoked=persisted.egress_revoked,
        egress_revocation_key=None, updated_at=datetime.now(timezone.utc).isoformat())
    try:
        validate_active_model_fabric_configuration(target)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    root = Path(settings.workspace_dir).resolve()
    try:
        with maintenance_accounting_lock(root) as workspace:
            write_model_fabric_configuration(replace(target, egress_revision=revision + 1, egress_revoked=True),
                expected_revision=revision, publication_workspace=workspace)
            await _ensure_spend_ledger(durable_job_repository, workspace)
            write_model_fabric_configuration(target, expected_revision=revision + 1, publication_workspace=workspace)
    except PolicyRevisionConflict as exc:
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed") from exc
    except (RuntimeError, OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=getattr(exc, "code", "provider_policy_publication_unavailable")) from exc
    return await model_fabric_settings_payload()


def _apply_openrouter_retirement(status_payload):
    """Project retained OpenRouter state as retired (ADR-035) for operators."""
    if status_payload is None or not openrouter_retired():
        return status_payload
    status_payload.update(status="retired", error_code=OPENROUTER_RETIRED_REASON,
        retired=True, retirement_label=OPENROUTER_RETIRED_LABEL, provider_calls="none_retired",
        settlement_available=True)
    for slot, state in status_payload.get("slot_statuses", {}).items():
        state.update(status="retired", error_code=OPENROUTER_RETIRED_REASON)
        route = status_payload.get("routes", {}).get(slot)
        if route is not None:
            route.update(state)
    return status_payload


def _inference_lane_status(configured):
    """The lane's queue and concurrency bounds (#1284: no amount is shown)."""
    try:
        lane = effective_inference_lane(configured)
    except ValueError:
        return {"status": "blocked", "reason_code": "inference_lane_unreadable"}
    if lane is None:
        return None
    payload: dict[str, object] = {
        "schema_version": lane.schema_version,
        "max_queued": lane.max_queued,
        "max_inflight": lane.max_inflight,
        "max_outstanding_per_owner": lane.max_outstanding_per_owner,
        "max_retries": lane.max_retries,
    }
    if lane.interactive_reserve is not None:
        payload["interactive_reserve"] = lane.interactive_reserve
    if lane.concurrency_mode is not None:
        payload["concurrency_mode"] = (
            lane.concurrency_mode.value
            if isinstance(lane.concurrency_mode, LaneConcurrencyMode)
            else lane.concurrency_mode
        )
    return payload


def _provider_retirement_status():
    from src.model_fabric.configuration import openrouter_route_revoke_status
    return {"openrouter": {"state": "retired" if openrouter_retired() else "active",
        "reason_code": OPENROUTER_RETIRED_REASON if openrouter_retired() else None,
        "decision": "ADR-035", "label": OPENROUTER_RETIRED_LABEL if openrouter_retired() else None,
        "new_requests_allowed": not openrouter_retired(), "settlement_available": True,
        "route_revoke": openrouter_route_revoke_status()}}


@router.get("/settings/model-fabric")
async def get_model_fabric_settings():
    return await model_fabric_settings_payload()


@router.put("/settings/model-fabric")
async def put_model_fabric_settings(body: ModelFabricConfigurationRequest, request: Request):
    from src.model_fabric.effective_policy import configuration_mutation_lock
    async with configuration_mutation_lock:
        return await _put_model_fabric_settings_locked(body, request)


async def _put_model_fabric_settings_locked(body: ModelFabricConfigurationRequest, request: Request):
    if not _is_local_request(request):
        raise HTTPException(
            status_code=403,
            detail="Model-fabric settings require a loopback request or an authenticated operator on the configured host/origin boundary",
        )
    credential_mutated = False
    if "audio_metadata_access" in body.model_fields_set:
        # #1179 retired voice input and its audio documentation selection.
        raise HTTPException(status_code=409, detail={"code": "audio_route_retired"})
    previous_vault_value: str | None = None
    previous_process_value = str(settings.openrouter_api_key or "")
    try:
        setup_input = body.openrouter_setup or body.openrouter
        persisted = read_model_fabric_configuration()
        if body.inference_lane is not None:
            return await _put_inference_lane(body, persisted)
        if body.near_text is not None:
            return await _put_near_text(body, persisted)
        if body.near_tee is not None:
            return await _put_near_tee(body, persisted, request)
        if body.own_server is not None:
            return await _put_own_server(body, persisted)
        if openrouter_retired() and (setup_input is not None or any(
                item.provider_kind == OPENROUTER_PROVIDER_KIND for item in body.profiles)):
            # ADR-035: no save may activate OpenRouter. Retained state stays
            # readable; settlement uses the accounting endpoints.
            raise HTTPException(status_code=409, detail={"code": OPENROUTER_RETIRED_REASON,
                "message": OPENROUTER_RETIRED_LABEL})
        if setup_input is None and (persisted.near_text is not None or persisted.near_tee is not None
                or persisted.own_server is not None):
            if {"profiles", "workload_policies"}.intersection(body.model_fields_set):
                raise HTTPException(status_code=422, detail="provider setups own their fixed routes")
            # An omitted optional setup is preservation, never deletion/regrant.
            return await model_fabric_settings_payload()
        existing = persisted.openrouter_setup
        if setup_input is not None and (setup_input.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION} or persisted.near_text is not None):
            if existing is not None and (existing.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION and setup_input.schema_version != OPENROUTER_SETUP_V3_SCHEMA_VERSION or existing.schema_version == OPENROUTER_SETUP_V2_SCHEMA_VERSION and setup_input.schema_version == OPENROUTER_SETUP_SCHEMA_VERSION):
                raise HTTPException(status_code=409, detail="setup_schema_upgrade_required")
            return await _put_openrouter_v2(body, setup_input, persisted)
        if existing is not None and existing.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
            raise HTTPException(status_code=409, detail="setup_schema_upgrade_required")
        if persisted.egress_revoked and body.expected_policy_revision != persisted.egress_revision:
            raise HTTPException(status_code=409, detail="Explicit current policy revision is required to re-grant egress")
        if setup_input is not None:
            # Build and validate the complete profile before writing a new
            # credential. An invalid policy must never leave a usable secret
            # behind in the vault.
            setup = _openrouter_setup_from_input(setup_input, existing=existing)
            configuration = _setup_configuration(
                setup,
                profiles=body.profiles,
                policies=body.workload_policies,
            )
            validate_active_model_fabric_configuration(configuration)
            raw_key = (
                setup_input.api_key.get_secret_value()
                if setup_input.api_key is not None
                else ""
            )
            if raw_key.strip():
                previous_vault_value = await _snapshot_setup_credential()
            stored_setup = await _store_setup_credential(setup, setup_input.api_key)
            credential_mutated = bool(raw_key.strip())
            if stored_setup != setup:
                setup = stored_setup
                configuration = _setup_configuration(
                    setup,
                    profiles=body.profiles,
                    policies=body.workload_policies,
                )
                validate_active_model_fabric_configuration(configuration)
        else:
            if existing is not None:
                raise ValueError(
                    "persisted OpenRouter setup must be included; refusing destructive replacement"
                )
            if persisted.status == "degraded":
                raise ValueError(
                    "persisted model-fabric settings are unreadable; refusing destructive replacement"
                )
            configuration = ModelFabricConfiguration(
                profiles=tuple(ProviderProfile(**item.model_dump()) for item in body.profiles),
                workload_policies=tuple(WorkloadPolicy(**item.model_dump()) for item in body.workload_policies),
                status="ready",
            )
        validate_active_model_fabric_configuration(configuration)
        configuration = replace(configuration, egress_revision=persisted.egress_revision + 1,
            egress_revoked=False, egress_revocation_key=None)
        if configuration.openrouter_setup is not None:
            from src.workflows.job_runtime import durable_job_repository
            await durable_job_repository.ensure_inference_ledger()
        write_model_fabric_configuration(configuration)
    except Exception as exc:
        if credential_mutated:
            try:
                await _restore_setup_credential(previous_vault_value, previous_process_value)
            except RuntimeError as rollback_error:
                raise rollback_error
        from src.workflows.inference_accounting import InferenceAccountingError
        if isinstance(exc, InferenceAccountingError):
            raise HTTPException(status_code=503, detail=exc.code) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if isinstance(exc, RuntimeError):
            raise HTTPException(status_code=503, detail="Model-fabric credential persistence failed") from exc
        if isinstance(exc, OSError):
            raise HTTPException(status_code=503, detail="Model-fabric settings persistence failed") from exc
        raise
    return await model_fabric_settings_payload()


async def _ensure_spend_ledger(repository, workspace) -> None:
    """Create or verify the spend ledger inside a settings save (ADR-037).

    It holds no amount. The readback only proves the witness the save just
    persisted is the one the snapshot verifies; no figure is compared.
    """
    configured = await repository.ensure_inference_ledger(continuity_workspace=workspace)
    accounting = await repository.inference_accounting_snapshot(continuity_workspace=workspace)
    if (accounting.get("status") != "ready"
            or any(accounting.get(field) != configured.get(field) for field in ("deployment_id", "revision", "ledger_digest"))):
        raise RuntimeError("accounting_continuity_unavailable")


async def _put_openrouter_v2(body, setup_input, persisted):
    """Witnessed revoke→credential/accounting→activate, never cross-store atomic."""
    from src.workspace.accounting_witness import maintenance_accounting_lock, PolicyRevisionConflict, policy_continuity
    from src.workspace.production import read_lifecycle_receipt
    from src.workflows.job_runtime import durable_job_repository
    from src.workflows.inference_accounting import InferenceAccountingError

    revision = persisted.egress_revision
    if body.expected_policy_revision != revision:
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
    if persisted.status == "degraded":
        raise HTTPException(status_code=409, detail="provider_policy_reconciliation_required")
    existing = persisted.openrouter_setup
    prior = (migrate_openrouter_setup_to_v3 if setup_input.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION else migrate_openrouter_setup_v1_to_v2)(existing, egress_revision=revision,
        allow_unconsented=persisted.near_text is not None or persisted.inference_lane is not None) if existing and setup_input.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION} else existing
    setup = _openrouter_setup_from_input(setup_input, existing=prior)
    raw_key = setup_input.api_key.get_secret_value() if setup_input.api_key is not None else ""
    if raw_key.strip() and (len(raw_key) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in raw_key)):
        raise ValueError("OpenRouter API key contains unsafe characters")
    if raw_key.strip():
        setup = replace(setup, credential_ref=OPENROUTER_VAULT_CREDENTIAL_REF,
            credential_fingerprint=_fingerprint_secret(raw_key))
    final_revision = revision + 2
    consents = {}
    for slot in (("vision", "embedding", "audio") if setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION else ("vision", "embedding")):
        route = (setup.routes or {}).get(slot)
        if route is None or not route.enabled:
            continue
        previous_route = (prior.routes or {}).get(slot) if prior else None
        preserved = prior is not None and not persisted.egress_revoked and route == previous_route and (prior.purpose_consents or {}).get(slot) == revision
        if not preserved and not getattr(setup_input, f"{slot}_egress_acknowledged"):
            raise HTTPException(status_code=403, detail=f"{slot}_egress_acknowledgement_required")
        consents[slot] = final_revision
    setup = replace(setup, purpose_consents=consents)
    target = _setup_configuration(setup, profiles=body.profiles, policies=body.workload_policies,
        existing_profiles=persisted.profiles)
    snapshot = persisted.v1_rollback_snapshot
    if existing is not None and existing.schema_version == OPENROUTER_SETUP_SCHEMA_VERSION:
        snapshot = _configuration_payload(persisted)
    target = replace(target, egress_revision=final_revision, egress_revoked=False,
        updated_at=datetime.now(timezone.utc).isoformat(),
        v1_rollback_snapshot=snapshot)
    if persisted.near_text is not None:
        target = replace(target, near_text=_carry_near_consent(persisted.near_text, persisted, final_revision))
    validate_active_model_fabric_configuration(target)
    previous_process_value = str(settings.openrouter_api_key or "")
    previous_vault_value = await _snapshot_setup_credential() if raw_key.strip() else None
    credential_mutated = False
    root = Path(settings.workspace_dir).resolve()
    try:
        with maintenance_accounting_lock(root) as workspace:
            revoked = replace(target, egress_revision=revision + 1, egress_revoked=True)
            write_model_fabric_configuration(revoked, expected_revision=revision, publication_workspace=workspace)
            try:
                if raw_key.strip():
                    # Mark before the await: a failing vault write may already have committed.
                    credential_mutated = True
                    stored = await _store_setup_credential(setup, setup_input.api_key)
                    if stored != setup:
                        raise RuntimeError("credential target changed")
                await _ensure_spend_ledger(durable_job_repository, workspace)
                write_model_fabric_configuration(target, expected_revision=revision + 1, publication_workspace=workspace)
            except Exception:
                if credential_mutated:
                    # Publication can raise after replacing either the witness or file.
                    # Re-read both before deciding whether restoring the old key is safe.
                    path = root / "model-fabric-settings.json"
                    actual = json.loads(path.read_text()) if path.is_file() else None
                    witness = read_lifecycle_receipt(workspace) or {}
                    from src.workspace.accounting_witness import configuration_digest
                    exact_active = isinstance(actual, dict) and configuration_digest(actual) == configuration_digest(_configuration_payload(target)) and policy_continuity(workspace, actual)[0]
                    if not exact_active:
                        witnessed_revoked = witness.get("provider_policy", {}).get("state") == "revoked"
                        if isinstance(actual, dict) and actual.get("egress_revoked") is True and witnessed_revoked:
                            await _restore_setup_credential(previous_vault_value, previous_process_value)
                raise
    except PolicyRevisionConflict as exc:
        raise HTTPException(status_code=409, detail="provider_policy_revision_changed") from exc
    except RuntimeError as exc:
        if "busy" in str(exc):
            raise HTTPException(status_code=409, detail="provider_policy_revision_changed") from exc
        raise HTTPException(status_code=503, detail=getattr(exc, "code", "provider_policy_publication_unavailable")) from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="provider_policy_publication_unavailable") from exc
    return await model_fabric_settings_payload()


class InferenceSettlementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: str = Field(min_length=1, max_length=256)
    job_id: str = Field(min_length=1, max_length=256)
    expected_revision: int = Field(ge=1, strict=True)
    actual_cost_microusd: int = Field(ge=0, le=1_000_000_000, strict=True)
    evidence_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=128)


@router.get("/settings/model-fabric/accounting")
async def get_inference_accounting(job_id: str | None = Query(default=None, min_length=1, max_length=256)):
    from src.workflows.job_runtime import durable_job_repository
    return await durable_job_repository.inference_accounting_snapshot(job_id=job_id)


@router.post("/settings/model-fabric/accounting/settle")
async def settle_inference_accounting(body: InferenceSettlementInput, request: Request):
    from src.auth.service import authenticate_principal
    from src.workflows.job_runtime import durable_job_repository
    from src.workflows.inference_accounting import InferenceAccountingError
    principal = getattr(getattr(request.state, "operator", None), "principal", None) or get_current_trust_principal()
    if principal is None or not _is_local_request(request):
        raise HTTPException(status_code=403, detail="Authenticated deployment accounting owner required")
    await authenticate_principal(principal.principal_id)
    try:
        row = await durable_job_repository.settle_inference_cost(**body.model_dump(),
            operator_id=principal.principal_id, reason="explicit_operator_account_settlement")
    except InferenceAccountingError as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    result = {"status": row["state"], "operation": row, "memory_status": "no_learning",
        "authority_scope": "deployment_accounting", "job_authority_changed": False}
    return result


@router.post("/settings/model-fabric/near-tee/catalog-check")
async def run_near_tee_catalog_check(body: NearTeeCatalogCheckInput, request: Request):
    """Explicit operator action: read the NEAR catalog record of each enabled
    slot model (no inference, no operator content) and store content-safe
    receipts bound to the slot's complete profile hash."""
    from src.auth.service import authenticate_principal
    from src.model_fabric.effective_policy import configuration_mutation_lock
    from src.model_fabric.near_tee_catalog import read_catalog_receipts, run_catalog_check, write_catalog_receipts
    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="NEAR TEE catalog check requires a loopback request or an authenticated operator")
    principal = getattr(getattr(request.state, "operator", None), "principal", None) or get_current_trust_principal()
    if principal is None or not principal.authenticated:
        raise HTTPException(status_code=403, detail="authenticated operator required")
    await authenticate_principal(principal.principal_id)
    async with configuration_mutation_lock:
        configured = read_model_fabric_configuration()
        if configured.status != "ready" or body.expected_policy_revision != configured.egress_revision:
            raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
        if configured.near_tee is None or not any(slot is not None and slot.enabled
                for slot in (configured.near_tee.slots or {}).values()):
            raise HTTPException(status_code=409, detail="near_tee_slot_unconfigured")
        receipts = await run_catalog_check(configured)
        current = read_model_fabric_configuration()
        if current.egress_revision != configured.egress_revision:
            raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
        stored = read_catalog_receipts()
        stored.update(receipts)
        try:
            write_catalog_receipts(stored)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="near_tee_catalog_receipt_unavailable") from exc
    payload = await model_fabric_settings_payload()
    payload["catalog_check"] = {slot: _catalog_receipt_summary(item) for slot, item in receipts.items()}
    return payload


_OWN_SERVER_CHECK_TIMEOUT_SECONDS = 30.0


@router.post("/settings/model-fabric/own-server/check")
async def run_own_server_check(body: OwnServerCheckInput, request: Request):
    """"Check server" (ADR-040): validate the address, resolve it, judge every
    address, then read ``GET <base>/models`` over the pinned client (no
    inference, no operator content). Stores the endpoint record and the
    bounded model list. The endpoint revision changes only when the base URL
    or the address set changes. A failed check stores nothing and leaves an
    earlier list in place. Bound to the configuration revision like the NEAR
    catalog check."""
    from src.auth.service import authenticate_principal
    from src.model_fabric.configuration import (OwnServerEndpoint, capture_own_server_credential,
        own_server_last_revision, read_own_server_candidate, read_own_server_endpoint, write_own_server_endpoint)
    from src.model_fabric.effective_policy import configuration_mutation_lock
    from src.model_fabric.own_server import check_own_server_with_metadata
    from src.model_fabric.own_server_endpoint import OwnServerError, parse_base_url
    from src.model_fabric.retirement import own_server_reason_label
    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="Checking your own server requires a loopback request or an authenticated operator")
    principal = getattr(getattr(request.state, "operator", None), "principal", None) or get_current_trust_principal()
    if principal is None or not principal.authenticated:
        raise HTTPException(status_code=403, detail="authenticated operator required")
    await authenticate_principal(principal.principal_id)
    typed_key = _own_server_key_input(body.api_key)
    async with configuration_mutation_lock:
        configured = read_model_fabric_configuration()
        if configured.status == "degraded" or body.expected_policy_revision != configured.egress_revision:
            raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
        setup = configured.own_server
        raw_url = body.base_url if body.base_url is not None else (setup.base_url if setup is not None else None)
        if raw_url is None:
            raise HTTPException(status_code=409, detail="own_server_base_url_required")
        try:
            base = parse_base_url(raw_url)
        except OwnServerError as exc:
            raise HTTPException(status_code=422, detail=exc.code) from None
        key = typed_key or None
        if key is None and setup is not None and setup.base_url == base.base_url and setup.credential_fingerprint:
            # The stored key goes only to the saved address.
            try:
                key = await capture_own_server_credential(expected_revision=configured.egress_revision,
                    expected_fingerprint=setup.credential_fingerprint)
            except PermissionError as exc:
                raise HTTPException(status_code=409, detail=str(exc) or "own_server_credential_unavailable") from None
        started = time.monotonic()
        try:
            base, addresses, models, dropped, model_metadata = await check_own_server_with_metadata(
                base.base_url, key=key, timeout=_OWN_SERVER_CHECK_TIMEOUT_SECONDS,
            )
        except OwnServerError as exc:
            status = 422 if exc.code.startswith(("own_server_address", "own_server_url")) else 502
            raise HTTPException(status_code=status, detail={"code": exc.code,
                "message": own_server_reason_label(exc.code, host=base.host,
                    default="Seraph could not check {server}.")}) from None
        latency_ms = max(int((time.monotonic() - started) * 1000), 0)
        current = read_model_fabric_configuration()
        if current.status == "degraded" or current.egress_revision != configured.egress_revision:
            raise HTTPException(status_code=409, detail="provider_policy_revision_changed")
        # A check of an address other than the saved one is a candidate: it
        # never replaces the record a working saved slot uses; the save
        # promotes it (ADR-040).
        saved_url = setup.base_url if setup is not None else None
        candidate = saved_url is not None and saved_url != base.base_url
        prior = next((item for item in (read_own_server_endpoint(), read_own_server_candidate())
            if item is not None and item.base_url == base.base_url), None)
        # Every check advances the revision floor, saved or not, so a
        # revision is never handed out twice.
        last = max(own_server_last_revision(), setup.endpoint_revision_floor if setup is not None else 0) + 1
        same = prior is not None and prior.addresses == addresses
        endpoint_revision = prior.revision if same else last
        record = OwnServerEndpoint(base_url=base.base_url, scheme=base.scheme, host=base.host, port=base.port,
            path=base.path, addresses=addresses, checked_at=datetime.now(timezone.utc).isoformat(),
            revision=endpoint_revision, models=models, models_dropped=dropped, last_revision=last,
            model_metadata=model_metadata or None)
        try:
            write_own_server_endpoint(record, candidate=candidate)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=503, detail="own_server_endpoint_record_unavailable") from exc
    payload = await model_fabric_settings_payload()
    payload["own_server_check"] = {"outcome": "passed", "base_url": base.base_url,
        "endpoint_revision": endpoint_revision, "revision_changed": not same, "models": list(models),
        "saved": not candidate,
        "models_dropped": dropped, "latency_ms": latency_ms, "label": _own_server_label(base.base_url),
        "model_metadata": model_metadata}
    return payload


def _own_server_label(base_url: str | None, slot: str = "text") -> str | None:
    from src.model_fabric.configuration import own_server_label
    return own_server_label(base_url, slot)


def _own_server_structured_mode(profile) -> str:
    """The mode screenshots use for ``profile``: json_schema only while the
    stored passing check is bound to this exact profile (ADR-040)."""
    from src.model_fabric.configuration import own_server_vision_structured, read_model_fabric_configuration
    try:
        entry = own_server_vision_structured(read_model_fabric_configuration())
    except Exception:
        return "prompt_json"
    bound = entry is not None and entry.get("profile_hash") == profile.contract_hash and entry.get("model") == profile.model
    return "json_schema" if bound else "prompt_json"


async def _own_server_setup_status(configured, *, read_key: bool = True) -> dict[str, object]:
    """Plain-language own-server status (ADR-040). Never says private,
    local-only, TEE or verified: the label says where the data goes and how."""
    from src.model_fabric.configuration import (OWN_SERVER_SLOTS, OWN_SERVER_VAULT_KEY, own_server_embedding_test,
        own_server_endpoint_for, own_server_route_block_reason, own_server_slot_block_reason,
        own_server_vision_structured, read_own_server_endpoint, slot_provider)
    from src.model_fabric.retirement import own_server_reason_label
    setup = configured.own_server
    record = read_own_server_endpoint()
    providers = {name: slot_provider(configured, name) for name in OWN_SERVER_SLOTS}
    if setup is None:
        return {"status": "not_configured", "base_url": None, "label": None, "key_present": False,
            "credential_fingerprint": None, "slot_providers": providers, "slots": {}, "endpoint": None,
            "check_endpoint": "/api/settings/model-fabric/own-server/check"}
    key_present = False
    if setup.credential_fingerprint is not None and not read_key:
        # Runtime status: no vault read per call; the fingerprint stands in.
        key_present = None
    elif setup.credential_fingerprint is not None:
        try:
            key = await vault_repository.get(OWN_SERVER_VAULT_KEY)
            key_present = isinstance(key, str) and bool(key) and _fingerprint_secret(key) == setup.credential_fingerprint
        except Exception:
            key_present = False
    matching = own_server_endpoint_for(configured, record)
    slots = {}
    for name, slot in sorted((setup.slots or {}).items()):
        if slot is None:
            continue
        selected_here = providers[name] == "own_server"
        slot_reason = own_server_slot_block_reason(configured, name, record) if selected_here else None
        reason = own_server_route_block_reason(configured, name, record) if selected_here else None
        shown = {key: value for key, value in slot.__dict__.items()
            if key not in {"purpose_consent_revision", "consent_endpoint_revision"}}
        test = own_server_embedding_test(configured, record) if name == "embedding" else None
        structured = own_server_vision_structured(configured, record) if name == "vision" else None
        slots[name] = {**shown, "provider": providers[name], "profile_id": f"own_server.{name}",
            "status": ("not_selected" if not selected_here else "ready" if reason is None else "blocked"),
            "reason_code": reason, "reason_label": own_server_reason_label(reason, base_url=setup.base_url) if reason else None,
            # Consent is a slot gate; the embedding Test is a separate one-time gate.
            "consent_current": selected_here and slot_reason is None,
            "label": _own_server_label(setup.base_url, name),
            "test": None if test is None else {"dimension": test.get("dimension"), "checked_at": test.get("checked_at"),
                "response_model": test.get("response_model")},
            "test_required": name == "embedding" and test is None,
            "structured_output": None if name != "vision" else {
                "mode": "json_schema" if structured is not None else "prompt_json",
                "checked_at": structured.get("checked_at") if structured is not None else None}}
    ready = any(item["status"] == "ready" for item in slots.values())
    selected = [name for name, provider in providers.items() if provider == "own_server"]
    reason = next((slots[name]["reason_code"] for name in selected if name in slots and slots[name]["reason_code"]),
        None) or next((own_server_slot_block_reason(configured, name, record) for name in selected
            if name not in slots), None)
    from src.model_fabric.own_server_endpoint import parse_base_url
    base = parse_base_url(setup.base_url) if setup.base_url is not None else None
    embedding_index = None
    if providers.get("embedding") == "own_server":
        try:
            from src.memory.near_embedding_reindex import reindex_status
            embedding_index = await reindex_status()
        except Exception:
            embedding_index = {"provider": "own_server", "recall_mode": "lexical",
                "slot_reason_code": "own_server_embedding_index_unavailable", "destination": None}
    return {"embedding_index": embedding_index,
        "status": "ready" if ready else "blocked" if selected else "configured",
        "reason_code": None if ready else reason,
        "reason_label": (None if ready or reason is None
            else own_server_reason_label(reason, base_url=setup.base_url)),
        "base_url": setup.base_url, "host": base.host if base else None, "scheme": base.scheme if base else None,
        "label": _own_server_label(setup.base_url),
        "key_present": key_present, "credential_fingerprint": setup.credential_fingerprint,
        "slot_providers": providers, "slots": slots,
        "endpoint": None if matching is None else {"revision": matching.revision, "checked_at": matching.checked_at,
            "addresses": list(matching.addresses), "models": list(matching.models),
            "models_dropped": matching.models_dropped, "address_changed": matching.address_changed,
            "model_metadata": matching.model_metadata or {}},
        "cost_label": "No charge — this is your own server.",
        "check_endpoint": "/api/settings/model-fabric/own-server/check"}


async def _reindex_principal(request: Request):
    from src.auth.service import authenticate_principal
    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="Memory re-index requires a loopback request or an authenticated operator")
    principal = getattr(getattr(request.state, "operator", None), "principal", None) or get_current_trust_principal()
    if principal is None or not principal.authenticated:
        raise HTTPException(status_code=403, detail="authenticated operator required")
    if AuthorityGrant.MODEL_INFERENCE not in principal.grants or not principal.session_id:
        raise HTTPException(status_code=403, detail="Principal lacks model-inference authority")
    await authenticate_principal(principal.principal_id)
    return principal


@router.get("/settings/model-fabric/near-tee/embedding-reindex")
async def near_tee_embedding_reindex_status():
    """Local-only re-index and recall-mode projection; never contacts NEAR."""
    from src.memory.near_embedding_reindex import reindex_status
    return await reindex_status()


@router.post("/settings/model-fabric/near-tee/embedding-reindex")
async def start_near_tee_embedding_reindex(request: Request):
    """Explicit operator action: one finite, budgeted re-index run of canonical
    memory into the NEAR TEE embedding namespace (memory text egresses to NEAR
    in plaintext; consent is required per run)."""
    from pydantic import ValidationError
    from src.memory.near_embedding_reindex import ReindexRefused, ReindexStartRequest, start_reindex
    from src.model_fabric.effective_policy import configuration_mutation_lock
    try:
        body = ReindexStartRequest.model_validate(await request.json())
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="invalid re-index request") from exc
    principal = await _reindex_principal(request)
    async with configuration_mutation_lock:
        try:
            return await start_reindex(principal, body)
        except ReindexRefused as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code) from None


@router.post("/settings/model-fabric/near-tee/embedding-reindex/cancel")
async def cancel_near_tee_embedding_reindex(request: Request):
    from pydantic import ValidationError
    from src.memory.near_embedding_reindex import ReindexCancelRequest, ReindexRefused, cancel_reindex
    try:
        body = ReindexCancelRequest.model_validate(await request.json())
    except (ValidationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="invalid re-index cancel request") from exc
    await _reindex_principal(request)
    try:
        return await cancel_reindex(body)
    except ReindexRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from None


def _catalog_receipt_summary(receipt):
    if not isinstance(receipt, dict):
        return None
    # No expiry (#1178): ``basis`` names what produced the receipt and
    # ``refresh_hours`` is the background cadence hint.
    keys = ("slot", "model_id", "profile_hash", "checked_at_iso", "basis", "refresh_hours", "outcome",
        "reason_code", "provider_type", "attestation_supported", "verifiable", "is_ready", "readiness_basis",
        "input_modalities",
        "output_modalities", "features", "structured_outputs", "input_price_usd_per_million",
        "output_price_usd_per_million", "image_price_usd",
        "context_length", "max_output_tokens", "catalog_embedding_dimension", "required_cost_microusd", "response_sha256",
        "tee_hosted_per_catalog", "tee_verified", "e2ee")
    summary = {key: receipt.get(key) for key in keys}
    # Receipts written before #1178 carry neither field.
    summary["basis"] = summary.get("basis") or "setup_check"
    if summary.get("refresh_hours") is None and isinstance(receipt.get("ttl_hours"), int):
        summary["refresh_hours"] = receipt["ttl_hours"]
    return summary


_NEAR_TEE_SCREENSHOT_DISCLOSURE = ("Screenshots are sent to the NEAR gateway in plaintext for analysis. "
    "TEE-hosted per NEAR catalog, not verified by Seraph; no end-to-end encryption.")
# Proofs each slot's dispatch requires, in status order.
_NEAR_TEE_STATUS_PROOFS = {"text": ("health", "latency_ms", "text"),
    "vision": ("health", "latency_ms", "vision", "structured_output"),
    "embedding": ("health", "latency_ms", "embedding")}


def _vision_max_timeout_seconds() -> float:
    from src.observer.screenshot_semantic_analysis import near_tee_vision_max_timeout_seconds
    return near_tee_vision_max_timeout_seconds()


async def _near_tee_setup_status(configured, accounting):
    """Local-only NEAR TEE status; never reads the catalog or calls NEAR."""
    from src.model_fabric.near_tee_catalog import (
        REASONING_RECOMMENDED_MAX_OUTPUT_TOKENS, TEE_LABEL_TEMPLATE, catalog_read_status, catalog_receipt_block_reason,
        catalog_warning, last_confirmed, read_catalog_observations, read_catalog_receipts, receipt_structured_outputs,
    )
    from src.model_fabric.near_tee_vision import current_vision_structured_basis, structured_mode
    setup = configured.near_tee
    allowlists = {slot: sorted(models) for slot, models in NEAR_TEE_SLOT_ALLOWLISTS.items()}
    disclosure = ("TEE-hosted per NEAR catalog, not verified by Seraph; NEAR receives requests in "
        "plaintext; no end-to-end encryption.")
    from src.model_fabric.near_tee import NEAR_TEE_SLOT_CHECK_CAPABILITIES
    from src.model_fabric.near_tee_embeddings import NEAR_TEE_EMBEDDING_CHECK_CAPABILITIES
    base = {"schema_version": "seraph.near.tee.setup.v1", "api_base": "https://cloud-api.near.ai/v1",
        "allowlist": allowlists, "implemented_slots": list(NEAR_TEE_IMPLEMENTED_SLOTS),
        "tee_verified": False, "tcb_status": TcbVerificationStatus.UNVERIFIED.value,
        "amber_disclosure": None, "e2ee": False, "disclosure": disclosure,
        "screenshot_disclosure": _NEAR_TEE_SCREENSHOT_DISCLOSURE,
        "vision_max_timeout_seconds": _vision_max_timeout_seconds(),
        "check_capabilities": {**{slot: sorted(items) for slot, items in NEAR_TEE_SLOT_CHECK_CAPABILITIES.items()},
            "embedding": sorted(NEAR_TEE_EMBEDDING_CHECK_CAPABILITIES)},
        "catalog_check_endpoint": "/api/settings/model-fabric/near-tee/catalog-check",
        "reasoning_recommended_max_output_tokens": REASONING_RECOMMENDED_MAX_OUTPUT_TOKENS}
    if setup is None:
        return {**base, "configured": False, "status": "disabled", "reason_code": None, "key_present": False,
            "credential_fingerprint": None, "slots": {name: None for name in NEAR_TEE_IMPLEMENTED_SLOTS}}
    key_present = False
    key_unavailable = False
    try:
        key = await vault_repository.get(NEAR_TEE_VAULT_KEY)
        key_present = isinstance(key, str) and bool(key) and _fingerprint_secret(key) == setup.credential_fingerprint
    except Exception:
        key_unavailable = True
    try:
        receipts = read_catalog_receipts()
    except Exception:
        receipts = {}
    try:
        observations = read_catalog_observations()
    except Exception:
        observations = {}
    slots = {}
    for name in NEAR_TEE_IMPLEMENTED_SLOTS:
        slot = (setup.slots or {}).get(name)
        if slot is None:
            slots[name] = None
            continue
        profile = near_tee_profile_for_slot(name, slot)
        reason = near_tee_slot_block_reason(configured, name)
        if reason is None and not key_present:
            reason = "near_tee_credential_unavailable" if key_unavailable else "near_tee_credential_required"
        if reason is None:
            reason = _accounting_block_reason(accounting)
        receipt = receipts.get(name)
        catalog_reason = catalog_receipt_block_reason(name, profile, receipts=receipts,
            revision=configured.egress_revision)
        if reason is None and catalog_reason is not None:
            reason = catalog_reason
        proof_reason = None
        if reason is None:
            candidate = candidate_from_profile(profile)
            try:
                for capability in _NEAR_TEE_STATUS_PROOFS[name]:
                    proof = await model_fabric_repository.latest_capability_proof(
                        profile_schema_version=profile.schema_version, profile_contract_hash=profile.contract_hash,
                        profile_id=profile.id, model=profile.model, endpoint=candidate.endpoint,
                        endpoint_class=candidate.endpoint_class, adapter=candidate.adapter, capability=capability)
                    if proof is None or not proof_is_fresh(proof):
                        # NEAR TEE proofs never age out (#1178); only a missing
                        # or rebound proof lands here.
                        expired = proof is not None and proof_aged_out(proof)
                        proof_reason = f"{'proof_expired' if expired else 'proof_missing'}:{capability}"
                        break
                    if name == "vision" and capability == "structured_output":
                        basis = await current_vision_structured_basis(profile,
                            catalog_lists=receipt_structured_outputs("vision", receipts=receipts))
                        if proof.proven_value != structured_mode(basis is not None):
                            proof_reason = "proof_mode_mismatch:structured_output"
                            break
            except Exception:
                proof_reason = "proof_metadata_unavailable"
            reason = proof_reason
        status = ("disabled" if not slot.enabled else "ready" if reason is None
            else "configuration_required" if reason in {"near_tee_credential_required", "near_tee_catalog_receipt_missing"}
            or (reason or "").startswith("proof_missing") else "blocked")
        passed = isinstance(receipt, dict) and receipt.get("outcome") == "passed" and catalog_reason is None
        # #1178: the setup receipt never expires; background reads only
        # update "last confirmed" and raise a non-blocking warning.
        confirmed = last_confirmed(name, profile, receipts=receipts, observations=observations) if passed else None
        warning = catalog_warning(name, profile, receipts=receipts, observations=observations) if passed else None
        # PR3c: chat streaming and agent tool turns each need their own fresh
        # capability check (and tools in the catalog receipt) on this profile.
        # Only the text profile declares streaming and tool use.
        chat_capabilities = {}
        # #1167: structured output is a proof-backed capability. Text callers
        # sending response_format (planner, strategist, consolidation) need a
        # fresh structured_output proof whatever NEAR's catalog lists; the
        # vision slot sends json_schema when the catalog lists the feature or
        # a current json_schema proof established it, otherwise prompt-JSON.
        structured_basis = None
        structured_capability = None
        if catalog_reason is None and name in {"text", "vision"}:
            try:
                from src.model_fabric.near_tee_vision import latest_structured_output_proof
                structured_proof = await latest_structured_output_proof(profile)
            except Exception:
                structured_proof, structured_capability = None, "proof_metadata_unavailable"
            if name == "vision":
                try:
                    structured_basis = await current_vision_structured_basis(profile,
                        catalog_lists=receipt_structured_outputs("vision", receipts=receipts))
                except Exception:
                    structured_basis = None
            elif structured_proof is not None and proof_is_fresh(structured_proof):
                structured_basis, structured_capability = "capability_proof", "ready"
            elif structured_capability is None:
                structured_capability = "proof_missing:structured_output"
        if catalog_reason is None and name == "text":
            from src.model_fabric.near_tee_catalog import catalog_receipt_feature_block_reason
            candidate = candidate_from_profile(profile)
            for capability in ("streaming", "tool_use"):
                if capability == "tool_use" and (feature_reason := catalog_receipt_feature_block_reason(
                        name, "tools", receipts=receipts)):
                    chat_capabilities[capability] = feature_reason
                    continue
                try:
                    proof = await model_fabric_repository.latest_capability_proof(
                        profile_schema_version=profile.schema_version, profile_contract_hash=profile.contract_hash,
                        profile_id=profile.id, model=profile.model, endpoint=candidate.endpoint,
                        endpoint_class=candidate.endpoint_class, adapter=candidate.adapter, capability=capability)
                except Exception:
                    chat_capabilities[capability] = "proof_metadata_unavailable"
                    continue
                chat_capabilities[capability] = ("ready" if proof is not None and proof_is_fresh(proof)
                    else f"proof_missing:{capability}")
        attestation_binding = latest_near_attestation_status_for_slot(
            name,
            profile_hash=profile.contract_hash,
            model=slot.model_id,
            allow_outdated_tcb=slot.allow_outdated_tcb,
        )
        attestation_projection = project_near_attestation_status(
            attestation_binding.recipient if attestation_binding is not None else None,
            allow_outdated_tcb=slot.allow_outdated_tcb,
        )
        slots[name] = {**{key: value for key, value in slot.__dict__.items() if key not in _LEGACY_AMOUNT_KEYS},
            "profile_id": profile.id, "profile_hash": profile.contract_hash,
            "allow_outdated_tcb": attestation_projection["allow_outdated_tcb"],
            "tcb_status": attestation_projection["tcb_status"],
            "tee_verified": attestation_projection["tee_verified"],
            "amber_disclosure": attestation_projection["amber_disclosure"],
            "chat_capabilities": chat_capabilities,
            # "catalog" (vision only), "capability_proof" or None (#1167).
            "structured_output_basis": structured_basis,
            # Text slot: whether response_format callers can dispatch (#1167).
            "structured_output_capability": structured_capability,
            "consent_current": slot.enabled and not configured.egress_revoked
                and slot.purpose_consent_revision == configured.egress_revision,
            "status": status, "reason_code": None if status == "ready" else reason,
            "catalog_receipt": _catalog_receipt_summary(receipt),
            "catalog_receipt_current": catalog_reason is None,
            "tee_hosted_per_catalog": passed,
            "tee_hosting_label": TEE_LABEL_TEMPLATE.format(as_of=confirmed[1] if confirmed
                else receipt.get("checked_at_iso")) if passed else None,
            "catalog_last_confirmed_at": confirmed[1] if confirmed else None,
            "catalog_last_confirmed_basis": confirmed[2] if confirmed else None,
            "catalog_warning": warning,
            "catalog_background_read": catalog_read_status(name, profile, observations=observations) if passed else None,
            "capability_check_timeout_seconds": min(180, int(slot.timeout_seconds) + 16)}
        if name == "embedding":
            from src.model_fabric.configuration import NEAR_TEE_EMBEDDING_EVIDENCE_REQUIRED
            slots[name].update({"check_capabilities": ["embedding", "health", "latency_ms"],
                "evidence_required": near_tee_slot_block_reason(configured, name) == NEAR_TEE_EMBEDDING_EVIDENCE_REQUIRED,
                "catalog_embedding_dimension": (receipt or {}).get("catalog_embedding_dimension") if isinstance(receipt, dict) else None})
        elif name == "vision":
            slots[name]["check_capabilities"] = ["vision", "structured_output", "health", "latency_ms"]
        else:
            slots[name]["check_capabilities"] = ["text", "health", "latency_ms"]
    statuses = [item["status"] for item in slots.values() if item is not None]
    status = ("ready" if "ready" in statuses else "disabled" if not statuses or set(statuses) == {"disabled"}
        else "blocked" if "blocked" in statuses else "configuration_required")
    try:
        from src.memory.near_embedding_reindex import reindex_status
        from src.model_fabric.configuration import OWN_SERVER_PROVIDER_KIND, slot_provider
        embedding_index = (await reindex_status() if slots.get("embedding") is not None
            and slot_provider(configured, "embedding") != OWN_SERVER_PROVIDER_KIND else None)
    except Exception:
        embedding_index = {"recall_mode": "lexical", "slot_reason_code": "near_tee_embedding_index_unavailable"}
    present_slots = [item for item in slots.values() if item is not None]
    enabled_slots = [item for item in present_slots if item.get("enabled") is True]
    any_outdated = any(
        item.get("tcb_status") == TcbVerificationStatus.OUT_OF_DATE.value
        for item in enabled_slots
    )
    verified_slots = [
        item
        for item in enabled_slots
        if item.get("tcb_status") == TcbVerificationStatus.UP_TO_DATE.value
        and item.get("tee_verified") is True
    ]
    if any_outdated:
        overall_tcb_status = TcbVerificationStatus.OUT_OF_DATE.value
        overall_tee_verified = False
        overall_amber_disclosure: str | None = OUTDATED_TCB_AMBER_DISCLOSURE
    elif enabled_slots and len(verified_slots) == len(enabled_slots):
        overall_tcb_status = TcbVerificationStatus.UP_TO_DATE.value
        overall_tee_verified = True
        overall_amber_disclosure = None
    else:
        overall_tcb_status = TcbVerificationStatus.UNVERIFIED.value
        overall_tee_verified = False
        overall_amber_disclosure = None
    return {**base, "configured": True, "status": status, "embedding_index": embedding_index,
        "tcb_status": overall_tcb_status, "tee_verified": overall_tee_verified,
        "amber_disclosure": overall_amber_disclosure,
        "reason_code": next((item["reason_code"] for item in slots.values() if item and item["reason_code"]), None),
        "key_present": key_present, "credential_fingerprint": setup.credential_fingerprint, "slots": slots}


@router.post("/settings/model-fabric/canary")
async def run_model_fabric_canary(body: CapabilityCanaryRequest, request: Request):
    if body.profile_id == "openrouter.audio":
        raise HTTPException(status_code=403, detail="audio_official_endpoint_evidence_required")
    if body.profile_id == "near.text":
        raise HTTPException(status_code=403, detail="near_text_dedicated_native_required")
    if body.profile_id.startswith("openrouter") and openrouter_retired():
        # ADR-035: no capability check may contact retired OpenRouter.
        raise HTTPException(status_code=409, detail={"code": OPENROUTER_RETIRED_REASON,
            "message": OPENROUTER_RETIRED_LABEL})
    if not _is_local_request(request):
        raise HTTPException(
            status_code=403,
            detail="Model-fabric canaries require a loopback request or an authenticated operator on the configured host/origin boundary",
        )
    if body.capability not in _PROBE_CAPABILITIES:
        raise HTTPException(status_code=422, detail="Unsupported model capability")
    principal = getattr(getattr(request.state, "operator", None), "principal", None) or get_current_trust_principal()
    if principal is None:
        raise HTTPException(status_code=401, detail="Authenticated model-inference principal required")
    if AuthorityGrant.MODEL_INFERENCE not in principal.grants:
        raise HTTPException(status_code=403, detail="Principal lacks model-inference authority")
    if not principal.session_id and not principal.job_id:
        raise HTTPException(status_code=403, detail="Model-inference principal requires a bound session or job")
    profile = provider_profiles().get(body.profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Model-fabric profile not found")
    if body.structured_mode is not None and (profile.id != "near_tee.vision"
            or body.capability != ModelCapability.STRUCTURED_OUTPUT.value):
        raise HTTPException(status_code=422, detail="structured_mode_unsupported")
    if profile.provider_kind == OPENROUTER_PROVIDER_KIND and openrouter_retired():
        raise HTTPException(status_code=409, detail={"code": OPENROUTER_RETIRED_REASON,
            "message": OPENROUTER_RETIRED_LABEL})
    configured = read_model_fabric_configuration()
    setup = configured.openrouter_setup
    near_tee_key = None
    own_server_key = None
    vision_structured = None
    check_output_tokens = None
    if profile.provider_kind == "near_tee":
        from src.model_fabric.near_tee import NEAR_TEE_SLOT_CHECK_CAPABILITIES
        from src.model_fabric.near_tee_catalog import catalog_receipt_block_reason
        from src.model_fabric.configuration import capture_near_tee_credential, near_tee_slot_for_profile
        slot_name = near_tee_slot_for_profile(profile.id)
        if slot_name is None:
            raise HTTPException(status_code=403, detail="canary_exact_slot_required")
        from src.model_fabric.near_tee_embeddings import NEAR_TEE_EMBEDDING_CHECK_CAPABILITIES
        allowed_checks = (NEAR_TEE_EMBEDDING_CHECK_CAPABILITIES if slot_name == "embedding"
            else NEAR_TEE_SLOT_CHECK_CAPABILITIES[slot_name])
        if body.capability not in allowed_checks:
            raise HTTPException(status_code=422, detail="near_tee_capability_check_unsupported")
        if reason := near_tee_slot_block_reason(configured, slot_name):
            raise HTTPException(status_code=409, detail=reason)
        if reason := catalog_receipt_block_reason(slot_name, profile, revision=configured.egress_revision):
            raise HTTPException(status_code=409, detail=reason)
        if body.capability == ModelCapability.TOOL_USE.value:
            # Only a model whose catalog supportedFeatures include tools may
            # serve (or be checked for) tool requests.
            from src.model_fabric.near_tee_catalog import catalog_receipt_feature_block_reason
            if reason := catalog_receipt_feature_block_reason(slot_name, "tools"):
                raise HTTPException(status_code=409, detail=reason)
        if slot_name != "embedding":
            from src.model_fabric.near_tee_catalog import check_output_tokens as near_tee_check_output_tokens
            check_output_tokens = near_tee_check_output_tokens(slot_name, profile.max_output_tokens)
        if slot_name == "vision" and body.capability == ModelCapability.STRUCTURED_OUTPUT.value:
            # #1167: the check runs the effective request mode, or json_schema
            # on request so a live proof can establish it when NEAR's catalog
            # omits structured_outputs.
            from src.model_fabric.near_tee_catalog import receipt_structured_outputs
            from src.model_fabric.near_tee_vision import current_vision_structured_basis
            catalog_lists = receipt_structured_outputs("vision")
            if body.structured_mode == "prompt_json" and catalog_lists:
                raise HTTPException(status_code=409, detail="near_tee_vision_structured_mode_conflict")
            if body.structured_mode is not None:
                vision_structured = body.structured_mode == "json_schema"
            else:
                vision_structured = await current_vision_structured_basis(profile,
                    catalog_lists=catalog_lists) is not None
        try:
            near_tee_key = await capture_near_tee_credential(expected_revision=configured.egress_revision,
                expected_fingerprint=configured.near_tee.credential_fingerprint)
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc) or "near_tee_credential_unavailable") from exc
        slot_runtime_path = {"text": "chat_agent", "vision": "screenshot_image_analysis",
            "embedding": "memory_embedding"}[slot_name]
        policy = (near_tee_policy_for_runtime(configured, slot_runtime_path)
            or WorkloadPolicy(runtime_path="capability_probe"))
    elif profile.provider_kind == "own_server":
        # ADR-040 "Test": one fixed request over the pinned own-server client,
        # through the broker and ledger; never the generic canary client.
        from src.model_fabric.configuration import (capture_own_server_credential, own_server_policy_for_runtime,
            own_server_slot_block_reason, own_server_slot_for_profile, own_server_slot_policy)
        from src.model_fabric.own_server import OWN_SERVER_SLOT_TEST_CAPABILITIES
        slot_name = own_server_slot_for_profile(profile.id)
        if slot_name is None:
            raise HTTPException(status_code=403, detail="canary_exact_slot_required")
        if body.capability not in OWN_SERVER_SLOT_TEST_CAPABILITIES[slot_name]:
            raise HTTPException(status_code=422, detail="own_server_capability_check_unsupported")
        if reason := own_server_slot_block_reason(configured, slot_name):
            raise HTTPException(status_code=409, detail=reason)
        try:
            own_server_key = await capture_own_server_credential(expected_revision=configured.egress_revision,
                expected_fingerprint=configured.own_server.credential_fingerprint)
        except PermissionError as exc:
            raise HTTPException(status_code=409, detail=str(exc) or "own_server_credential_unavailable") from exc
        if slot_name == "text":
            policy = (own_server_policy_for_runtime(configured, "chat_agent")
                or WorkloadPolicy(runtime_path="capability_probe"))
        else:
            # The slot's own exact policy: the embedding Test is what clears
            # the embedding slot's one-time Test gate, so it never waits on it.
            policy = own_server_slot_policy("capability_probe", slot_name)
    elif setup is not None and setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
        # This existing proof generator is an explicit target exception, never
        # an ordinary task-class mapping or an unknown-to-text fallback.
        slot = next((slot for slot in OPENROUTER_ROUTE_SLOTS if profile.id == f"openrouter.{slot}"), None)
        if slot is None:
            raise HTTPException(status_code=403, detail="canary_exact_slot_required")
        runtime_path = {"text": "chat_agent", "vision": "screenshot_image_analysis", "embedding": "memory_embedding"}[slot]
        policy = effective_workload_policy(runtime_path)
    else:
        policy = effective_workload_policy("capability_probe")
    try:
        candidate = candidate_from_profile(profile)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Model-fabric profile endpoint is not routable") from exc
    if policy.allowed_profile_ids and profile.id not in policy.allowed_profile_ids:
        raise HTTPException(status_code=403, detail="Capability probe profile is not allowed by operator policy")
    if policy.allowed_provider_kinds and profile.provider_kind not in policy.allowed_provider_kinds:
        raise HTTPException(status_code=403, detail="Capability probe provider is not allowed by operator policy")
    if candidate.endpoint_class.value == "remote" and policy.egress_class is EgressClass.LOCAL_ONLY:
        raise HTTPException(status_code=403, detail="Remote capability probe requires explicit cloud egress policy")
    if policy.egress_class is EgressClass.CLOUD_ALLOWED_REDACTED and (
        not body.redaction_applied
        or _SHA256.fullmatch(body.transformation_digest) is None
    ):
        raise HTTPException(status_code=403, detail="Redacted cloud probe requires exact transformation evidence")
    static_reasons = _static_profile_route_reasons(
        profile,
        candidate,
        capability=body.capability,
        policy=policy,
        timeout_seconds=body.timeout_seconds,
        credential_present=(near_tee_key is not None if profile.provider_kind == "near_tee"
            else (profile.keyless or own_server_key is not None) if profile.provider_kind == "own_server" else None),
    )
    if static_reasons:
        raise HTTPException(status_code=422, detail={"non_routable_reasons": static_reasons})
    if profile.provider_kind == "own_server":
        from src.model_fabric.own_server import own_server_test_body
        payload = own_server_test_body(profile, max_tokens=64, capability=body.capability)
        fixture = {"json": payload, "digest_payload": payload, "output_tokens": payload.get("max_tokens", 1)}
    else:
        fixture = _canary_fixture(profile, body.capability, vision_structured=vision_structured,
            output_tokens=check_output_tokens)
    if not _MANUAL_CANARY_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Another manual model canary is already running")
    try:
        return await _run_model_fabric_canary_locked(body, profile, policy, candidate, principal, fixture,
            near_tee_key=near_tee_key, own_server_key=own_server_key)
    finally:
        _MANUAL_CANARY_LOCK.release()


async def _run_model_fabric_canary_locked(body, profile, policy, candidate, principal, fixture, near_tee_key=None,
                                          own_server_key=None):
    own_server_observed: dict[str, object] = {}

    now = time.time()
    data_digest = canonical_digest(fixture["digest_payload"])
    context = InferenceRequestContext(
        principal=principal,
        session_id=principal.session_id,
        job_id=principal.job_id,
        provenance=(
            TrustProvenance(
                origin=ContentOrigin.SERAPH_CONTROL,
                source_id=_CANARY_VERSION,
                data_digest=data_digest,
                egress_class=policy.egress_class,
            ),
        ),
        data_digest=data_digest,
        egress_class=policy.egress_class,
        transformation_digest=body.transformation_digest,
        request_id=f"canary:{uuid4().hex}",
        runtime_path="capability_probe",
        workload=InferenceWorkload.CAPABILITY_PROBE,
        requirements=InferenceRequirements(
            capabilities=(body.capability,),
            context_tokens=128,
            output_tokens=int(fixture.get("output_tokens", 64)),
            max_cost_microusd=policy.max_cost_microusd,
            max_local_resource_ms=int(body.timeout_seconds * 1000),
            max_latency_ms=int(body.timeout_seconds * 1000),
            task_class=(profile.task_classes or ((profile.task_class,) if profile.task_class else ()))[0],
        ),
        deadline_at=now + body.timeout_seconds,
        allowed_profile_ids=(profile.id,),
        allowed_provider_kinds=(profile.provider_kind,),
        requested_profile_id=profile.id,
        redaction_applied=body.redaction_applied,
    )

    async def transport(candidate, _trust_request, requirements):
        if candidate.profile.provider_kind == "own_server":
            from src.model_fabric.own_server import own_server_capability_check_transport
            return await own_server_capability_check_transport(profile=candidate.profile,
                capability=body.capability, body=fixture["json"], key=own_server_key,
                deadline_at=context.deadline_at, observed=own_server_observed)
        if candidate.profile.provider_kind == "near_tee" and candidate.profile.id == "near_tee.embedding":
            from src.model_fabric.near_tee_embeddings import near_tee_embedding_capability_check_transport
            return await near_tee_embedding_capability_check_transport(profile=candidate.profile,
                capability=body.capability, body=fixture["json"], key=near_tee_key,
                deadline_at=context.deadline_at)
        if candidate.profile.provider_kind == "near_tee":
            from src.model_fabric.near_tee import near_tee_capability_check_transport
            return await near_tee_capability_check_transport(profile=candidate.profile,
                capability=body.capability, body=fixture["json"], key=near_tee_key,
                deadline_at=context.deadline_at)
        return await _execute_canary_transport(
            candidate.profile,
            capability=body.capability,
            timeout_seconds=body.timeout_seconds,
            requirements=requirements,
            fixture=fixture,
        )

    from contextlib import nullcontext
    from src.model_fabric.accounting import bind_precontact_guard
    guard = nullcontext()
    if near_tee_key is not None:
        from src.model_fabric.near_client import near_request_headers
        from src.model_fabric.near_tee import precontact_reason
        check_headers = near_request_headers(key=near_tee_key, no_aliasing=True, json_body=True)
        guard = bind_precontact_guard(lambda: precontact_reason(headers=check_headers,
            deadline_at=context.deadline_at, inference_timeout_seconds=body.timeout_seconds))
    if candidate.profile.provider_kind == "own_server":
        guard = bind_precontact_guard(lambda: _own_server_test_precontact_reason(candidate.profile))
    with guard:
        result = await run_capability_probe(
            context=context,
            candidate=candidate,
            capability=body.capability,
            canary_version=_CANARY_VERSION,
            proof_ttl_seconds=body.proof_ttl_seconds,
            transport=transport,
            now=now,
            admission_broker=get_remote_inference_admission_broker(),
        )
    publish_receipt_persistence(
        runtime_path="capability_probe",
        status=result.route_persistence.status,
        error_code=result.route_persistence.error_code,
        receipt_id=result.route_persistence.receipt_id,
    )
    authorizing = bool(
        result.outcome == "passed"
        and result.route_persistence.persisted
        and result.proof is not None
        and result.proof_persistence is not None
        and result.proof_persistence.persisted
    )
    operator_outcome = result.outcome if authorizing or result.outcome != "passed" else "degraded"
    operator_error = result.error_code
    if result.outcome == "passed" and not authorizing and operator_error is None:
        operator_error = (
            result.route_persistence.error_code
            or (result.proof_persistence.error_code if result.proof_persistence else None)
            or "canary_persistence_incomplete"
        )
    response = {
        "profile_id": profile.id,
        "capability": body.capability,
        "outcome": operator_outcome,
        "error_code": operator_error,
        "proof": _proof_summary(result.proof),
        "receipt_persistence": result.route_persistence.status,
        "proof_persistence": result.proof_persistence.status if result.proof_persistence else "not_persisted",
    }
    if profile.provider_kind == "own_server":
        from src.model_fabric.own_server import record_own_server_test_result
        from src.model_fabric.retirement import own_server_reason_label
        latency = own_server_observed.get("elapsed_ms")
        passed = result.outcome == "passed"
        if passed or own_server_observed.get("schema_mismatch"):
            # ADR-040: a passing Test, or a structured-output answer that did
            # not follow the schema, is kept bound to the exact profile. A
            # failed contact never undoes an earlier pass.
            try:
                record_own_server_test_result(profile, body.capability, passed=passed, observed=own_server_observed)
            except (OSError, ValueError):
                operator_error = operator_error or "own_server_test_record_unavailable"
        dimension = own_server_observed.get("dimension") if passed else None
        message = (f"Your server answered in {latency} ms." if passed and latency is not None
            else own_server_reason_label(operator_error, default="{Server} did not give a usable answer."))
        if dimension is not None:
            message += f" Its vectors have {dimension} numbers."
        if body.capability == "structured_output" and (passed or own_server_observed.get("schema_mismatch")):
            message = ("Your server returned schema-checked JSON; screenshots now ask for it." if passed
                else "Your server did not return schema-checked JSON; screenshots keep using strictly checked "
                    "prompt JSON.")
        response["own_server_test"] = {
            "latency_ms": latency, "response_model": own_server_observed.get("response_model"),
            "cost_label": "No charge — this is your own server.",
            "dimension": dimension,
            # The mode screenshots use now; a failed contact leaves it as it was.
            "structured_mode": (_own_server_structured_mode(profile)
                if body.capability == "structured_output" else None),
            "message": message,
        }
    return response


def _own_server_test_precontact_reason(profile) -> str | None:
    """The own-server Test's contact-time check: same policy, same checked endpoint."""
    from src.model_fabric.accounting import assert_current_inference_policy
    from src.model_fabric.configuration import (read_model_fabric_configuration, own_server_endpoint_for,
        own_server_slot_for_profile, own_server_slot_block_reason)
    try:
        assert_current_inference_policy()
    except Exception as exc:
        return getattr(exc, "code", None) or "provider_policy_revision_changed"
    configured = read_model_fabric_configuration()
    record = own_server_endpoint_for(configured)
    controls = (profile.options or {}).get("_seraph_own_server", {})
    if record is None or controls.get("endpoint_revision") != record.revision:
        return "own_server_not_checked"
    return own_server_slot_block_reason(configured, own_server_slot_for_profile(profile.id) or "text", record)


def _canary_fixture(profile: ProviderProfile, capability: str, *, vision_structured: bool | None = None,
                   output_tokens: int | None = None) -> dict[str, object]:
    """Finalize the exact transport body whose digest is bound into trust.

    ``output_tokens`` overrides the 64-token check budget for NEAR TEE chat
    slots (a reasoning model gets more, #1167); ``vision_structured`` is the
    NEAR TEE vision structured_output request mode chosen by the endpoint.
    """
    if profile.id == "near_tee.vision" and capability == ModelCapability.STRUCTURED_OUTPUT.value:
        # The vision structured_output check runs the runtime's effective
        # request mode (json_schema or prompt-JSON) or the requested one.
        from src.model_fabric.near_tee_catalog import receipt_structured_outputs
        from src.model_fabric.near_tee_vision import structured_check_body
        structured = receipt_structured_outputs("vision") if vision_structured is None else vision_structured
        payload = structured_check_body(model=profile.model, structured=structured,
            max_tokens=64 if output_tokens is None else output_tokens)
        return {"json": payload, "digest_payload": payload, "output_tokens": payload["max_tokens"]}
    if profile.transport_adapter == "openai_compatible_embeddings":
        payload = finalized_openai_compatible_embeddings_body(model_id=profile.model,
            inputs="Seraph fixed non-sensitive embedding canary.", options=profile.options)
        return {"json": payload, "digest_payload": payload, "output_tokens": 1}
    controls = profile.options.get("_seraph_openrouter", {})
    payload = _chat_canary_payload(profile.model, capability, options=profile.options,
        output_tokens=(min(64, int(controls.get("output_limit", 64))) if output_tokens is None else output_tokens))
    return {
        "json": payload,
        "digest_payload": payload,
        "output_tokens": payload["max_tokens"],
    }


def _static_profile_route_reasons(
    profile: ProviderProfile,
    candidate,
    *,
    capability: str,
    policy: WorkloadPolicy,
    timeout_seconds: float,
    now: float | None = None,
    credential_present: bool | None = None,
) -> list[str]:
    """Return non-proof guardrail failures that a bootstrap probe may not bypass."""
    reasons: list[str] = []
    if profile.schema_version != MODEL_FABRIC_SCHEMA_VERSION:
        reasons.append("profile_schema_unknown")
    if reason := active_provider_exclusion_reason(profile):
        reasons.append(reason)
    if not credential_ref_allowed(profile):
        reasons.append("credential_ref_not_allowed")
    elif credential_present is not None:
        if not credential_present:
            reasons.append("credential_missing")
    elif not profile.keyless and not profile.api_key:
        reasons.append("credential_missing")
    if not profile.enabled:
        reasons.append("profile_disabled")
    if capability in {item.value for item in ModelCapability} and capability not in profile.capabilities:
        reasons.append(f"capability_not_declared:{capability}")
    if profile.transport_adapter == "openai_compatible_chat" and capability == ModelCapability.VISION.value:
        if ModelCapability.VISION.value not in profile.capabilities:
            reasons.append("adapter_capability_mismatch")
    if profile.context_window_tokens is None or profile.context_window_tokens < 128:
        reasons.append("profile_limit_unknown_or_insufficient:context_tokens")
    output_tokens = 1 if profile.transport_adapter == "openai_compatible_embeddings" else min(64, int(profile.options.get("_seraph_openrouter", {}).get("output_limit", 64)))
    if profile.max_output_tokens is None or profile.max_output_tokens < output_tokens:
        reasons.append("profile_limit_unknown_or_insufficient:output_tokens")
    timeout_ms = int(timeout_seconds * 1000)
    own_server = profile.provider_kind == "own_server"
    if not own_server and (profile.max_latency_ms is None or profile.max_latency_ms > timeout_ms):
        # The own-server Test is bounded by its own timeout, not the slot's.
        reasons.append("profile_limit_unknown_or_insufficient:latency_ms")
    if not (profile.task_classes or ((profile.task_class,) if profile.task_class else ())):
        reasons.append("profile_task_unknown")
    if candidate.endpoint_class.value == "remote":
        pass  # ADR-037 (#1284): no remote route is unready for a cost reason.
    elif own_server:
        pass
    elif profile.local_resource_ms is None or profile.local_resource_ms > timeout_ms:
        reasons.append("profile_local_resource_unknown_or_noncompliant")
    return list(dict.fromkeys(reasons))


async def model_fabric_settings_payload() -> dict[str, object]:
    configured = read_model_fabric_configuration()
    openrouter_setup_status = await _openrouter_setup_status(configured.openrouter_setup, configuration=configured)
    proof_metadata_degraded = False
    try:
        proofs = await _profile_proof_statuses()
        all_profiles = _operator_profile_statuses(proofs)
    except Exception:
        proof_metadata_degraded = True
        all_profiles = _operator_profile_statuses(())
    profiles = [item for item in all_profiles if item["model_fabric_eligible"]]
    excluded_profiles = [item for item in all_profiles if not item["model_fabric_eligible"]]
    if proof_metadata_degraded:
        status = "degraded"
    elif openrouter_setup_status is not None and openrouter_setup_status["status"] == "configuration_required":
        status = "configuration_required"
    else:
        status = configured.status
    from src.workflows.job_runtime import durable_job_repository
    accounting = await durable_job_repository.inference_accounting_snapshot()
    near_status = await _near_text_setup_status(configured, accounting)
    near_tee_status = await _near_tee_setup_status(configured, accounting)
    own_server_status = await _own_server_setup_status(configured)
    tee_active = near_tee_status.get("status") == "ready"
    # ADR-040: a ready own-server slot is an active provider as well.
    own_active = own_server_status.get("status") == "ready"
    text_on_own_server = own_server_status["slot_providers"].get("text") == "own_server"
    if openrouter_setup_status is not None and (configured.egress_revoked or not configured.openrouter_setup.cloud_egress_acknowledged or _accounting_block_reason(accounting)):
        openrouter_setup_status["status"] = "blocked"
        openrouter_setup_status["error_code"] = configured.error_code or "provider_policy_revoked" if configured.egress_revoked else "openrouter_egress_acknowledgement_required" if not configured.openrouter_setup.cloud_egress_acknowledged else accounting.get("reason_code")
        status = "blocked"
        _block_setup_slots(openrouter_setup_status, openrouter_setup_status["error_code"])
    if openrouter_retired() and status not in {"degraded"} and not tee_active and not own_active:
        # No canonical route has an active provider without a ready NEAR TEE slot.
        status = "blocked"
    _apply_openrouter_retirement(openrouter_setup_status)
    return {
        "schema_version": "seraph.model-fabric.settings.v1",
        "status": "degraded" if configured.status == "degraded" else status,
        "error_code": configured.error_code or ("proof_metadata_unavailable" if proof_metadata_degraded else None),
        "configuration_status": configured.status,
        "updated_at": configured.updated_at,
        "profiles": profiles,
        "excluded_profiles": excluded_profiles,
        "persisted_profile_ids": [profile.id for profile in configured.profiles],
        "workload_policies": [_policy_payload(policy) for policy in configured.workload_policies],
        "defaults": {"egress_class": EgressClass.LOCAL_ONLY.value, "fallback_allowed": False},
        "canary_endpoint": "/api/settings/model-fabric/canary",
        "canary_proof_ttl": {"default_seconds": _DEFAULT_PROOF_TTL_SECONDS, "max_seconds": _MAX_PROOF_TTL_SECONDS},
        "openrouter_setup": openrouter_setup_status,
        "near_text": near_status,
        "near_tee": near_tee_status,
        "own_server": own_server_status,
        "inference_lane": _inference_lane_status(configured),
        "provider_retirement": _provider_retirement_status(),
        "active_inference_provider": ("own_server" if own_active and (text_on_own_server or not tee_active)
            else "near_tee" if tee_active else None if openrouter_retired() else OPENROUTER_PROVIDER_KIND),
        # One precedence shared with the Work verticals (#1156).
        "inference_block_reason": inference_block_reason(configured, near_tee_ready=tee_active or own_active,
            near_tee_reason=own_server_status.get("reason_code") if text_on_own_server
                else near_tee_status.get("reason_code")),
        # "blocked" above is scoped to the canonical inference routes; the
        # separate NEAR text Work capability reports its own readiness here.
        "status_scope": "canonical_inference_routes",
        "near_text_ready": near_status is not None and near_status.get("status") == "configured",
        "inference_accounting": accounting,
        "egress_revision": configured.egress_revision,
        "egress_revoked": configured.egress_revoked,
        "audio_metadata_access": access_readback(configured.audio_metadata_access),
    }


async def _near_text_setup_status(configured, accounting):
    setup = configured.near_text
    if setup is None:
        return None
    key_present = False
    key_unavailable = False
    try:
        key = await vault_repository.get("near_text_api_key")
        key_present = isinstance(key, str) and bool(key) and _fingerprint_secret(key) == setup.credential_fingerprint
    except Exception:
        key_unavailable = True
    consent = not configured.egress_revoked and setup.enabled and setup.plaintext_egress_consent_revision == configured.egress_revision
    reason = None
    if not setup.enabled:
        status = "disabled"
    elif configured.status != "ready" or configured.egress_revoked or not consent:
        status = "blocked"
        reason = configured.error_code or ("provider_policy_revoked" if configured.egress_revoked else "near_text_plaintext_consent_required")
    elif not key_present:
        status = "configuration_required"
        reason = "near_text_credential_unavailable" if key_unavailable else "near_text_credential_required"
    elif accounting_reason := _accounting_block_reason(accounting):
        status = "blocked"
        reason = accounting_reason
    else:
        status = "configured"
    shown = {key: value for key, value in setup.__dict__.items() if key not in _LEGACY_AMOUNT_KEYS}
    return {**shown, "key_present": key_present, "consent_current": consent,
        "status": status, "reason_code": reason, "tls_transport": True, "tee_verified": False,
        "e2ee": False, "provider_plaintext_disclosure": "NEAR receives the question in plaintext over HTTPS."}


_LEGACY_AMOUNT_KEYS = frozenset({"spend_ceiling_microusd", "request_cost_bound_microusd",
    "request_reserve_review_microusd", "max_cost_microusd"})


def _accounting_block_reason(accounting) -> str | None:
    """Ledger continuity only (no amount, ADR-037); a ledger not yet created
    is made on the first save or request and blocks nothing."""
    from src.workflows.inference_accounting import ACCOUNTING_LEDGER_UNINITIALIZED
    if accounting.get("status") == "ready" or accounting.get("reason_code") == ACCOUNTING_LEDGER_UNINITIALIZED:
        return None
    return accounting.get("reason_code") or "inference_accounting_unavailable"


def _block_setup_slots(payload, reason):
    for slot, state in payload.get("slot_statuses", {}).items():
        route = payload.get("routes", {}).get(slot)
        if route is not None and route.get("enabled"):
            state.update(status="blocked", error_code=reason)
            route.update(state)


async def _openrouter_setup_status(setup: OpenRouterSetup | None, *, configuration=None) -> dict[str, object] | None:
    """Return setup metadata while keeping credentials backend-only."""
    if setup is None:
        return None
    credential = (
        str(settings.openrouter_api_key or "").strip()
        if setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF
        else _configured_openrouter_key()
    )
    credential_store_error: str | None = None
    if not credential and setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF:
        try:
            await hydrate_openrouter_credential()
            credential = (
                str(settings.openrouter_api_key or "").strip()
                if setup.credential_ref == OPENROUTER_VAULT_CREDENTIAL_REF
                else _configured_openrouter_key()
            )
        except Exception:
            credential_store_error = "credential_store_unavailable"
    original_setup = setup
    revision = configuration.egress_revision if configuration is not None else 1
    setup = (migrate_openrouter_setup_to_v3 if setup.schema_version == OPENROUTER_SETUP_V3_SCHEMA_VERSION else migrate_openrouter_setup_v1_to_v2)(setup, egress_revision=revision,
        allow_unconsented=configuration is not None and (configuration.near_text is not None
            or configuration.inference_lane is not None))
    payload = _openrouter_setup_payload(setup)
    payload.update(
        {
            "api_base": OPENROUTER_API_BASE,
            "provider_kind": OPENROUTER_PROVIDER_KIND,
            "credential_configured": bool(credential),
            "credential_fingerprint": _fingerprint_secret(credential) if credential else None,
            "status": "configured_unverified" if credential else "configuration_required",
            "error_code": credential_store_error or (None if credential else "credential_missing"),
            "provider_calls": "manual_canary_only",
        }
    )
    # Defensive deletion protects this boundary if the dataclass ever gains a
    # credential-like field in a later schema revision.
    for secret_field in ("api_key", "secret", "token", "authorization"):
        payload.pop(secret_field, None)
    payload.pop("purpose_consents", None)
    payload["slot_statuses"] = {}
    for slot in route_slots_for_setup(setup):
        route = (setup.routes or {}).get(slot)
        payload["routes"].setdefault(slot, None)
        state = {"status": "configuration_required", "error_code": "route_disabled" if route is not None else "route_missing", "proof_expires_at": None}
        if route is not None and route.enabled:
            state.update(status="blocked", error_code=credential_store_error or "credential_missing" if not credential else "capability_proof_missing")
            if not credential:
                state["status"] = "configuration_required"
            elif original_setup.schema_version == OPENROUTER_SETUP_SCHEMA_VERSION:
                state["error_code"] = "setup_schema_upgrade_required"
            elif slot != "text" and (setup.purpose_consents or {}).get(slot) != revision:
                state["error_code"] = "purpose_consent_stale"
            else:
                profile = provider_profiles().get(f"openrouter.{slot}")
                if profile is not None:
                    candidate = candidate_from_profile(profile)
                    proofs = []
                    try:
                        for capability in sorted({*route.capabilities, "health", "latency_ms"}):
                            proof = await model_fabric_repository.latest_capability_proof(
                                profile_schema_version=profile.schema_version, profile_contract_hash=profile.contract_hash,
                                profile_id=profile.id, model=profile.model, endpoint=candidate.endpoint,
                                endpoint_class=candidate.endpoint_class, adapter=candidate.adapter, capability=capability)
                            if proof is None or not proof_is_fresh(proof):
                                # Name the first capability to re-prove so the
                                # operator sees expiry rather than a generic gap.
                                expired = proof is not None and proof.outcome == "passed" and proof.expires_at <= time.time()
                                state["proof_reason"] = f"{'proof_expired' if expired else 'proof_missing'}:{capability}"
                                break
                            proofs.append(proof)
                        else:
                            if slot == "audio":
                                from src.model_fabric.audio_contracts import audio_route_witness
                                await audio_route_witness(profile)
                            state.update(status="ready", error_code=None,
                                proof_expires_at=datetime.fromtimestamp(min(proof.expires_at for proof in proofs), timezone.utc).isoformat())
                    except PermissionError as exc:
                        audio_reason = str(exc)
                        state["error_code"] = audio_reason if slot == "audio" and audio_reason in {
                            "audio_format_unverified", "audio_documentary_acquisition_unavailable"} else "proof_metadata_unavailable"
                    except Exception:
                        state["error_code"] = "audio_format_unverified" if slot == "audio" else "proof_metadata_unavailable"
            if original_setup.schema_version == OPENROUTER_SETUP_SCHEMA_VERSION:
                try:
                    validate_openrouter_setup(replace(setup, routes={slot: route}))
                except ValueError:
                    state.update(status="blocked", error_code="legacy_route_capabilities_require_review")
        if route is not None:
            payload["routes"][slot].update(state)
        payload["slot_statuses"][slot] = state
    if credential:
        payload["status"] = "ready" if any(state["status"] == "ready" for state in payload["slot_statuses"].values()) else "blocked"
    return payload


async def model_fabric_runtime_status(active_profile: str | None) -> dict[str, object]:
    configured = read_model_fabric_configuration()
    openrouter_setup_status = await _openrouter_setup_status(configured.openrouter_setup, configuration=configured)
    from src.workflows.job_runtime import durable_job_repository
    accounting = await durable_job_repository.inference_accounting_snapshot()
    accounting_reason = configured.error_code or "provider_policy_revoked" if configured.egress_revoked else _accounting_block_reason(accounting)
    if openrouter_setup_status is not None and accounting_reason:
        openrouter_setup_status["status"] = "blocked"
        openrouter_setup_status["error_code"] = accounting_reason
        _block_setup_slots(openrouter_setup_status, accounting_reason)
    runtime_paths = {}
    degraded = configured.status == "degraded"
    status_paths = (*CANONICAL_ROUTE_SPECS, "capability_probe")
    try:
        latest_routes = await model_fabric_repository.latest_routes_for_runtime_paths(status_paths)
        latest_successes = await model_fabric_repository.latest_routes_for_runtime_paths(
            status_paths,
            outcome="succeeded",
        )
    except Exception:
        latest_routes = {}
        latest_successes = {}
        degraded = True
    for runtime_path in status_paths:
        latest = latest_routes.get(runtime_path)
        latest_success = latest_successes.get(runtime_path)
        persistence_observation = latest_receipt_persistence(runtime_path)
        runtime_paths[runtime_path] = _workload_status(
            latest,
            latest_success,
            persistence_observation,
        )
        if persistence_observation is not None and persistence_observation.status == "degraded":
            degraded = True
    proof_statuses = []
    try:
        proof_statuses = await _profile_proof_statuses()
    except Exception:
        degraded = True
    workloads = {
        "interactive": runtime_paths["chat_agent"],
        "vision": runtime_paths["screenshot_image_analysis"],
        "capability_probe": runtime_paths["capability_probe"],
    }
    all_profiles = _operator_profile_statuses(proof_statuses)
    inference_readiness = _active_profile_readiness(
        all_profiles,
        active_profile=active_profile,
        configured=configured,
    )
    if accounting_reason:
        inference_readiness = {**inference_readiness, "status": "blocked",
            "reasons": list(dict.fromkeys([*inference_readiness["reasons"], accounting_reason]))}
    _apply_openrouter_retirement(openrouter_setup_status)
    try:
        near_tee_status = await _near_tee_setup_status(configured, accounting)
    except Exception:
        near_tee_status = None
        degraded = True
    try:
        # ADR-040: every slot on the operator's own server (text, vision,
        # embedding) with its plain reason. Local reads only.
        own_server_status = await _own_server_setup_status(configured, read_key=False)
    except Exception:
        own_server_status = None
        degraded = True
    return {
        "own_server": own_server_status,
        "status": (
            "degraded"
            if degraded
            else "configuration_required"
            if openrouter_setup_status is not None
            and openrouter_setup_status["status"] == "configuration_required"
            else inference_readiness["status"]
        ),
        "configuration_status": configured.status,
        "configuration_error": configured.error_code,
        "configured_chat_profile": active_profile,
        "inference_readiness": inference_readiness,
        "inference_accounting": {key: value for key, value in accounting.items() if key != "operations"},
        "profiles": [item for item in all_profiles if item["model_fabric_eligible"]],
        "excluded_profiles": [item for item in all_profiles if not item["model_fabric_eligible"]],
        "workload_policies": [_policy_payload(policy) for policy in configured.workload_policies],
        "openrouter_setup": openrouter_setup_status,
        "near_tee": near_tee_status,
        "inference_lane": _inference_lane_status(configured),
        "provider_retirement": _provider_retirement_status(),
        "proofs": proof_statuses,
        "topology": {
            "text": [
                path for path, spec in CANONICAL_ROUTE_SPECS.items()
                if spec.workload is not InferenceWorkload.VISION
            ],
            "vlm": [
                path for path, spec in CANONICAL_ROUTE_SPECS.items()
                if spec.workload is InferenceWorkload.VISION
            ],
        },
        "runtime_paths": runtime_paths,
        "workloads": workloads,
        "route_specs": _route_spec_payload(),
    }


def _route_spec_payload() -> dict[str, dict[str, object]]:
    """What each registered route declares about its content and work (#1111).

    ``replaces`` names the route a caller moved off (``strategist_agent`` for
    the external-content callers), so Settings shows the change. Local only.
    """
    from src.model_fabric.caller_context import ROUTE_PREDECESSORS
    return {path: {"workload": spec.workload.value, "content_origin": spec.origin.value,
                   "task_class": spec.task_class, "replaces": ROUTE_PREDECESSORS.get(path)}
            for path, spec in CANONICAL_ROUTE_SPECS.items()}


def _active_profile_readiness(
    profiles: list[dict[str, object]],
    *,
    active_profile: str | None,
    configured: ModelFabricConfiguration | None = None,
) -> dict[str, object]:
    """Return explicit active-route readiness without probing the provider.

    #1484: reports the route in use. When the stored configuration has a
    NEAR TEE or own-server text slot, that slot is the chat route and its
    local (no-contact) truth is the readiness. Only when no current slot
    serves chat is the stored legacy OpenRouter profile reported, with its
    stable retirement reason.
    """
    route = _configured_chat_route_readiness(
        read_model_fabric_configuration() if configured is None else configured)
    if route is not None:
        route_profile_id, provider, slot_reasons = route
        profile = next(
            (
                item
                for item in profiles
                if isinstance(item, dict) and str(item.get("id") or "") == route_profile_id
            ),
            None,
        )
        route_reasons = list(slot_reasons)
        if profile is None:
            route_reasons.append("active_profile_missing")
        elif profile.get("model_fabric_eligible") is not True:
            route_reasons.append(
                "profile_ineligible:" + str(profile.get("model_fabric_exclusion_reason") or "unknown")
            )
        deduped_reasons = list(dict.fromkeys(route_reasons))
        result: dict[str, object] = {
            "status": "ready" if not deduped_reasons else "blocked",
            "profile_id": route_profile_id,
            "provider": provider,
            "reasons": deduped_reasons,
        }
        if provider == "near_tee":
            resolved_cfg = read_model_fabric_configuration() if configured is None else configured
            text_slot = near_tee_slot(resolved_cfg, "text")
            if text_slot is not None:
                text_profile = near_tee_profile_for_slot("text", text_slot)
                binding = latest_near_attestation_status_for_slot(
                    "text",
                    profile_hash=text_profile.contract_hash,
                    model=text_slot.model_id,
                    allow_outdated_tcb=text_slot.allow_outdated_tcb,
                )
                att = project_near_attestation_status(
                    binding.recipient if binding is not None else None,
                    allow_outdated_tcb=text_slot.allow_outdated_tcb,
                )
                result["tcb_status"] = att["tcb_status"]
                result["tee_verified"] = att["tee_verified"]
                result["amber_disclosure"] = att["amber_disclosure"]
                result["allow_outdated_tcb"] = att["allow_outdated_tcb"]
        return result
    # No current slot serves chat: the stored route is the retired OpenRouter
    # profile or nothing. Report it truthfully with the stable reasons.
    profile_id = str(active_profile or "").strip()
    reasons: list[str] = []
    profile = next(
        (
            item
            for item in profiles
            if isinstance(item, dict) and str(item.get("id") or "") == profile_id
        ),
        None,
    )
    if profile is None:
        reasons.append("active_profile_missing")
    else:
        if profile.get("model_fabric_eligible") is not True:
            reasons.append(
                "profile_ineligible:" + str(profile.get("model_fabric_exclusion_reason") or "unknown")
            )
        if profile.get("routable") is not True:
            non_routable = profile.get("non_routable_reasons")
            if isinstance(non_routable, list):
                reasons.extend(str(reason) for reason in non_routable if str(reason).strip())
            if not non_routable:
                reasons.append("profile_not_routable")

    if openrouter_retired():
        # ADR-035: no slot serves chat; name the retired stored route and
        # the absent provider first so the operator sees why chat is blocked.
        reasons.insert(0, OPENROUTER_RETIRED_REASON)
        reasons.insert(1, NO_ACTIVE_PROVIDER_REASON)
    policy = effective_workload_policy("chat_agent")
    if policy.egress_class is EgressClass.LOCAL_ONLY:
        reasons.append("chat_cloud_egress_not_allowed")
    if not policy.cloud_egress_acknowledged:
        reasons.append("chat_cloud_consent_missing")

    deduped_reasons = list(dict.fromkeys(reasons))
    return {
        "status": "ready" if not deduped_reasons else "blocked" if openrouter_retired() else "configuration_required",
        "profile_id": profile_id or None,
        "provider": None if openrouter_retired() else "openrouter",
        "reasons": deduped_reasons,
    }


def _configured_chat_route_readiness(
        configured: ModelFabricConfiguration,
) -> tuple[str, str, list[str]] | None:
    """The stored chat route's local readiness (#1484), or None.

    Mirrors the effective-route determination: the text slot's provider
    choice (ADR-040 own server, else NEAR TEE) when a ready configuration
    carries that slot. Returns ``(profile_id, provider, block reasons)``.
    Local reads only: no catalog read, DNS lookup or provider contact.
    """
    if configured.status != "ready":
        return None
    try:
        slot_name = route_slot_for_task_class(canonical_route_spec("chat_agent").task_class)
    except ValueError:
        return None
    own = configured.own_server
    if own is not None and (own.slot_providers or {}).get(slot_name) == OWN_SERVER_PROVIDER_KIND:
        reason = own_server_route_block_reason(configured, slot_name)
        return own_server_profile_id(slot_name), "own_server", [] if reason is None else [reason]
    near = configured.near_tee
    if near is not None and near_tee_slot(configured, slot_name) is not None:
        reason = near_tee_slot_block_reason(configured, slot_name)
        return near_tee_profile_id(slot_name), "near_tee", [] if reason is None else [reason]
    return None


async def _execute_canary_transport(
    profile,
    *,
    capability: str,
    timeout_seconds: float,
    requirements,
    fixture,
):
    from src.model_fabric.accounting import assert_current_inference_policy, capture_inference_usage, capture_response_usage
    endpoint = transport_endpoint(profile)
    headers = {"Content-Type": "application/json"}
    if profile.api_key:
        headers["Authorization"] = f"Bearer {profile.api_key}"
    started = time.monotonic()
    embedding_dimension = None
    async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False) as client:
        payload = fixture["json"]
        if capability == ModelCapability.STREAMING.value:
            assert_current_inference_policy()
            async with client.stream("POST", endpoint, headers=headers, json=payload) as response:
                response.raise_for_status()
                observed = False
                async with closing_body(response.aiter_lines()) as lines:
                    async for line in lines:
                        if line.strip().startswith("data:"):
                            try:
                                capture_inference_usage(json.loads(line.strip()[5:].strip(), parse_float=Decimal))
                            except (ValueError, TypeError):
                                pass
                        if _streaming_canary_delta(line):
                            observed = True
            if not observed:
                return CapabilityProbeObservation(False, error_code="stream_empty")
        else:
            assert_current_inference_policy()
            response = await client.post(endpoint, headers=headers, json=payload)
            capture_response_usage(response)
            response.raise_for_status()
            if profile.transport_adapter == "openai_compatible_embeddings":
                embedding_dimension = _embedding_canary_dimension(response.json())
                valid = embedding_dimension is not None
            else:
                valid = _validate_chat_canary_response(response.json(), capability)
            if not valid:
                return CapabilityProbeObservation(False, error_code="canary_shape_invalid")
    elapsed_ms = max(int((time.monotonic() - started) * 1000), 0)
    value = embedding_dimension if capability == ModelCapability.EMBEDDING.value else _proven_value(capability, elapsed_ms)
    if value is None:
        return CapabilityProbeObservation(False, error_code="proof_value_unknown")
    return CapabilityProbeObservation(True, proven_value=value)


def _chat_canary_payload(model: str, capability: str, *, options=None, output_tokens=64) -> dict[str, object]:
    content: object = "Reply with CANARY_OK only."
    messages: list[dict[str, object]] = [{"role": "user", "content": content}]
    additional_fields: dict[str, object] = {}
    streaming = False
    if capability == ModelCapability.STRUCTURED_OUTPUT.value:
        messages = [{"role": "user", "content": 'Return exactly {"ok":true}.'}]
        additional_fields["response_format"] = {"type": "json_object"}
    elif capability == ModelCapability.TOOL_USE.value:
        additional_fields["tools"] = [{"type": "function", "function": {"name": "canary_ok", "description": "Canary", "parameters": {"type": "object", "properties": {}}}}]
        # The form agent turns send (smolagents' LiteLLMModel default), so the
        # proof covers what tool-calling chat actually requests (#1107).
        additional_fields["tool_choice"] = "required"
    elif capability == ModelCapability.VISION.value:
        messages = [{"role": "user", "content": [{"type": "text", "text": "Describe this canary image."}, {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{base64.b64encode(_ONE_PIXEL_PNG).decode()}"}}]}]
    elif capability == ModelCapability.STREAMING.value:
        streaming = True
    return finalized_openai_compatible_body(
        model_id=model,
        messages=messages,
        max_tokens=output_tokens,
        options=options,
        stream=True if streaming else None,
        additional_fields=additional_fields,
    )


def _embedding_canary_dimension(payload: object) -> int | None:
    """Measure one bounded finite vector without retaining its contents."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or len(payload["data"]) != 1:
        return None
    row = payload["data"][0]
    if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != 0:
        return None
    vector = row.get("embedding")
    if not isinstance(vector, list) or not 1 <= len(vector) <= 65_536:
        return None
    try:
        if any(type(value) not in {int, float} or not math.isfinite(value) for value in vector):
            return None
    except OverflowError:
        return None
    if not any(value != 0 for value in vector):
        return None
    return len(vector)


def _validate_chat_canary_response(payload: object, capability: str) -> bool:
    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return False
    if capability == ModelCapability.TOOL_USE.value:
        return bool(message.get("tool_calls"))
    content = message.get("content")
    if capability == ModelCapability.STRUCTURED_OUTPUT.value:
        try:
            return isinstance(json.loads(content), dict)
        except (TypeError, json.JSONDecodeError):
            return False
    return bool(content)


def _streaming_canary_delta(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("data:"):
        return False
    data = stripped[5:].strip()
    if not data or data == "[DONE]":
        return False
    try:
        payload = json.loads(data)
        delta = payload["choices"][0]["delta"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        return False
    return isinstance(delta, dict) and isinstance(delta.get("content"), str) and bool(delta["content"])


def _proven_value(capability: str, elapsed_ms: int) -> int | str | None:
    values = {
        "latency_ms": elapsed_ms,
        "health": "healthy",
    }
    return values.get(capability, "verified" if capability in _PROBE_CAPABILITIES else None)


def _proof_summary(proof) -> dict[str, object] | None:
    if proof is None:
        return None
    return {
        "proof_hash": proof.proof_hash,
        "profile_id": proof.profile_id,
        "model": proof.model,
        "adapter": proof.adapter,
        "capability": proof.capability,
        "outcome": proof.outcome,
        "checked_at": datetime.fromtimestamp(proof.checked_at, tz=timezone.utc).isoformat(),
        "expires_at": datetime.fromtimestamp(proof.expires_at, tz=timezone.utc).isoformat(),
        "proven_value": proof.proven_value,
    }


def _policy_payload(policy: WorkloadPolicy) -> dict[str, object]:
    return {
        "runtime_path": policy.runtime_path,
        "egress_class": policy.egress_class.value,
        "cloud_egress_acknowledged": policy.cloud_egress_acknowledged,
        "allowed_profile_ids": list(policy.allowed_profile_ids),
        "allowed_provider_kinds": list(policy.allowed_provider_kinds),
        "fallback_allowed": policy.fallback_allowed,
        "max_cost_microusd": policy.max_cost_microusd,
    }


def _workload_status(latest, latest_success, persistence_observation=None) -> dict[str, object]:
    attempts = latest.attempts if latest is not None else ()
    persistence_status = (
        persistence_observation.status
        if persistence_observation is not None
        else "persisted" if latest is not None else "unknown"
    )
    persistence_error = persistence_observation.error_code if persistence_observation is not None else None
    return {
        "selected": _attempt_summary(attempts[0]) if attempts else None,
        "attempted": _attempt_summary(attempts[-1]) if attempts else None,
        "attempt_count": len(attempts),
        "last_outcome": latest.outcome if latest is not None else None,
        # #1111: what the last receipt recorded about the work and its content.
        "last_workload": latest.workload if latest is not None else None,
        "last_content_origins": list(latest.content_origins) if latest is not None else [],
        "fallback_used": latest.fallback_used if latest is not None else None,
        "fallback_reason_code": latest.fallback_reason_code if latest is not None else None,
        "degradation_codes": list(latest.degradation_codes) if latest is not None else [],
        "succeeded": {
            "profile_id": latest_success.actual_profile_id,
            "model": latest_success.actual_model,
            "adapter": latest_success.actual_adapter,
            "receipt_id": latest_success.receipt_id,
            "finished_at": latest_success.finished_at.isoformat(),
        } if latest_success is not None else None,
        "persistence": persistence_status,
        "persistence_error_code": persistence_error,
        "persistence_observed_at": (
            persistence_observation.observed_at if persistence_observation is not None else None
        ),
        "receipt_persistence_degraded": persistence_status == "degraded",
    }


async def _profile_proof_statuses() -> list[dict[str, object]]:
    statuses: list[dict[str, object]] = []
    now = time.time()
    profiles = tuple(provider_profiles().values())
    latest_proofs = await model_fabric_repository.latest_capability_proofs_for_profiles(
        tuple(profile.id for profile in profiles)
    )
    proof_index = {
        (
            proof.profile_contract_hash,
            proof.profile_id,
            proof.model,
            proof.endpoint,
            proof.adapter,
            proof.capability,
        ): proof
        for proof in latest_proofs
    }
    for profile in profiles:
        try:
            candidate = candidate_from_profile(profile)
        except ValueError:
            continue
        capabilities = sorted(
            (set(profile.capabilities) & _EMPIRICAL_PROOF_CAPABILITIES)
            | {"latency_ms", "health"}
        )
        for capability in capabilities:
            proof = proof_index.get(
                (
                    profile.contract_hash,
                    profile.id,
                    profile.model,
                    candidate.endpoint,
                    candidate.adapter,
                    capability,
                )
            )
            status = "missing"
            if proof is not None:
                status = (
                    "failed"
                    if proof.outcome != "passed"
                    else "fresh" if proof_is_fresh(proof, now=now) else "stale"
                )
            statuses.append(
                {
                    "profile_id": profile.id,
                    "capability": capability,
                    "status": status,
                    "outcome": proof.outcome if proof is not None else None,
                    "checked_at": (
                        datetime.fromtimestamp(proof.checked_at, tz=timezone.utc).isoformat()
                        if proof is not None else None
                    ),
                    "expires_at": (
                        datetime.fromtimestamp(proof.expires_at, tz=timezone.utc).isoformat()
                        if proof is not None else None
                    ),
                }
            )
    return statuses


def _operator_profile_statuses(proofs) -> list[dict[str, object]]:
    proof_index = {
        (item.get("profile_id"), item.get("capability")): item.get("status")
        for item in proofs
    }
    statuses: list[dict[str, object]] = []
    now = time.time()
    for profile in provider_profiles().values():
        provider_reason = active_provider_exclusion_reason(profile)
        schema_provider_eligible = (
            profile.schema_version == MODEL_FABRIC_SCHEMA_VERSION and provider_reason is None
        )
        non_routable: list[str] = []
        if reason := active_provider_exclusion_reason(profile):
            non_routable.append(reason)
        if not credential_ref_allowed(profile):
            non_routable.append("credential_ref_not_allowed")
            secret_configured = False
        else:
            secret_configured = profile.keyless or bool(profile.api_key)
            if not secret_configured:
                non_routable.append("credential_missing")
        if not profile.enabled:
            non_routable.append("profile_disabled")
        try:
            candidate = candidate_from_profile(profile)
            safe_api_base = sanitized_endpoint(profile.api_base)
        except ValueError:
            candidate = None
            safe_api_base = ""
            non_routable.append("endpoint_invalid")
        if not profile.capabilities:
            non_routable.append("capabilities_missing")
        if profile.context_window_tokens is None:
            non_routable.append("context_bound_missing")
        if profile.max_output_tokens is None:
            non_routable.append("output_bound_missing")
        if profile.max_latency_ms is None:
            non_routable.append("latency_bound_missing")
        if not (profile.task_classes or ((profile.task_class,) if profile.task_class else ())):
            non_routable.append("task_class_missing")
        if candidate is not None and candidate.endpoint_class.value == "remote":
            pass  # ADR-037 (#1284): cost never makes a remote profile non-routable.
        elif candidate is not None and profile.local_resource_ms is None:
            non_routable.append("local_resource_bound_missing")
        for capability in sorted(
            (set(profile.capabilities) & _EMPIRICAL_PROOF_CAPABILITIES)
            | {"health", "latency_ms"}
        ):
            proof_status = proof_index.get((profile.id, capability), "missing")
            if proof_status != "fresh":
                non_routable.append(f"proof_{proof_status}:{capability}")
        statuses.append(
            {
                "id": profile.id,
                "profile_contract_hash": profile.contract_hash,
                "provider_kind": profile.provider_kind,
                "model": profile.model,
                "api_base": safe_api_base,
                "enabled": profile.enabled,
                "keyless": profile.keyless,
                "secret_configured": secret_configured,
                "missing_secret": not secret_configured,
                "capabilities": list(profile.capabilities),
                "transport_adapter": profile.transport_adapter,
                "cost_microusd": profile.cost_microusd,
                "cost_source": profile.cost_source,
                "cost_source_updated_at": profile.cost_source_updated_at,
                "model_fabric_eligible": schema_provider_eligible,
                "model_fabric_exclusion_reason": (
                    "profile_schema_unknown"
                    if profile.schema_version != MODEL_FABRIC_SCHEMA_VERSION
                    else provider_reason
                ),
                "routable": schema_provider_eligible and not non_routable,
                "non_routable_reasons": list(dict.fromkeys(non_routable)),
                "canary_timeout_seconds": _profile_canary_timeout_seconds(profile),
            }
        )
    return statuses


def _profile_canary_timeout_seconds(profile: ProviderProfile) -> int:
    """Return a bounded timeout that satisfies the profile's declared hard limits."""
    declared_ms = max(
        (value for value in (profile.max_latency_ms, profile.local_resource_ms) if value is not None),
        default=10_000,
    )
    return min(max((declared_ms + 999) // 1000, 1), _MAX_CANARY_TIMEOUT_SECONDS)


def _attempt_summary(attempt) -> dict[str, object]:
    return {
        "profile_id": attempt.profile_id,
        "model": attempt.model,
        "adapter": attempt.adapter,
        "destination_class": attempt.destination_class,
        "outcome": attempt.outcome,
        "latency_ms": attempt.latency_ms,
    }


def _is_local_request(request: Request) -> bool:
    host = request.client.host if request.client is not None else ""
    if host in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return True
    # The endpoint is already behind OperatorAuthMiddleware, which validates
    # the configured host/origin allow-list and binds a server-minted
    # principal. Permit an authenticated operator on the configured LAN
    # profile without treating arbitrary remote callers as local. This keeps
    # the keyless setup path usable across the frontend/backend ports while
    # preserving the existing auth and origin boundary.
    operator = getattr(getattr(request, "state", None), "operator", None)
    return bool(getattr(operator, "principal", None) and getattr(operator.principal, "authenticated", False))
