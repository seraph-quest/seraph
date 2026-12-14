export interface ModelFabricProfileStatus {
  id: string;
  provider_kind: string;
  model: string;
  api_base: string;
  enabled: boolean;
  secret_configured: boolean;
  missing_secret: boolean;
  capabilities: string[];
  transport_adapter: string;
  cost_source: string | null;
  cost_source_updated_at: number | null;
  model_fabric_eligible: boolean;
  model_fabric_exclusion_reason: string | null;
  routable: boolean;
  non_routable_reasons: string[];
  canary_timeout_seconds: number;
}

export interface ModelFabricAttempt {
  profile_id: string;
  model: string;
  adapter: string;
  destination_class: string;
  outcome: string;
  latency_ms: number;
}

export interface ModelFabricSuccess {
  profile_id: string;
  model: string;
  adapter: string;
  receipt_id: string;
  finished_at: string;
}

export interface ModelFabricWorkloadStatus {
  selected: ModelFabricAttempt | null;
  attempted: ModelFabricAttempt | null;
  attempt_count: number;
  last_outcome: string | null;
  fallback_used: boolean | null;
  fallback_reason_code: string | null;
  degradation_codes: string[];
  succeeded: ModelFabricSuccess | null;
  persistence: string;
  persistence_error_code: string | null;
  receipt_persistence_degraded: boolean | null;
  /** #1111: what the last route receipt recorded about the work and its content. */
  last_workload?: string | null;
  last_content_origins?: string[];
}

/** #1111: what one registered route declares; ``replaces`` names the route a caller moved off. */
export interface ModelFabricRouteSpec {
  workload: string;
  content_origin: string;
  task_class: string;
  replaces: string | null;
}

export interface ModelFabricProofStatus {
  profile_id: string;
  capability: string;
  status: string;
  outcome: string | null;
  checked_at: string | null;
  expires_at: string | null;
}

export interface ModelFabricRuntimeStatus {
  status: string;
  configuration_status: string;
  configuration_error: string | null;
  configured_chat_profile: string;
  profiles: ModelFabricProfileStatus[];
  excluded_profiles: ModelFabricProfileStatus[];
  proofs: ModelFabricProofStatus[];
  topology: { text: string[]; vlm: string[] };
  runtime_paths: Record<string, ModelFabricWorkloadStatus>;
  workloads: Record<string, ModelFabricWorkloadStatus>;
  route_specs?: Record<string, ModelFabricRouteSpec>;
  openrouter_setup?: OpenRouterSetupStatus | null;
}

export type OpenRouterPurpose = "text" | "vision" | "embedding";
export type OpenRouterOptionalPurpose = OpenRouterPurpose | "audio";

// Values accepted by PUT exclude the response's readiness and proof metadata.
export interface OpenRouterRouteValue {
  model_id: string;
  enabled: boolean;
  capabilities: string[];
  allowed_upstreams: string[];
  temperature: number;
  max_output_tokens: number;
  timeout_seconds: number;
  zero_data_retention: boolean;
  /** Prompt window, independent of max_output_tokens; null uses the backend default. */
  context_window_tokens?: number | null;
}

export interface OpenRouterSlotStatus {
  status: "configuration_required" | "blocked" | "ready" | "retired";
  error_code: string | null;
  proof_expires_at: string | null;
  /** First capability to (re-)prove, e.g. proof_expired:health. */
  proof_reason?: string | null;
}

export interface OpenRouterRouteStatus extends OpenRouterRouteValue, OpenRouterSlotStatus {}

export interface OpenRouterSetupValue {
  schema_version: "seraph.openrouter.setup.v2" | "seraph.openrouter.setup.v3";
  routes: Record<OpenRouterPurpose, OpenRouterRouteValue | null> & { audio?: OpenRouterRouteValue | null };
  api_key?: string;
  egress_class: string;
  cloud_egress_acknowledged: true;
  vision_egress_acknowledged?: true;
  embedding_egress_acknowledged?: true;
  max_queued: number;
  max_inflight: 1;
  max_outstanding_per_owner: number;
  max_retries: number;
  data_collection: "deny";
  data_retention_policy: "deny";
  allow_fallbacks: false;
  require_parameters: true;
}

export interface OpenRouterSetupStatus {
  schema_version: "seraph.openrouter.setup.v2" | "seraph.openrouter.setup.v3";
  profile_id: string;
  api_base: string;
  provider_kind: string;
  routes: Record<OpenRouterPurpose, OpenRouterRouteStatus | null> & { audio?: OpenRouterRouteStatus | null };
  slot_statuses: Record<OpenRouterPurpose, OpenRouterSlotStatus> & { audio?: OpenRouterSlotStatus };
  allow_fallbacks: boolean;
  require_parameters: boolean;
  data_collection: string;
  data_retention_policy: string;
  egress_class: string;
  cloud_egress_acknowledged: boolean;
  max_queued: number;
  max_inflight: number;
  max_outstanding_per_owner: number;
  max_retries: number;
  credential_ref: string;
  credential_fingerprint: string | null;
  credential_configured: boolean;
  status: string;
  error_code: string | null;
  provider_calls: string;
  /** ADR-035: retired by policy; retained state is readable, never activatable. */
  retired: boolean;
  retirement_label: string | null;
  settlement_available: boolean;
}

export const OPENROUTER_RETIRED_LABEL = "Retired (ADR-035) — no new requests; existing costs can still be settled";

/** Provider-neutral shared-lane queue bounds (ADR-035). Spending limits live in the NEAR account (#1284). */
export interface InferenceLaneStatus {
  max_queued: number;
  max_inflight: 1;
  max_outstanding_per_owner: number;
  max_retries: number;
}

/** Reads the queue bounds only; any money field an older backend still sends is ignored. */
export function normalizeInferenceLane(value: unknown): InferenceLaneStatus | null {
  const record = recordOf(value);
  if (!record) return null;
  const integer = (field: string, min: number, max: number) => {
    const item = record[field];
    return typeof item === "number" && Number.isSafeInteger(item) && item >= min && item <= max ? item : null;
  };
  const queued = integer("max_queued", 1, 64);
  const owner = integer("max_outstanding_per_owner", 1, 16);
  const retries = integer("max_retries", 0, 2);
  if (queued === null || owner === null || retries === null || record.max_inflight !== 1) return null;
  return { max_queued: queued, max_inflight: 1, max_outstanding_per_owner: owner, max_retries: retries };
}

export const NEAR_TEXT_PROFILE = "near.text";
export const NEAR_TEXT_MODEL = "z-ai/glm-5.3-flash";
export const NEAR_TEXT_API_BASE = "https://cloud-api.near.ai/v1";
export const NEAR_TEXT_DISCLOSURE = "NEAR receives the question in plaintext over HTTPS.";

export interface NearTextSetupInput {
  schema_version: "seraph.near.text.v1";
  enabled: boolean;
  profile_id: typeof NEAR_TEXT_PROFILE;
  model_id: typeof NEAR_TEXT_MODEL;
  api_base: typeof NEAR_TEXT_API_BASE;
  max_output_tokens: number;
  timeout_seconds: number;
  plaintext_provider_egress_acknowledged: boolean;
  api_key?: string;
}

export interface NearTextSetupStatus extends Omit<NearTextSetupInput, "api_key" | "plaintext_provider_egress_acknowledged"> {
  credential_ref: "vault:near_text_api_key";
  credential_fingerprint: string | null;
  plaintext_egress_consent_revision: number | null;
  key_present: boolean;
  consent_current: boolean;
  status: "disabled" | "configuration_required" | "blocked" | "configured";
  reason_code: string | null;
  tls_transport: true;
  tee_verified: false;
  e2ee: false;
  provider_plaintext_disclosure: typeof NEAR_TEXT_DISCLOSURE;
}

export const NEAR_TEE_API_BASE = "https://cloud-api.near.ai/v1";
/** ADR-035 closed text-slot allowlist (catalog read 2026-11-13). */
export const NEAR_TEE_TEXT_MODELS = [
  "z-ai/glm-5.3-flash",
  "Qwen/Qwen3.8-27B",
  "deepseek-ai/DeepSeek-V4.1-Flash-1017",
  "Qwen/Qwen3.6-35B-A3B-FP8",
] as const;
/** ADR-035 closed vision-slot allowlist (text+image input, catalog read 2026-11-13). */
export const NEAR_TEE_VISION_MODELS = [
  "z-ai/glm-5.3-flash",
  "Qwen/Qwen3.8-27B",
  "Qwen/Qwen3-VL-30B-A3B-Instruct",
  "deepseek-ai/DeepSeek-V4.1-Flash-1017",
] as const;
export const NEAR_TEE_SCREENSHOT_DISCLOSURE = "Screenshots are sent to the NEAR gateway in plaintext for analysis. TEE-hosted per NEAR catalog, not verified by Seraph; no end-to-end encryption.";
/** ADR-035 closed embedding-slot allowlist (catalog list read 2026-11-13). */
export const NEAR_TEE_EMBEDDING_MODELS = ["Qwen/Qwen3-Embedding-0.6B"] as const;
export const NEAR_TEE_DISCLOSURE = "TEE-hosted per NEAR catalog, not verified by Seraph; NEAR receives requests in plaintext; no end-to-end encryption.";

export interface NearTeeSlotInput {
  model_id: string;
  enabled: boolean;
  max_input_tokens: number;
  max_output_tokens: number;
  timeout_seconds: number;
  temperature?: number | null;
  /** Background catalog refresh cadence hint in hours (#1178); not an expiry. */
  catalog_ttl_hours: number;
  /** Embedding slot only: inputs per request (1-64). */
  max_batch_size?: number | null;
  plaintext_provider_egress_acknowledged: boolean;
  /** Vision slot only: the separate screenshot purpose consent. */
  screenshot_plaintext_egress_acknowledged?: boolean;
}

export type NearTeeSlotName = "text" | "vision" | "embedding";

export interface NearTeeSetupInput {
  schema_version: "seraph.near.tee.setup.v1";
  api_base: typeof NEAR_TEE_API_BASE;
  /** An omitted slot keeps its stored value; null removes it. */
  slots: { text?: NearTeeSlotInput | null; vision?: NearTeeSlotInput | null; embedding?: NearTeeSlotInput | null };
  api_key?: string;
}

export interface NearTeeCatalogReceipt {
  model_id: string | null;
  checked_at_iso: string | null;
  /** What produced the receipt: "setup_check" (the explicit catalog check). Never expires (#1178). */
  basis?: string | null;
  outcome: "passed" | "failed" | string;
  reason_code: string | null;
  required_cost_microusd: number | null;
  /** NEAR's catalog feature only; not a capability (#1167). */
  structured_outputs?: boolean;
  /** NEAR's `isReady` flag: null when the catalog omits it. */
  is_ready?: boolean | null;
  /** "catalog_ready", "absent_flag_attested" (inferred, #1167) or null. */
  readiness_basis?: string | null;
  /** NEAR's catalog `supportedFeatures` (e.g. "reasoning"). */
  features?: string[];
  /** Catalog prices as decimal strings: USD per million tokens, USD per image. */
  input_price_usd_per_million?: string | null;
  output_price_usd_per_million?: string | null;
  image_price_usd?: string | null;
}

export interface NearTeeCatalogWarning {
  reason_code: string;
  since: string;
  message: string;
}

export interface NearTeeCatalogBackgroundRead {
  last_attempt_at: string | null;
  last_attempt_outcome: "read" | "read_failed" | string | null;
  last_attempt_error: string | null;
}

export interface NearTeeSlotStatus extends Omit<NearTeeSlotInput, "plaintext_provider_egress_acknowledged" | "screenshot_plaintext_egress_acknowledged"> {
  profile_id: string;
  consent_current: boolean;
  status: "disabled" | "configuration_required" | "blocked" | "ready";
  reason_code: string | null;
  catalog_receipt: NearTeeCatalogReceipt | null;
  catalog_receipt_current: boolean;
  /** Newest passing catalog read of this binding: the setup check or a background read (#1178). */
  catalog_last_confirmed_at?: string | null;
  catalog_last_confirmed_basis?: "setup_check" | "background_read" | null;
  /** A background read reported a disqualifying change. Informational: never blocks (#1178). */
  catalog_warning?: NearTeeCatalogWarning | null;
  /** The latest background read attempt. */
  catalog_background_read?: NearTeeCatalogBackgroundRead | null;
  tee_hosted_per_catalog: boolean;
  tee_hosting_label: string | null;
  capability_check_timeout_seconds: number;
  /** Mechanics checks the slot's capability check runs. */
  check_capabilities?: string[];
  /** Embedding slot: the ADR-035 source-evidence gate is still closed. */
  evidence_required?: boolean;
  /** Why structured output is available: "catalog" (vision), "capability_proof" or null (#1167). */
  structured_output_basis?: string | null;
  /** Text slot: "ready" or the reason response_format callers are blocked. */
  structured_output_capability?: string | null;
  /** Text slot: streaming and tool_use check state, "ready" or a reason such as proof_missing:streaming. */
  chat_capabilities?: Record<string, string>;
}

export interface NearTeeEmbeddingReindexJob {
  job_id: string;
  status: string;
  reason_code: string | null;
  live: boolean;
  planned_items: number | null;
  indexed_items: number;
  skipped_existing: number;
  oversize_items: number;
  batches: number;
  spent_microusd: number;
}

export interface NearTeeEmbeddingIndexStatus {
  slot_reason_code: string | null;
  namespace: string | null;
  model: string | null;
  measured_dimension: number | null;
  index_complete: boolean;
  /** Why a once-complete or partial index is not usable (over cap, stale, missing vector). */
  index_reason_code?: string | null;
  recall_mode: "semantic" | "lexical";
  notice: string | null;
  max_items: number;
  job: NearTeeEmbeddingReindexJob | null;
}

export interface NearTeeSetupStatus {
  configured: boolean;
  status: string;
  reason_code: string | null;
  key_present: boolean;
  credential_fingerprint: string | null;
  allowlist: Record<string, string[]>;
  disclosure: string;
  tee_verified: false;
  e2ee: false;
  /** Largest vision timeout the background analysis job can carry (job budget minus billing window and margin). */
  vision_max_timeout_seconds?: number;
  /** Suggested minimum maximum-output for reasoning models (#1167); guidance only. */
  reasoning_recommended_max_output_tokens?: number;
  slots: { text: NearTeeSlotStatus | null; vision?: NearTeeSlotStatus | null; embedding?: NearTeeSlotStatus | null };
  embedding_index?: NearTeeEmbeddingIndexStatus | null;
}

export interface ModelFabricSettingsStatus {
  schema_version: string;
  status: string;
  error_code: string | null;
  /** Whether the stored configuration itself could be read ("ready"); absent on older payloads. */
  configuration_status?: string | null;
  updated_at: string | null;
  profiles: ModelFabricProfileStatus[];
  excluded_profiles: ModelFabricProfileStatus[];
  persisted_profile_ids: string[];
  workload_policies: Array<{
    runtime_path: string;
    egress_class: string;
    cloud_egress_acknowledged: boolean;
    allowed_profile_ids: string[];
    allowed_provider_kinds: string[];
    fallback_allowed: boolean;
  }>;
  defaults: { egress_class: string; fallback_allowed: boolean };
  canary_endpoint: string;
  /** Selectable canary proof lifetime; the backend rejects values above max_seconds. */
  canary_proof_ttl: { default_seconds: number; max_seconds: number };
  openrouter_setup?: OpenRouterSetupStatus | null;
  near_text?: NearTextSetupStatus | null;
  /** Local metadata failure marker; unrelated settings remain usable. */
  near_text_metadata_unavailable?: boolean;
  near_tee?: NearTeeSetupStatus | null;
  near_tee_metadata_unavailable?: boolean;
  /** ADR-040: the operator's own server; absent on a backend without it. */
  own_server?: OwnServerSetupStatus | null;
  /** The backend sent an own-server block this client could not read. */
  own_server_metadata_unavailable?: boolean;
  active_inference_provider?: string | null;
  inference_accounting?: InferenceAccountingStatus | null;
  egress_revision?: number;
  egress_revoked?: boolean;
  /** Provider-neutral lane queue bounds; null when no governed provider was ever configured. */
  inference_lane?: InferenceLaneStatus | null;
  /** NEAR text readiness, independent of the blocked canonical routes. */
  near_text_ready?: boolean;
  /** ADR-035: true unless the backend reports OpenRouter as active. */
  openrouter_retired?: boolean;
  /** Why inference routes are blocked, e.g. openrouter_retired / no_active_provider. */
  inference_block_reason?: string | null;
}

/** One ledger row: what a request cost, or that the provider has not priced it yet. */
export interface InferenceAccountingOperation {
  operation_id: string; job_id: string; owner_id: string; runtime_path: string;
  /** reserved | contact_started | settled | unknown | released */
  state: string; revision: number; period_id: string;
  /** The charge NEAR reported; null until the row is priced. */
  actual_cost_microusd: number | null;
  recovery_reason?: string | null;
  controls?: Array<{ action: string; endpoint: string; method: string; expected_revision: number; job_id: string; operation_id: string }>;
}

/**
 * Spend history (#1284): display only. Seraph keeps no spending limit; NEAR's
 * account does. "unavailable" means the ledger could not be read.
 */
export interface InferenceAccountingStatus {
  status: string;
  period_id?: string;
  /** Settled charges in the current UTC month. */
  spent_microusd?: number;
  /** Requests the provider has not priced yet (``unknown``), counted over all months. */
  unpriced_requests?: number;
  /** False once a ledger mismatch was resealed from current content; it does not return to true. */
  history_verified?: boolean;
  /** When the first resealed mismatch was recorded (ISO timestamp), or null. */
  history_gap_since?: string | null;
  revision?: number;
  deployment_id?: string;
  ledger_digest?: string;
  operations_truncated?: boolean;
  operation_count?: number;
  operations: InferenceAccountingOperation[];
}

export function normalizeInferenceAccounting(value: unknown): InferenceAccountingStatus | null {
  const record = recordOf(value);
  if (!record || typeof record.status !== "string") return null;
  const operations = Array.isArray(record.operations) ? record.operations : [];
  const count = (field: unknown) => (typeof field === "number" && Number.isSafeInteger(field) && field >= 0 ? field : undefined);
  return {
    status: record.status,
    period_id: typeof record.period_id === "string" ? record.period_id : undefined,
    spent_microusd: count(record.spent_microusd),
    unpriced_requests: count(record.unpriced_requests),
    history_verified: record.history_verified === true,
    history_gap_since: typeof record.history_gap_since === "string" && record.history_gap_since.length <= 64
      ? record.history_gap_since : null,
    revision: typeof record.revision === "number" ? record.revision : undefined,
    deployment_id: typeof record.deployment_id === "string" ? record.deployment_id : undefined,
    ledger_digest: typeof record.ledger_digest === "string" ? record.ledger_digest : undefined,
    operations_truncated: record.operations_truncated === true,
    operation_count: count(record.operation_count),
    operations: operations.flatMap((item) => {
      const row = recordOf(item);
      if (!row || typeof row.operation_id !== "string" || typeof row.job_id !== "string" || typeof row.revision !== "number") return [];
      const operationId = row.operation_id;
      const jobId = row.job_id;
      const revision = row.revision;
      return [{ operation_id: operationId, job_id: jobId, owner_id: String(row.owner_id ?? ""),
        runtime_path: String(row.runtime_path ?? ""), state: String(row.state ?? "unknown"), revision,
        period_id: String(row.period_id ?? ""),
        actual_cost_microusd: count(row.actual_cost_microusd) ?? null,
        recovery_reason: typeof row.recovery_reason === "string" ? row.recovery_reason : null,
        controls: Array.isArray(row.controls) ? row.controls.flatMap((entry) => {
          const control = recordOf(entry);
          if (!control || control.action !== "settle" || control.endpoint !== "/api/settings/model-fabric/accounting/settle" || control.method !== "POST" || control.operation_id !== operationId || control.job_id !== jobId || control.expected_revision !== revision) return [];
          return [{ action: "settle", endpoint: control.endpoint, method: "POST", expected_revision: revision,
            job_id: jobId, operation_id: operationId }];
        }) : [],
      }];
    }),
  };
}

export interface ModelFabricCanaryResult {
  profile_id: string;
  capability: string;
  outcome: string;
  error_code: string | null;
  proof: {
    proof_hash: string;
    profile_id: string;
    model: string;
    adapter: string;
    capability: string;
    outcome: string;
    checked_at: string;
    expires_at: string;
    proven_value: string | number;
  } | null;
  receipt_persistence: string;
  proof_persistence: string;
}

const MODEL_FABRIC_STORAGE_KEY = "seraph.settings.modelFabric.v1";

export function isSuccessfulModelFabricOutcome(value: string | null | undefined): boolean {
  return value === "succeeded" || value === "passed";
}

export function isGreenModelFabricCanary(value: ModelFabricCanaryResult | null): boolean {
  return Boolean(
    value
    && value.outcome === "passed"
    && value.proof
    && value.receipt_persistence === "persisted"
    && value.proof_persistence === "persisted",
  );
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function stringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

export function normalizeNearTextSetup(value: unknown): NearTextSetupStatus | null {
  const row = recordOf(value);
  const integer = (field: string, min: number, max: number) => typeof row?.[field] === "number"
    && Number.isSafeInteger(row[field]) && (row[field] as number) >= min && (row[field] as number) <= max;
  if (!row || row.schema_version !== "seraph.near.text.v1" || row.profile_id !== NEAR_TEXT_PROFILE
    || row.model_id !== NEAR_TEXT_MODEL || row.api_base !== NEAR_TEXT_API_BASE
    || typeof row.enabled !== "boolean" || !integer("max_output_tokens", 1, 1024)
    || typeof row.timeout_seconds !== "number" || !Number.isFinite(row.timeout_seconds)
    || row.timeout_seconds < 1 || row.timeout_seconds > 45
    || row.credential_ref !== "vault:near_text_api_key" || typeof row.key_present !== "boolean"
    || typeof row.consent_current !== "boolean"
    || !["disabled", "configuration_required", "blocked", "configured"].includes(String(row.status))
    || !(row.credential_fingerprint === null || typeof row.credential_fingerprint === "string")
    || !(row.plaintext_egress_consent_revision === null || integer("plaintext_egress_consent_revision", 1, Number.MAX_SAFE_INTEGER))
    || !(row.reason_code === null || typeof row.reason_code === "string")
    || row.tls_transport !== true || row.tee_verified !== false || row.e2ee !== false
    || row.provider_plaintext_disclosure !== NEAR_TEXT_DISCLOSURE) return null;
  // Whitelist read-only metadata so a secret accidentally returned by GET cannot
  // enter the retained settings cache or become a subsequent PUT field.
  return {
    schema_version: "seraph.near.text.v1", enabled: row.enabled,
    profile_id: NEAR_TEXT_PROFILE, model_id: NEAR_TEXT_MODEL, api_base: NEAR_TEXT_API_BASE,
    max_output_tokens: row.max_output_tokens as number, timeout_seconds: row.timeout_seconds,
    credential_ref: "vault:near_text_api_key",
    credential_fingerprint: row.credential_fingerprint as string | null,
    plaintext_egress_consent_revision: row.plaintext_egress_consent_revision as number | null,
    key_present: row.key_present, consent_current: row.consent_current,
    status: row.status as NearTextSetupStatus["status"], reason_code: row.reason_code as string | null,
    tls_transport: true, tee_verified: false, e2ee: false, provider_plaintext_disclosure: NEAR_TEXT_DISCLOSURE,
  };
}

function decimalText(value: unknown): string | null {
  return typeof value === "string" && /^\d{1,20}(?:\.\d{1,40})?$/.test(value) ? value : null;
}

function normalizeNearTeeSlot(value: unknown, slotName: NearTeeSlotName = "text"): NearTeeSlotStatus | null {
  const row = recordOf(value);
  const integer = (field: string, min: number, max: number) => typeof row?.[field] === "number"
    && Number.isSafeInteger(row[field]) && (row[field] as number) >= min && (row[field] as number) <= max;
  if (!row || typeof row.model_id !== "string" || typeof row.enabled !== "boolean"
    || !integer("max_input_tokens", 1, 1_048_576) || !integer("max_output_tokens", 1, 65_536)
    || typeof row.timeout_seconds !== "number"
    || !integer("catalog_ttl_hours", 1, 24) || typeof row.consent_current !== "boolean"
    || !["disabled", "configuration_required", "blocked", "ready"].includes(String(row.status))) return null;
  const receipt = recordOf(row.catalog_receipt);
  const text = (field: unknown) => (typeof field === "string" ? field : null);
  return {
    model_id: row.model_id, enabled: row.enabled, max_input_tokens: row.max_input_tokens as number,
    max_output_tokens: row.max_output_tokens as number, timeout_seconds: row.timeout_seconds,
    temperature: typeof row.temperature === "number" ? row.temperature : null,
    catalog_ttl_hours: row.catalog_ttl_hours as number, profile_id: "near_tee." + slotName,
    consent_current: row.consent_current, status: row.status as NearTeeSlotStatus["status"],
    reason_code: text(row.reason_code),
    catalog_receipt: receipt ? { model_id: text(receipt.model_id), checked_at_iso: text(receipt.checked_at_iso),
      basis: text(receipt.basis), outcome: String(receipt.outcome ?? "unknown"),
      reason_code: text(receipt.reason_code),
      required_cost_microusd: typeof receipt.required_cost_microusd === "number" ? receipt.required_cost_microusd : null,
      structured_outputs: receipt.structured_outputs === true,
      is_ready: typeof receipt.is_ready === "boolean" ? receipt.is_ready : null,
      readiness_basis: receipt.readiness_basis === "catalog_ready" || receipt.readiness_basis === "absent_flag_attested"
        ? receipt.readiness_basis : null,
      features: stringArray(receipt.features),
      input_price_usd_per_million: decimalText(receipt.input_price_usd_per_million),
      output_price_usd_per_million: decimalText(receipt.output_price_usd_per_million),
      image_price_usd: decimalText(receipt.image_price_usd) } : null,
    catalog_receipt_current: row.catalog_receipt_current === true,
    catalog_last_confirmed_at: text(row.catalog_last_confirmed_at),
    catalog_last_confirmed_basis: row.catalog_last_confirmed_basis === "setup_check"
      || row.catalog_last_confirmed_basis === "background_read" ? row.catalog_last_confirmed_basis : null,
    catalog_warning: (() => {
      const warning = recordOf(row.catalog_warning);
      return warning && typeof warning.reason_code === "string" && typeof warning.since === "string"
        && typeof warning.message === "string"
        ? { reason_code: warning.reason_code, since: warning.since, message: warning.message } : null;
    })(),
    catalog_background_read: (() => {
      const read = recordOf(row.catalog_background_read);
      return read ? { last_attempt_at: text(read.last_attempt_at), last_attempt_outcome: text(read.last_attempt_outcome),
        last_attempt_error: text(read.last_attempt_error) } : null;
    })(),
    tee_hosted_per_catalog: row.tee_hosted_per_catalog === true,
    tee_hosting_label: text(row.tee_hosting_label),
    capability_check_timeout_seconds: integer("capability_check_timeout_seconds", 1, 180)
      ? row.capability_check_timeout_seconds as number : 46,
    max_batch_size: integer("max_batch_size", 1, 64) ? row.max_batch_size as number : null,
    check_capabilities: stringArray(row.check_capabilities).filter(item => ["text", "vision", "structured_output", "embedding", "health", "latency_ms"].includes(item)),
    evidence_required: row.evidence_required === true,
    structured_output_basis: row.structured_output_basis === "catalog" || row.structured_output_basis === "capability_proof"
      ? row.structured_output_basis : null,
    structured_output_capability: text(row.structured_output_capability),
    chat_capabilities: (() => {
      const raw = recordOf(row.chat_capabilities);
      const out: Record<string, string> = {};
      for (const name of ["streaming", "tool_use"]) if (typeof raw?.[name] === "string") out[name] = raw[name] as string;
      return out;
    })(),
  };
}

function normalizeEmbeddingIndex(value: unknown): NearTeeEmbeddingIndexStatus | null {
  const row = recordOf(value);
  if (!row) return null;
  const text = (field: unknown) => (typeof field === "string" ? field : null);
  const count = (field: unknown) => (typeof field === "number" && Number.isSafeInteger(field) && field >= 0 ? field : 0);
  const job = recordOf(row.job);
  return {
    slot_reason_code: text(row.slot_reason_code), namespace: text(row.namespace), model: text(row.model),
    measured_dimension: typeof row.measured_dimension === "number" ? row.measured_dimension : null,
    index_complete: row.index_complete === true, index_reason_code: text(row.index_reason_code),
    // Anything but an explicit, complete semantic projection is lexical.
    recall_mode: row.recall_mode === "semantic" && row.index_complete === true ? "semantic" : "lexical",
    notice: text(row.notice), max_items: count(row.max_items) || 10_000,
    job: job && typeof job.job_id === "string" ? {
      job_id: job.job_id, status: String(job.status ?? "unknown"), reason_code: text(job.reason_code),
      live: job.live === true, planned_items: typeof job.planned_items === "number" ? job.planned_items : null,
      indexed_items: count(job.indexed_items), skipped_existing: count(job.skipped_existing),
      oversize_items: count(job.oversize_items), batches: count(job.batches), spent_microusd: count(job.spent_microusd),
    } : null,
  };
}

export function normalizeNearTeeSetup(value: unknown): NearTeeSetupStatus | null {
  const row = recordOf(value);
  if (!row || row.tee_verified !== false || row.e2ee !== false || typeof row.key_present !== "boolean"
    || typeof row.status !== "string") return null;
  const slots = recordOf(row.slots);
  const allowlist = recordOf(row.allowlist);
  // Whitelist read-only metadata; credential values never enter the cache.
  return {
    configured: row.configured === true, status: row.status,
    reason_code: typeof row.reason_code === "string" ? row.reason_code : null,
    key_present: row.key_present,
    credential_fingerprint: typeof row.credential_fingerprint === "string" ? row.credential_fingerprint : null,
    allowlist: { text: stringArray(allowlist?.text).filter(model => (NEAR_TEE_TEXT_MODELS as readonly string[]).includes(model)),
      vision: stringArray(allowlist?.vision).filter(model => (NEAR_TEE_VISION_MODELS as readonly string[]).includes(model)),
      embedding: stringArray(allowlist?.embedding).filter(model => (NEAR_TEE_EMBEDDING_MODELS as readonly string[]).includes(model)) },
    disclosure: NEAR_TEE_DISCLOSURE, tee_verified: false, e2ee: false,
    vision_max_timeout_seconds: typeof row.vision_max_timeout_seconds === "number" && Number.isFinite(row.vision_max_timeout_seconds)
      && row.vision_max_timeout_seconds >= 1 && row.vision_max_timeout_seconds <= 120 ? row.vision_max_timeout_seconds : undefined,
    reasoning_recommended_max_output_tokens: typeof row.reasoning_recommended_max_output_tokens === "number"
      && Number.isSafeInteger(row.reasoning_recommended_max_output_tokens)
      && row.reasoning_recommended_max_output_tokens >= 1 && row.reasoning_recommended_max_output_tokens <= 65_536
      ? row.reasoning_recommended_max_output_tokens : undefined,
    slots: { text: slots?.text == null ? null : normalizeNearTeeSlot(slots.text, "text"),
      vision: slots?.vision == null ? null : normalizeNearTeeSlot(slots.vision, "vision"),
      embedding: slots?.embedding == null ? null : normalizeNearTeeSlot(slots.embedding, "embedding") },
    embedding_index: normalizeEmbeddingIndex(row.embedding_index),
  };
}

function normalizeOpenRouterSetup(value: unknown): OpenRouterSetupStatus | null {
  const record = recordOf(value);
  // Legacy migration and purpose consent belong to the backend. Never infer a
  // new purpose from cached v1 metadata or a partially returned route.
  const rawRoutes = recordOf(record?.routes);
  if (!record || !["seraph.openrouter.setup.v2", "seraph.openrouter.setup.v3"].includes(String(record.schema_version)) || !rawRoutes) return null;
  const rawStatuses = recordOf(record.slot_statuses);
  const routes = {} as OpenRouterSetupStatus["routes"];
  const slot_statuses = {} as OpenRouterSetupStatus["slot_statuses"];
  const slots: OpenRouterOptionalPurpose[] = record.schema_version === "seraph.openrouter.setup.v3" ? ["text", "vision", "embedding", "audio"] : ["text", "vision", "embedding"];
  for (const slot of slots) {
    const route = recordOf(rawRoutes[slot]);
    if (rawRoutes[slot] != null && (!route || typeof route.model_id !== "string"
      || typeof route.enabled !== "boolean" || !Array.isArray(route.capabilities)
      || !Array.isArray(route.allowed_upstreams)
      || !["temperature", "max_output_tokens", "timeout_seconds"].every(
        (field) => typeof route[field] === "number" && Number.isFinite(route[field]),
      ) || typeof route.zero_data_retention !== "boolean")) return null;
    const rawState = recordOf(rawStatuses?.[slot]) ?? route;
    const state: OpenRouterSlotStatus = {
      status: rawState?.status === "ready" || rawState?.status === "configuration_required" || rawState?.status === "retired" ? rawState.status : "blocked",
      error_code: typeof rawState?.error_code === "string" ? rawState.error_code : rawState ? null : "slot_metadata_unavailable",
      proof_expires_at: typeof rawState?.proof_expires_at === "string" ? rawState.proof_expires_at : null,
      proof_reason: typeof rawState?.proof_reason === "string" ? rawState.proof_reason : null,
    };
    slot_statuses[slot] = state;
    routes[slot] = route ? {
      model_id: route.model_id as string,
      enabled: route.enabled as boolean,
      capabilities: stringArray(route.capabilities),
      allowed_upstreams: stringArray(route.allowed_upstreams),
      temperature: route.temperature as number,
      max_output_tokens: route.max_output_tokens as number,
      timeout_seconds: route.timeout_seconds as number,
      zero_data_retention: route.zero_data_retention as boolean,
      context_window_tokens: typeof route.context_window_tokens === "number" && Number.isSafeInteger(route.context_window_tokens)
        ? route.context_window_tokens
        : null,
      ...state,
    } : null;
  }
  return {
    schema_version: record.schema_version as OpenRouterSetupStatus["schema_version"],
    profile_id: typeof record.profile_id === "string" ? record.profile_id : "openrouter",
    api_base: typeof record.api_base === "string" ? record.api_base : "",
    provider_kind: typeof record.provider_kind === "string" ? record.provider_kind : "openrouter",
    routes,
    slot_statuses,
    allow_fallbacks: record.allow_fallbacks === true,
    require_parameters: record.require_parameters !== false,
    data_collection: typeof record.data_collection === "string" ? record.data_collection : "unknown",
    data_retention_policy: typeof record.data_retention_policy === "string" ? record.data_retention_policy : "unknown",
    egress_class: typeof record.egress_class === "string" ? record.egress_class : "unknown",
    cloud_egress_acknowledged: record.cloud_egress_acknowledged === true,
    max_queued: typeof record.max_queued === "number" ? record.max_queued : 64,
    max_inflight: typeof record.max_inflight === "number" ? record.max_inflight : 1,
    max_outstanding_per_owner: typeof record.max_outstanding_per_owner === "number"
      ? record.max_outstanding_per_owner
      : 16,
    max_retries: typeof record.max_retries === "number" ? record.max_retries : 2,
    credential_ref: typeof record.credential_ref === "string" ? record.credential_ref : "vault:openrouter_api_key",
    credential_fingerprint: typeof record.credential_fingerprint === "string"
      ? record.credential_fingerprint
      : null,
    credential_configured: record.credential_configured === true,
    status: typeof record.status === "string" ? record.status : "configuration_required",
    error_code: typeof record.error_code === "string" ? record.error_code : null,
    provider_calls: typeof record.provider_calls === "string" ? record.provider_calls : "manual_canary_only",
    retired: record.retired === true || record.status === "retired",
    retirement_label: typeof record.retirement_label === "string" ? record.retirement_label : null,
    settlement_available: record.settlement_available !== false,
  };
}

function normalizeProfile(value: unknown): ModelFabricProfileStatus | null {
  const record = recordOf(value);
  if (!record || typeof record.id !== "string" || typeof record.model !== "string") return null;
  return {
    id: record.id,
    provider_kind: typeof record.provider_kind === "string" ? record.provider_kind : "unknown",
    model: record.model,
    api_base: typeof record.api_base === "string" ? record.api_base : "",
    enabled: record.enabled === true,
    secret_configured: record.secret_configured === true,
    missing_secret: record.missing_secret === true,
    capabilities: stringArray(record.capabilities),
    transport_adapter: typeof record.transport_adapter === "string" ? record.transport_adapter : "unknown",
    cost_source: typeof record.cost_source === "string" ? record.cost_source : null,
    cost_source_updated_at: typeof record.cost_source_updated_at === "number" ? record.cost_source_updated_at : null,
    model_fabric_eligible: record.model_fabric_eligible === true,
    model_fabric_exclusion_reason: typeof record.model_fabric_exclusion_reason === "string"
      ? record.model_fabric_exclusion_reason
      : null,
    routable: record.routable === true,
    non_routable_reasons: stringArray(record.non_routable_reasons),
    canary_timeout_seconds: typeof record.canary_timeout_seconds === "number"
      ? record.canary_timeout_seconds
      : 10,
  };
}

function normalizeAttempt(value: unknown): ModelFabricAttempt | null {
  const record = recordOf(value);
  if (!record || typeof record.profile_id !== "string" || typeof record.model !== "string") return null;
  return {
    profile_id: record.profile_id,
    model: record.model,
    adapter: typeof record.adapter === "string" ? record.adapter : "unknown",
    destination_class: typeof record.destination_class === "string" ? record.destination_class : "unknown",
    outcome: typeof record.outcome === "string" ? record.outcome : "unknown",
    latency_ms: typeof record.latency_ms === "number" ? record.latency_ms : 0,
  };
}

function normalizeSuccess(value: unknown): ModelFabricSuccess | null {
  const record = recordOf(value);
  if (!record || typeof record.profile_id !== "string" || typeof record.model !== "string") return null;
  return {
    profile_id: record.profile_id,
    model: record.model,
    adapter: typeof record.adapter === "string" ? record.adapter : "unknown",
    receipt_id: typeof record.receipt_id === "string" ? record.receipt_id : "",
    finished_at: typeof record.finished_at === "string" ? record.finished_at : "",
  };
}

function normalizeWorkload(value: unknown): ModelFabricWorkloadStatus | null {
  const record = recordOf(value);
  if (!record) return null;
  return {
    selected: normalizeAttempt(record.selected),
    attempted: normalizeAttempt(record.attempted),
    attempt_count: typeof record.attempt_count === "number" ? record.attempt_count : 0,
    last_outcome: typeof record.last_outcome === "string" ? record.last_outcome : null,
    fallback_used: typeof record.fallback_used === "boolean" ? record.fallback_used : null,
    fallback_reason_code: typeof record.fallback_reason_code === "string" ? record.fallback_reason_code : null,
    degradation_codes: stringArray(record.degradation_codes),
    succeeded: normalizeSuccess(record.succeeded),
    persistence: typeof record.persistence === "string" ? record.persistence : "unknown",
    persistence_error_code: typeof record.persistence_error_code === "string" ? record.persistence_error_code : null,
    receipt_persistence_degraded: typeof record.receipt_persistence_degraded === "boolean"
      ? record.receipt_persistence_degraded
      : null,
    last_workload: typeof record.last_workload === "string" ? record.last_workload : null,
    last_content_origins: stringArray(record.last_content_origins),
  };
}

function normalizeRouteSpecs(value: unknown): Record<string, ModelFabricRouteSpec> {
  const specs: Record<string, ModelFabricRouteSpec> = {};
  Object.entries(recordOf(value) ?? {}).forEach(([path, item]) => {
    const spec = recordOf(item);
    if (!spec || typeof spec.workload !== "string" || typeof spec.content_origin !== "string"
      || typeof spec.task_class !== "string") return;
    specs[path] = {
      workload: spec.workload,
      content_origin: spec.content_origin,
      task_class: spec.task_class,
      replaces: typeof spec.replaces === "string" ? spec.replaces : null,
    };
  });
  return specs;
}

export function normalizeModelFabricRuntime(value: unknown): ModelFabricRuntimeStatus | null {
  const record = recordOf(value);
  if (!record || typeof record.status !== "string") return null;
  const topology = recordOf(record.topology);
  const workloadRecord = recordOf(record.workloads) ?? {};
  const runtimePathRecord = recordOf(record.runtime_paths) ?? {};
  const workloads: Record<string, ModelFabricWorkloadStatus> = {};
  const runtime_paths: Record<string, ModelFabricWorkloadStatus> = {};
  Object.entries(workloadRecord).forEach(([key, item]) => {
    const workload = normalizeWorkload(item);
    if (workload) workloads[key] = workload;
  });
  Object.entries(runtimePathRecord).forEach(([key, item]) => {
    const runtimePath = normalizeWorkload(item);
    if (runtimePath) runtime_paths[key] = runtimePath;
  });
  return {
    status: record.status,
    configuration_status: typeof record.configuration_status === "string" ? record.configuration_status : "unknown",
    configuration_error: typeof record.configuration_error === "string" ? record.configuration_error : null,
    configured_chat_profile: typeof record.configured_chat_profile === "string" ? record.configured_chat_profile : "",
    profiles: Array.isArray(record.profiles)
      ? record.profiles.flatMap((item) => normalizeProfile(item) ?? [])
      : [],
    excluded_profiles: Array.isArray(record.excluded_profiles)
      ? record.excluded_profiles.flatMap((item) => normalizeProfile(item) ?? [])
      : [],
    proofs: Array.isArray(record.proofs) ? record.proofs.flatMap((item) => {
      const proof = recordOf(item);
      if (!proof || typeof proof.profile_id !== "string" || typeof proof.capability !== "string") return [];
      return [{
        profile_id: proof.profile_id,
        capability: proof.capability,
        status: typeof proof.status === "string" ? proof.status : "unknown",
        outcome: typeof proof.outcome === "string" ? proof.outcome : null,
        checked_at: typeof proof.checked_at === "string" ? proof.checked_at : null,
        expires_at: typeof proof.expires_at === "string" ? proof.expires_at : null,
      }];
    }) : [],
    topology: {
      text: stringArray(topology?.text),
      vlm: stringArray(topology?.vlm),
    },
    runtime_paths,
    workloads,
    route_specs: normalizeRouteSpecs(record.route_specs),
    openrouter_setup: normalizeOpenRouterSetup(record.openrouter_setup),
  };
}

export function normalizeModelFabricSettings(value: unknown): ModelFabricSettingsStatus | null {
  const record = recordOf(value);
  if (!record || typeof record.schema_version !== "string" || typeof record.status !== "string") return null;
  const defaults = recordOf(record.defaults);
  const policies = Array.isArray(record.workload_policies) ? record.workload_policies : [];
  const nearText = normalizeNearTextSetup(record.near_text);
  const nearTee = normalizeNearTeeSetup(record.near_tee);
  const ownServer = normalizeOwnServerSetup(record.own_server);
  return {
    schema_version: record.schema_version,
    status: record.status,
    error_code: typeof record.error_code === "string" ? record.error_code : null,
    configuration_status: typeof record.configuration_status === "string" ? record.configuration_status : null,
    updated_at: typeof record.updated_at === "string" ? record.updated_at : null,
    profiles: Array.isArray(record.profiles)
      ? record.profiles.flatMap((item) => normalizeProfile(item) ?? [])
      : [],
    excluded_profiles: Array.isArray(record.excluded_profiles)
      ? record.excluded_profiles.flatMap((item) => normalizeProfile(item) ?? [])
      : [],
    persisted_profile_ids: stringArray(record.persisted_profile_ids),
    workload_policies: policies.flatMap((item) => {
      const policy = recordOf(item);
      if (!policy || typeof policy.runtime_path !== "string") return [];
      return [{
        runtime_path: policy.runtime_path,
        egress_class: typeof policy.egress_class === "string" ? policy.egress_class : "unknown",
        cloud_egress_acknowledged: policy.cloud_egress_acknowledged === true,
        allowed_profile_ids: stringArray(policy.allowed_profile_ids),
        allowed_provider_kinds: stringArray(policy.allowed_provider_kinds),
        fallback_allowed: policy.fallback_allowed === true,
      }];
    }),
    defaults: {
      egress_class: typeof defaults?.egress_class === "string" ? defaults.egress_class : "unknown",
      fallback_allowed: defaults?.fallback_allowed === true,
    },
    canary_endpoint: typeof record.canary_endpoint === "string"
      ? record.canary_endpoint
      : "/api/settings/model-fabric/canary",
    canary_proof_ttl: normalizeProofTtl(record.canary_proof_ttl),
    openrouter_setup: normalizeOpenRouterSetup(record.openrouter_setup),
    near_text: nearText,
    near_text_metadata_unavailable: record.near_text_metadata_unavailable === true || (record.near_text != null && !nearText),
    near_tee: nearTee,
    near_tee_metadata_unavailable: record.near_tee != null && !nearTee,
    own_server: ownServer,
    own_server_metadata_unavailable: record.own_server != null && !ownServer,
    active_inference_provider: typeof record.active_inference_provider === "string" ? record.active_inference_provider : null,
    inference_accounting: normalizeInferenceAccounting(record.inference_accounting),
    egress_revision: typeof record.egress_revision === "number" ? record.egress_revision : undefined,
    egress_revoked: record.egress_revoked === true,
    inference_lane: normalizeInferenceLane(record.inference_lane),
    near_text_ready: record.near_text_ready === true,
    // Fail closed: only an explicit "active" report un-retires the UI.
    openrouter_retired: recordOf(recordOf(record.provider_retirement)?.openrouter)?.state !== "active",
    inference_block_reason: typeof record.inference_block_reason === "string" ? record.inference_block_reason : null,
  };
}

/**
 * Compact chat-route proof posture for the composer meta line, e.g.
 * "PROOFS 5H LEFT", "PROOF EXPIRED: HEALTH" or "PROOF FAILED: TOOL USE". Null when no text-route proof
 * metadata exists (legacy or unconfigured deployments).
 */
export function textRouteProofLabel(runtime: ModelFabricRuntimeStatus | null | undefined, now = Date.now()): string | null {
  const proofs = runtime?.proofs.filter((proof) => proof.profile_id === "openrouter.text") ?? [];
  if (!proofs.length) return null;
  const capability = (value: string) => value.replace(/_/g, " ").toUpperCase();
  // A failed canary needs a different fix than a missing one (check the
  // model, upstream or timeout before proving again), so name it.
  const failed = proofs.find((proof) => proof.status === "failed");
  if (failed) return "PROOF FAILED: " + capability(failed.capability);
  const expired = proofs.find((proof) => proof.status === "stale");
  if (expired) return "PROOF EXPIRED: " + capability(expired.capability);
  const missing = proofs.find((proof) => proof.status !== "fresh");
  if (missing) return "PROOF MISSING: " + capability(missing.capability);
  const expiries = proofs.map((proof) => (proof.expires_at ? Date.parse(proof.expires_at) : Number.NaN)).filter(Number.isFinite);
  if (!expiries.length) return null;
  const remainingMs = Math.min(...expiries) - now;
  if (remainingMs <= 0) return "PROOF EXPIRED";
  const minutes = Math.floor(remainingMs / 60_000);
  return "PROOFS " + (minutes >= 60 ? Math.floor(minutes / 60) + "H" : Math.max(minutes, 1) + "M") + " LEFT";
}

export const DEFAULT_PROOF_TTL_SECONDS = 3600;
export const MAX_PROOF_TTL_SECONDS = 86_400;

function normalizeProofTtl(value: unknown): { default_seconds: number; max_seconds: number } {
  const record = recordOf(value);
  const max = typeof record?.max_seconds === "number" && Number.isSafeInteger(record.max_seconds)
    && record.max_seconds >= 60 && record.max_seconds <= MAX_PROOF_TTL_SECONDS ? record.max_seconds : DEFAULT_PROOF_TTL_SECONDS;
  const fallback = Math.min(DEFAULT_PROOF_TTL_SECONDS, max);
  const preferred = typeof record?.default_seconds === "number" && Number.isSafeInteger(record.default_seconds)
    && record.default_seconds >= 60 && record.default_seconds <= max ? record.default_seconds : fallback;
  return { default_seconds: preferred, max_seconds: max };
}

/** Whole-dollar or cent input to integer micro-USD; null when invalid. */
export function dollarsToMicrousd(value: string): number | null {
  const trimmed = value.trim();
  if (!/^\d+(\.\d{1,6})?$/.test(trimmed)) return null;
  const [whole, fraction = ""] = trimmed.split(".");
  const micro = Number(whole) * 1_000_000 + Number(fraction.padEnd(6, "0"));
  return Number.isSafeInteger(micro) ? micro : null;
}

export function microusdToDollars(value: number): string {
  const whole = Math.trunc(value / 1_000_000);
  const fraction = String(value % 1_000_000).padStart(6, "0").replace(/0+$/, "");
  return fraction ? whole + "." + fraction : String(whole);
}

export function normalizeModelFabricCanary(value: unknown): ModelFabricCanaryResult | null {
  const record = recordOf(value);
  if (!record || typeof record.profile_id !== "string" || typeof record.capability !== "string") return null;
  const proof = recordOf(record.proof);
  return {
    profile_id: record.profile_id,
    capability: record.capability,
    outcome: typeof record.outcome === "string" ? record.outcome : "unknown",
    error_code: typeof record.error_code === "string" ? record.error_code : null,
    proof: proof && typeof proof.proof_hash === "string" ? {
      proof_hash: proof.proof_hash,
      profile_id: typeof proof.profile_id === "string" ? proof.profile_id : record.profile_id,
      model: typeof proof.model === "string" ? proof.model : "",
      adapter: typeof proof.adapter === "string" ? proof.adapter : "unknown",
      capability: typeof proof.capability === "string" ? proof.capability : record.capability,
      outcome: typeof proof.outcome === "string" ? proof.outcome : "unknown",
      checked_at: typeof proof.checked_at === "string" ? proof.checked_at : "",
      expires_at: typeof proof.expires_at === "string" ? proof.expires_at : "",
      proven_value: typeof proof.proven_value === "number" || typeof proof.proven_value === "string"
        ? proof.proven_value
        : "unknown",
    } : null,
    receipt_persistence: typeof record.receipt_persistence === "string" ? record.receipt_persistence : "unknown",
    proof_persistence: typeof record.proof_persistence === "string" ? record.proof_persistence : "unknown",
  };
}

export function loadRetainedModelFabricSettings(): ModelFabricSettingsStatus | null {
  if (typeof window === "undefined") return null;
  try {
    const stored = window.localStorage.getItem(MODEL_FABRIC_STORAGE_KEY);
    return stored ? normalizeModelFabricSettings(JSON.parse(stored)) : null;
  } catch {
    return null;
  }
}

export function retainModelFabricSettings(value: ModelFabricSettingsStatus): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(MODEL_FABRIC_STORAGE_KEY, JSON.stringify(normalizeModelFabricSettings(value)));
  } catch {
    // Retention is best effort; the live settings endpoint remains authoritative.
  }
}

/** Basis and last confirmation of a passing NEAR TEE setup receipt (#1178): no expiry. */
export function catalogBasisText(slot: NearTeeSlotStatus | null | undefined): string {
  const readable = (value: string) => value.replace(/_/g, " ");
  const receipt = slot?.catalog_receipt;
  const setup = `Catalog basis: setup check at ${receipt?.checked_at_iso ?? "unknown time"}`;
  const confirmed = slot?.catalog_last_confirmed_at
    ? ` · last confirmed ${slot.catalog_last_confirmed_at}${slot.catalog_last_confirmed_basis === "background_read" ? " (background read)" : ""}`
    : "";
  const read = slot?.catalog_background_read?.last_attempt_outcome === "read_failed"
    ? ` · latest background read failed (${readable(slot.catalog_background_read.last_attempt_error ?? "unknown")}); the last confirmation stays in force`
    : "";
  return setup + confirmed + read + ". Stays valid until the model or slot settings change.";
}

// ---- ADR-040: the operator's own model server
//
// Mirrors backend/src/api/model_fabric_settings.py (`_own_server_setup_status`,
// `run_own_server_check`, the own-server canary reply, `OwnServerSetupInput`)
// and backend/src/model_fabric/retirement.py (`OWN_SERVER_SLOT_LABELS`). No
// field is invented here: anything else the backend sends is dropped, so a
// secret it might return by mistake never enters the retained cache.

export type OwnServerSlotName = "text" | "vision" | "embedding";
export type OwnServerProviderChoice = "near_tee" | "own_server";
export const OWN_SERVER_SLOTS: readonly OwnServerSlotName[] = ["text", "vision", "embedding"];
/** Slots the backend can move to the operator's server today (`OWN_SERVER_IMPLEMENTED_SLOTS`). */
export const OWN_SERVER_IMPLEMENTED_SLOTS: readonly OwnServerSlotName[] = ["text", "vision", "embedding"];
/** What a slot's own-server Test can ask for (the canary `capability`). */
export type OwnServerTestCapability = "text" | "vision" | "structured_output" | "embedding";

/** `OwnServerSlotInput` bounds. */
export const OWN_SERVER_LIMITS = {
  maxInputTokens: 2_097_152, maxOutputTokens: 131_072, minTimeoutSeconds: 1, maxTimeoutSeconds: 600,
  defaultTimeoutSeconds: 120, maxTemperature: 2, maxBaseUrlLength: 512, maxKeyLength: 512,
  /** Embedding slot: inputs per request (`max_batch_size`). */
  maxBatchSize: 64, defaultBatchSize: 16,
} as const;
/** The canary endpoint's own timeout cap (`_MAX_CANARY_TIMEOUT_SECONDS`): Test waits at most this long. */
export const OWN_SERVER_TEST_MAX_SECONDS = 180;

export interface OwnServerSlotStatus {
  model_id: string;
  enabled: boolean;
  max_input_tokens: number;
  max_output_tokens: number;
  timeout_seconds: number;
  temperature: number | null;
  provider: OwnServerProviderChoice;
  profile_id: string;
  status: "not_selected" | "ready" | "blocked";
  reason_code: string | null;
  reason_label: string | null;
  consent_current: boolean;
  /** The honest label for this slot, or null when it did not read as one. */
  label: string | null;
  /** Embedding slot: inputs per request; null for the other slots. */
  max_batch_size: number | null;
  /** Embedding slot: the current passing Test (bound to endpoint revision, model and profile; never expires by age). */
  test: OwnServerSlotTest | null;
  /** True for the embedding slot until a passing Test exists for its current binding. */
  test_required: boolean;
  /** Vision slot: how structured answers are asked for; null for the other slots. */
  structured_output: OwnServerStructuredOutput | null;
}

export interface OwnServerSlotTest {
  dimension: number | null;
  checked_at: string;
  response_model: string | null;
}

export interface OwnServerStructuredOutput {
  /** json_schema only after a passing structured-output check for the exact profile; otherwise strictly validated prompt JSON. */
  mode: "json_schema" | "prompt_json";
  checked_at: string | null;
}

/** Where a re-index sends memory text (`destination` of the own-server re-index status). */
export interface OwnServerEmbeddingDestination {
  provider: "own_server";
  host: string;
  endpoint_revision: number;
  /** Sent back as `memory_egress_destination` when the operator starts a re-index. */
  id: string;
  /** The honest embedding label, e.g. "Your own server — memory text is sent unencrypted to gpu-host". */
  label: string;
}

/** The re-index status when the embedding slot runs on the operator's server. */
export interface OwnServerEmbeddingIndexStatus extends NearTeeEmbeddingIndexStatus {
  provider: "own_server";
  /** Null when the destination could not be read as an honest one; no re-index can then start. */
  destination: OwnServerEmbeddingDestination | null;
}

export interface OwnServerEndpointStatus {
  revision: number;
  checked_at: string;
  addresses: string[];
  models: string[];
  models_dropped: number;
  address_changed: boolean;
}

export interface OwnServerSetupStatus {
  status: "not_configured" | "configured" | "ready" | "blocked";
  reason_code: string | null;
  reason_label: string | null;
  base_url: string | null;
  host: string | null;
  scheme: "http" | "https" | null;
  label: string | null;
  key_present: boolean;
  credential_fingerprint: string | null;
  slot_providers: Record<OwnServerSlotName, OwnServerProviderChoice>;
  slots: Partial<Record<OwnServerSlotName, OwnServerSlotStatus>>;
  /** The checked record of the saved address, or null when it has none. */
  endpoint: OwnServerEndpointStatus | null;
  cost_label: string | null;
  /** Present when the embedding slot is set to the own server. */
  embedding_index: OwnServerEmbeddingIndexStatus | null;
}

/** `own_server_check` in the "Check server" reply. */
export interface OwnServerCheckResult {
  outcome: "passed";
  base_url: string;
  endpoint_revision: number;
  revision_changed: boolean;
  models: string[];
  /** False when the checked address is not the saved one yet: a save adopts it. */
  saved: boolean;
  models_dropped: number;
  latency_ms: number;
  label: string | null;
}

/** `own_server_test` in the canary reply. */
export interface OwnServerTestResult {
  outcome: string;
  error_code: string | null;
  latency_ms: number | null;
  response_model: string | null;
  cost_label: string | null;
  message: string | null;
  /** Embedding Test: the vector size the server returned. Absent for other Tests. */
  dimension?: number | null;
  /** Vision structured-output check: the mode the slot now uses. Absent for other Tests. */
  structured_mode?: "json_schema" | "prompt_json" | null;
}

const OWN_SERVER_LABEL = /^Your own server — (text|screenshots|memory text) is sent (unencrypted|over HTTPS) to (\S+)$/;
const OWN_SERVER_SLOT_WORD: Record<OwnServerSlotName, string> = { text: "text", vision: "screenshots", embedding: "memory text" };

function schemeOf(baseUrl: string | null | undefined): "http" | "https" | null {
  const match = /^(https?):\/\//i.exec(baseUrl ?? "");
  return match ? (match[1].toLowerCase() as "http" | "https") : null;
}

/**
 * The backend's honest label, kept only when it says exactly what ADR-040
 * says: the slot's data, sent unencrypted (http) or over HTTPS (https) to the
 * host. Anything else (a label that does not match the scheme, or any other
 * wording) is dropped, and the UI then offers no consent.
 */
export function honestOwnServerLabel(value: unknown, baseUrl: string | null | undefined, slot: OwnServerSlotName = "text"): string | null {
  if (typeof value !== "string") return null;
  const match = OWN_SERVER_LABEL.exec(value);
  if (!match || match[1] !== OWN_SERVER_SLOT_WORD[slot]) return null;
  const scheme = schemeOf(baseUrl);
  if (scheme === null || (match[2] === "over HTTPS") !== (scheme === "https")) return null;
  // The label must name the host the base URL points at (IPv6 without brackets).
  const host = ownServerUrlHost(baseUrl);
  if (host === null || match[3].replace(/^\[|\]$/g, "").toLowerCase() !== host) return null;
  return value;
}

/**
 * The honest label for `slot`, read from the text label of the same address
 * (the check reply and the top-level label name text). Only the slot's word
 * changes; scheme and host are re-checked against the base URL.
 */
export function ownServerSlotLabelFrom(textLabel: string | null | undefined, baseUrl: string | null | undefined, slot: OwnServerSlotName): string | null {
  const honest = honestOwnServerLabel(textLabel, baseUrl, "text");
  if (honest === null) return null;
  return honestOwnServerLabel(honest.replace(/^Your own server — text is/, `Your own server — ${OWN_SERVER_SLOT_WORD[slot]} is`), baseUrl, slot);
}

/** The host of a base URL, lower-case and without IPv6 brackets; null when it does not parse. */
export function ownServerUrlHost(baseUrl: string | null | undefined): string | null {
  try { return new URL(baseUrl ?? "").hostname.replace(/^\[|\]$/g, "").toLowerCase() || null; } catch { return null; }
}

/** A listed model id within the ADR-040 bound: 1-256 printable ASCII characters, no whitespace. */
export function boundedOwnServerModelId(value: unknown): value is string {
  return typeof value === "string" && value.length >= 1 && value.length <= 256 && /^[\x21-\x7e]+$/.test(value);
}

function ownServerModels(value: unknown): string[] {
  return Array.isArray(value) ? Array.from(new Set(value.filter(boundedOwnServerModelId))).slice(0, 256) : [];
}

function safeInt(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max;
}

function nullableText(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function normalizeOwnServerSlot(value: unknown, name: OwnServerSlotName, baseUrl: string | null): OwnServerSlotStatus | null {
  const row = recordOf(value);
  if (!row || typeof row.model_id !== "string" || typeof row.enabled !== "boolean"
    || !safeInt(row.max_input_tokens, 1, OWN_SERVER_LIMITS.maxInputTokens)
    || !safeInt(row.max_output_tokens, 1, OWN_SERVER_LIMITS.maxOutputTokens)
    || typeof row.timeout_seconds !== "number" || !Number.isFinite(row.timeout_seconds)
    || row.timeout_seconds < OWN_SERVER_LIMITS.minTimeoutSeconds || row.timeout_seconds > OWN_SERVER_LIMITS.maxTimeoutSeconds
    || !(row.temperature === null || row.temperature === undefined
      || (typeof row.temperature === "number" && row.temperature >= 0 && row.temperature <= OWN_SERVER_LIMITS.maxTemperature))
    || (row.provider !== "near_tee" && row.provider !== "own_server")
    || !["not_selected", "ready", "blocked"].includes(String(row.status))
    || typeof row.consent_current !== "boolean") return null;
  return {
    model_id: row.model_id, enabled: row.enabled,
    max_input_tokens: row.max_input_tokens, max_output_tokens: row.max_output_tokens,
    timeout_seconds: row.timeout_seconds, temperature: typeof row.temperature === "number" ? row.temperature : null,
    provider: row.provider, profile_id: `own_server.${name}`,
    status: row.status as OwnServerSlotStatus["status"],
    reason_code: nullableText(row.reason_code), reason_label: nullableText(row.reason_label),
    consent_current: row.consent_current, label: honestOwnServerLabel(row.label, baseUrl, name),
    max_batch_size: name === "embedding" && safeInt(row.max_batch_size, 1, OWN_SERVER_LIMITS.maxBatchSize) ? row.max_batch_size : null,
    test: name === "embedding" ? normalizeOwnServerSlotTest(row.test) : null,
    // Fail closed: an embedding slot without a readable answer needs a Test.
    test_required: name === "embedding" ? row.test_required !== false : row.test_required === true,
    structured_output: name === "vision" ? normalizeStructuredOutput(row.structured_output) : null,
  };
}

function normalizeOwnServerSlotTest(value: unknown): OwnServerSlotTest | null {
  const row = recordOf(value);
  if (!row || typeof row.checked_at !== "string") return null;
  return {
    dimension: safeInt(row.dimension, 1, Number.MAX_SAFE_INTEGER) ? row.dimension : null,
    checked_at: row.checked_at,
    response_model: boundedOwnServerModelId(row.response_model) ? row.response_model : null,
  };
}

/** Never claims json_schema unless the backend says so; anything else is strictly validated prompt JSON. */
function normalizeStructuredOutput(value: unknown): OwnServerStructuredOutput {
  const row = recordOf(value);
  return { mode: row?.mode === "json_schema" ? "json_schema" : "prompt_json", checked_at: nullableText(row?.checked_at) };
}

const DESTINATION_ID = /^[\x21-\x7e]{1,256}$/;

/**
 * The own-server re-index status. The destination is kept only when its label
 * is the honest embedding label for the saved address and names the same host;
 * otherwise it is null and the UI offers no consent and no Start.
 */
function normalizeOwnServerEmbeddingIndex(value: unknown, baseUrl: string | null): OwnServerEmbeddingIndexStatus | null {
  const row = recordOf(value);
  if (!row || row.provider !== "own_server") return null;
  const base = normalizeEmbeddingIndex(row);
  if (!base) return null;
  const raw = recordOf(row.destination);
  let destination: OwnServerEmbeddingDestination | null = null;
  if (raw && raw.provider === "own_server" && typeof raw.host === "string"
    && safeInt(raw.endpoint_revision, 1, Number.MAX_SAFE_INTEGER) && typeof raw.id === "string" && DESTINATION_ID.test(raw.id)) {
    const label = honestOwnServerLabel(raw.label, baseUrl, "embedding");
    const host = ownServerUrlHost(baseUrl);
    if (label !== null && host !== null && raw.host.replace(/^\[|\]$/g, "").toLowerCase() === host) {
      destination = { provider: "own_server", host: raw.host, endpoint_revision: raw.endpoint_revision, id: raw.id, label };
    }
  }
  return { ...base, provider: "own_server", destination };
}

function normalizeOwnServerEndpoint(value: unknown): OwnServerEndpointStatus | null {
  const row = recordOf(value);
  if (!row || !safeInt(row.revision, 1, Number.MAX_SAFE_INTEGER) || typeof row.checked_at !== "string"
    || !Array.isArray(row.models) || typeof row.address_changed !== "boolean") return null;
  return {
    revision: row.revision, checked_at: row.checked_at, addresses: stringArray(row.addresses),
    models: ownServerModels(row.models),
    models_dropped: safeInt(row.models_dropped, 0, Number.MAX_SAFE_INTEGER) ? row.models_dropped : 0,
    address_changed: row.address_changed,
  };
}

export function normalizeOwnServerSetup(value: unknown): OwnServerSetupStatus | null {
  const row = recordOf(value);
  if (!row || !["not_configured", "configured", "ready", "blocked"].includes(String(row.status))
    || typeof row.key_present !== "boolean"
    || !(row.base_url === null || typeof row.base_url === "string")
    || !(row.credential_fingerprint === null || typeof row.credential_fingerprint === "string")) return null;
  const rawProviders = recordOf(row.slot_providers);
  if (!rawProviders) return null;
  const slot_providers = {} as Record<OwnServerSlotName, OwnServerProviderChoice>;
  for (const name of OWN_SERVER_SLOTS) {
    const choice = rawProviders[name] ?? "near_tee";
    if (choice !== "near_tee" && choice !== "own_server") return null;
    slot_providers[name] = choice;
  }
  const baseUrl = row.base_url as string | null;
  const rawSlots = recordOf(row.slots) ?? {};
  const slots: Partial<Record<OwnServerSlotName, OwnServerSlotStatus>> = {};
  for (const name of OWN_SERVER_SLOTS) {
    if (rawSlots[name] == null) continue;
    const slot = normalizeOwnServerSlot(rawSlots[name], name, baseUrl);
    // A slot the client cannot read is never shown as anything but unreadable.
    if (!slot) return null;
    slots[name] = slot;
  }
  const scheme = row.scheme === "http" || row.scheme === "https" ? row.scheme : schemeOf(baseUrl);
  return {
    status: row.status as OwnServerSetupStatus["status"],
    reason_code: nullableText(row.reason_code), reason_label: nullableText(row.reason_label),
    base_url: baseUrl, host: nullableText(row.host), scheme,
    label: honestOwnServerLabel(row.label, baseUrl),
    key_present: row.key_present, credential_fingerprint: row.credential_fingerprint as string | null,
    slot_providers, slots, endpoint: normalizeOwnServerEndpoint(row.endpoint),
    cost_label: nullableText(row.cost_label),
    embedding_index: normalizeOwnServerEmbeddingIndex(row.embedding_index, baseUrl),
  };
}

export function normalizeOwnServerCheck(value: unknown): OwnServerCheckResult | null {
  const row = recordOf(value);
  if (!row || row.outcome !== "passed" || typeof row.base_url !== "string"
    || !safeInt(row.endpoint_revision, 1, Number.MAX_SAFE_INTEGER) || !Array.isArray(row.models)
    || typeof row.saved !== "boolean") return null;
  return {
    outcome: "passed", base_url: row.base_url, endpoint_revision: row.endpoint_revision,
    revision_changed: row.revision_changed === true, models: ownServerModels(row.models), saved: row.saved,
    models_dropped: safeInt(row.models_dropped, 0, Number.MAX_SAFE_INTEGER) ? row.models_dropped : 0,
    latency_ms: safeInt(row.latency_ms, 0, Number.MAX_SAFE_INTEGER) ? row.latency_ms : 0,
    label: honestOwnServerLabel(row.label, row.base_url),
  };
}

export function normalizeOwnServerTest(value: unknown): OwnServerTestResult | null {
  const row = recordOf(value);
  if (!row || typeof row.outcome !== "string") return null;
  const test = recordOf(row.own_server_test);
  return {
    outcome: row.outcome, error_code: nullableText(row.error_code),
    latency_ms: safeInt(test?.latency_ms, 0, Number.MAX_SAFE_INTEGER) ? test?.latency_ms as number : null,
    response_model: boundedOwnServerModelId(test?.response_model) ? test?.response_model as string : null,
    cost_label: nullableText(test?.cost_label), message: nullableText(test?.message),
    // Only present when the backend sent them, so a text Test reads exactly as before.
    ...(test && "dimension" in test ? { dimension: safeInt(test.dimension, 1, Number.MAX_SAFE_INTEGER) ? test.dimension : null } : {}),
    ...(test && "structured_mode" in test ? {
      structured_mode: test.structured_mode === "json_schema" || test.structured_mode === "prompt_json" ? test.structured_mode : null,
    } : {}),
  };
}

/**
 * Plain text for every own-server code the backend can return. The
 * `{server}` wording mirrors `OWN_SERVER_SLOT_LABELS` in
 * backend/src/model_fabric/retirement.py; the address and URL codes (which the
 * backend reports without their own label) are worded here. Every text
 * points at Settings → Model.
 */
const OWN_SERVER_CODE_TEXT: Record<string, string> = {
  // Slot block reasons (retirement.py).
  own_server_slot_unconfigured: "This slot is set to {server} but has no model yet. Pick one in Settings → Model.",
  own_server_slot_disabled: "This slot is set to {server} but is turned off in Settings → Model.",
  own_server_slot_not_implemented: "{Server} cannot serve this slot yet. Choose NEAR AI for it in Settings → Model.",
  own_server_base_url_required: "Enter your server's address in Settings → Model.",
  own_server_not_checked: "Check {server} in Settings → Model before using it.",
  own_server_address_changed: "The address of {server} changed since you checked it. Check the server again in Settings → Model.",
  own_server_model_not_listed: "{Server} no longer lists the model chosen for this slot. Pick another model or check the server again in Settings → Model.",
  own_server_purpose_consent_required: "Confirm in Settings → Model that this slot may send data to {server}.",
  own_server_embedding_test_required: "Run Test for memory search on {server} in Settings → Model, so Seraph knows the size of its vectors.",
  own_server_embedding_dimension_mismatch: "{Server} returned vectors of another size than the last Test. Run Test again in Settings → Model, then re-index memory.",
  // Request failures (retirement.py).
  own_server_unreachable: "{Server} did not answer. Check that it is running, or choose NEAR AI for this slot in Settings → Model.",
  own_server_timeout: "{Server} did not answer in time. A model that is still loading can be slow; try again, or raise the timeout in Settings → Model.",
  own_server_deadline_insufficient: "There was not enough time left to ask {server}. Try again, or raise the timeout in Settings → Model.",
  own_server_http_error: "{Server} refused the request. Check the server and its model in Settings → Model.",
  own_server_redirect_refused: "{Server} answered with a redirect, which Seraph never follows. Check the address in Settings → Model.",
  own_server_input_too_large: "The request is larger than this slot's input limit in Settings → Model.",
  own_server_credential_unavailable: "The API key for {server} could not be read. Enter it again in Settings → Model.",
  // Save refusals (model_fabric_settings.py).
  own_server_acknowledgement_required: "Tick the box in Settings → Model to allow sending this slot's data to {server}.",
  own_server_api_key_invalid: "That API key can't be used: it is too long or has control characters. Enter it again in Settings → Model.",
  own_server_api_key_conflict: "Replace the key or remove it, not both at once, in Settings → Model.",
  own_server_endpoint_record_unavailable: "Seraph checked {server} but could not store the result. Check the server again in Settings → Model.",
  own_server_credential_revision_changed: "Settings changed while the API key was read. Check the server again in Settings → Model.",
  own_server_capability_check_unsupported: "That test is not available for {server}. Use Test in Settings → Model.",
  own_server_models_invalid: "{Server} answered, but its model list could not be read. Check that it speaks the OpenAI API at this address in Settings → Model.",
  own_server_response_invalid: "{Server} gave an answer Seraph could not read. Check the server and its model in Settings → Model.",
  own_server_response_too_large: "{Server} sent more than Seraph reads. Check the server and its model in Settings → Model.",
  own_server_empty_output: "{Server} answered with no text. Check the model in Settings → Model.",
  own_server_transport_failed: "{Server} did not answer. Check that it is running, or choose NEAR AI for this slot in Settings → Model.",
  // Re-index refusals (the embedding re-index routes).
  own_server_memory_egress_destination_required: "Tick the box naming {server} before re-indexing memory in Settings → Model.",
  own_server_memory_egress_destination_changed: "Where memory text would go changed since this page loaded. Look at the destination again and tick the box in Settings → Model.",
  own_server_memory_egress_acknowledgement_required: "Tick the box naming {server} before re-indexing memory in Settings → Model.",
  own_server_reindex_already_running: "A re-index into {server} is already running.",
  own_server_reindex_interrupted: "The last re-index into {server} was interrupted. Start it again to resume.",
  own_server_reindex_interrupted_job_unclosed: "Seraph could not close the interrupted re-index into {server}. Try again.",
  own_server_reindex_job_not_found: "Seraph has no such re-index into {server}.",
  own_server_reindex_over_cap: "There are more memories than one re-index into {server} covers; recall matches words until all are indexed.",
  own_server_reindex_items_remaining: "Some memories are not indexed on {server} yet. Start the re-index again.",
  own_server_reindex_failed: "The re-index into {server} failed. Start it again to resume.",
  own_server_index_stale: "Memories changed since the re-index into {server}. Start it again.",
  own_server_index_changed_during_run: "Memories changed during the re-index into {server}. Start it again.",
  own_server_embedding_metadata_unavailable: "Seraph can't read the memory search setup for {server}. Reload Settings → Model.",
  // Address checks (own_server_endpoint.py).
  own_server_url_invalid: "That address is not a valid server address. Use something like http://gpu-host:18081/v1 in Settings → Model.",
  own_server_url_scheme_invalid: "The address must start with http:// or https://. Fix it in Settings → Model.",
  own_server_url_path_invalid: "The address must end in /v1 (or have no path). Fix it in Settings → Model.",
  own_server_url_dot_segment: "The address may not contain . or .. path parts. Fix it in Settings → Model.",
  own_server_url_empty_segment: "The address may not contain //. Fix it in Settings → Model.",
  own_server_url_encoded_separator: "The address may not contain encoded /, \\ or . characters. Fix it in Settings → Model.",
  own_server_url_credentials_forbidden: "Put the API key in its own field, not in the address. Fix it in Settings → Model.",
  own_server_url_query_forbidden: "The address may not have a ?query or #fragment. Fix it in Settings → Model.",
  own_server_url_zone_id_forbidden: "The address may not carry an IPv6 zone id (%…). Fix it in Settings → Model.",
  own_server_address_unresolved: "Seraph could not find {server}. Check the name in Settings → Model.",
  own_server_address_public: "{Server} is on a public address. Seraph only uses a server on this computer, your local network or Tailscale. Use another address in Settings → Model.",
  own_server_address_link_local: "{Server} is on a link-local address, which Seraph never uses. Use another address in Settings → Model.",
  own_server_address_multicast: "{Server} is on a multicast address, which Seraph never uses. Use another address in Settings → Model.",
  own_server_address_unspecified: "{Server} is on an unspecified address. Use another address in Settings → Model.",
  own_server_address_tailscale_service: "That is a Tailscale service address, not a model server. Use your server's own address in Settings → Model.",
  own_server_address_seraph_port: "That port belongs to Seraph itself. Use your model server's port in Settings → Model.",
  own_server_address_translated: "{Server} is on a translated IPv6 address, which Seraph never uses. Use another address in Settings → Model.",
  own_server_address_set_too_large: "{Server} resolves to too many addresses. Use a name with fewer addresses in Settings → Model.",
  own_server_address_invalid: "{Server} resolved to an address Seraph could not read. Check the name in Settings → Model.",
  own_server_address_zone_id_forbidden: "{Server} resolved to an address with a zone id, which Seraph never uses. Use another address in Settings → Model.",
  own_server_route_inactive: "Your own server is not the active chat route yet. Check the text slot in Settings → Model.",
  // The check reply itself.
  own_server_check_unreadable: "Seraph couldn't read the reply to the check. This is not a server outage; try Check server again, or reload Settings → Model.",
  // Shared refusals.
  provider_policy_revoked: "Sending data to model providers is switched off (revoked). Allow it again for this slot in Settings → Model.",
  configuration_unreadable: "Seraph can't read its model settings, so nothing is sent. Reload Settings → Model and try again.",
  provider_policy_revision_changed: "Model settings changed somewhere else. Nothing was saved; look at the settings again and retry.",
  provider_policy_publication_unavailable: "Seraph could not save model settings right now. Nothing was changed; try again.",
};
const OWN_SERVER_FALLBACK_TEXT = "{Server} could not answer this request. Check the server in Settings → Model.";

/**
 * Plain text for an own-server code, naming the server's host. Unknown
 * own-server codes read as the backend's fallback; other unknown codes get a
 * neutral line with the code itself.
 */
export function ownServerCodeText(code: string | null | undefined, host?: string | null): string {
  const template = OWN_SERVER_CODE_TEXT[code ?? ""]
    ?? (String(code ?? "").startsWith("own_server_") ? OWN_SERVER_FALLBACK_TEXT : null);
  const server = host ? `your own server at ${host}` : "your own server";
  if (template === null) return `That did not work (${code || "unknown"}). See Settings → Model.`;
  return template.replace(/\{server\}/g, server).replace(/\{Server\}/g, server.charAt(0).toUpperCase() + server.slice(1));
}

/** Every code `ownServerCodeText` words itself (for tests and docs checks). */
export const OWN_SERVER_WORDED_CODES: readonly string[] = Object.keys(OWN_SERVER_CODE_TEXT);

/** The first own-server or policy code in an error message, if any. */
export function ownServerErrorCode(message: string | null | undefined): string | null {
  const match = /\b(own_server_[a-z0-9_]+|provider_policy_[a-z_]+)\b/.exec(message ?? "");
  return match ? match[1] : null;
}

/** One own-server slot as a save sends it (`OwnServerSlotInput`). */
export interface OwnServerSlotFields {
  model_id: string;
  enabled: boolean;
  max_input_tokens: number;
  max_output_tokens: number;
  timeout_seconds: number;
  temperature?: number | null;
  /** Embedding slot only. */
  max_batch_size?: number;
}

export interface OwnServerSaveOptions {
  revision: number;
  /** Sent only when it changes the saved address. */
  base_url?: string;
  /** Per-slot "Where models run" choices to change; omitted slots keep theirs. */
  providers?: Partial<Record<OwnServerSlotName, OwnServerProviderChoice>>;
  /** The text slot to store; omitted keeps the stored slot. Same as `slots.text`. */
  text?: OwnServerSlotFields;
  /** Slots to store (one per save in the UI); omitted slots keep theirs. */
  slots?: Partial<Record<OwnServerSlotName, OwnServerSlotFields>>;
  /** Only ever true from the operator's own tick in the same render. */
  acknowledged?: boolean;
  /** A new key (write-only); blank keeps the stored one. */
  api_key?: string;
  clear_api_key?: boolean;
}

/** The PUT /api/settings/model-fabric body for the own server (its own mutation). */
export function ownServerSavePayload({ revision, base_url, providers, text, slots, acknowledged, api_key, clear_api_key }: OwnServerSaveOptions): Record<string, unknown> {
  const own: Record<string, unknown> = { schema_version: "seraph.own_server.setup.v1" };
  if (base_url !== undefined) own.base_url = base_url;
  if (providers && Object.keys(providers).length) own.slot_providers = { ...providers };
  const chosen: Partial<Record<OwnServerSlotName, OwnServerSlotFields>> = { ...(text ? { text } : {}), ...slots };
  const sent: Record<string, unknown> = {};
  for (const name of OWN_SERVER_SLOTS) {
    const fields = chosen[name];
    if (!fields) continue;
    sent[name] = name === "embedding" ? {
      // Embeddings take no temperature and produce no text: one output token, as the backend requires.
      model_id: fields.model_id, enabled: fields.enabled,
      max_input_tokens: fields.max_input_tokens, max_output_tokens: 1,
      timeout_seconds: fields.timeout_seconds, temperature: null,
      max_batch_size: fields.max_batch_size ?? OWN_SERVER_LIMITS.defaultBatchSize,
      data_egress_acknowledged: Boolean(fields.enabled && acknowledged === true),
    } : {
      model_id: fields.model_id, enabled: fields.enabled,
      max_input_tokens: fields.max_input_tokens, max_output_tokens: fields.max_output_tokens,
      timeout_seconds: fields.timeout_seconds,
      ...(fields.temperature != null ? { temperature: fields.temperature } : {}),
      data_egress_acknowledged: Boolean(fields.enabled && acknowledged === true),
    };
  }
  if (Object.keys(sent).length) own.slots = sent;
  if (api_key?.trim()) own.api_key = api_key;
  if (clear_api_key) own.clear_api_key = true;
  return { expected_policy_revision: revision, own_server: own };
}
