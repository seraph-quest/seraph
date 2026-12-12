import type { ChatMessage } from "../../types";
import type { OutcomeCockpitState } from "./OutcomeCockpitPanel";
import { RUNTIME_RECEIPT_STORAGE_KEY, normalizeRuntimeStatus, formatContinuityLabel } from "./cockpitViewShared";
import { githubCapacityClosure } from "../../lib/githubReadback";
import type {
  BrowserProviderControlInfo,
  BrowserSessionArtifactProvenance,
  BrowserSessionControlInfo,
  BrowserSessionJournalEntry,
  CockpitFetchResult,
  CockpitGitHubFollowthrough,
  ExtensionPathPreview,
  ObserverContinuitySnapshot,
  PendingApproval,
  RuntimeReceipt,
} from "./cockpitViewTypes";

export const MAX_APPROVAL_PERMISSION_BYTES = 128;

export function isBoundedApprovalPermission(value: unknown): value is string {
  return typeof value === "string"
    && value.trim().length > 0
    && value.length <= MAX_APPROVAL_PERMISSION_BYTES
    && !value.includes("\u0000");
}

export function normalizeApprovalPermissionList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter(isBoundedApprovalPermission) : [];
}

export function normalizeApprovalPermissions(value: unknown): Record<string, unknown> | null {
  if (Array.isArray(value)) return { required_permissions: normalizeApprovalPermissionList(value) };
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  if (record.required_permissions === undefined) return record;
  if (!Array.isArray(record.required_permissions)) return null;
  return {
    ...record,
    required_permissions: normalizeApprovalPermissionList(record.required_permissions),
  };
}

export function approvalPermissionLabels(value: Record<string, unknown> | null | undefined): string[] {
  if (!value) return [];
  const required = normalizeApprovalPermissionList(value.required_permissions);
  const keys = Object.keys(value).filter(isBoundedApprovalPermission).filter((key) => key !== "required_permissions");
  return [...new Set([...required, ...keys])];
}

export function normalizePendingApprovals(value: unknown): PendingApproval[] {
  if (!Array.isArray(value)) return [];
  return value.reduce<PendingApproval[]>((items, candidate) => {
    if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) return items;
    const record = candidate as Record<string, unknown>;
    if (
      typeof record.id !== "string"
      || typeof record.tool_name !== "string"
      || typeof record.risk_level !== "string"
      || typeof record.status !== "string"
      || typeof record.summary !== "string"
      || typeof record.created_at !== "string"
    ) return items;
    const optionalString = (value: unknown): string | null => typeof value === "string" ? value : null;
    const optionalTime = (value: unknown): string | number | null => (
      typeof value === "string" || (typeof value === "number" && Number.isFinite(value)) ? value : null
    );
    const permissions = normalizeApprovalPermissions(record.permissions);
    const requiredPermissions = Array.isArray(record.required_permissions)
      ? normalizeApprovalPermissionList(record.required_permissions)
      : [];
    const approvalScope = record.approval_scope && typeof record.approval_scope === "object" && !Array.isArray(record.approval_scope)
      ? record.approval_scope as Record<string, unknown>
      : null;
    const approvalContext = record.approval_context && typeof record.approval_context === "object" && !Array.isArray(record.approval_context)
      ? record.approval_context as Record<string, unknown>
      : null;
    items.push({
      id: record.id,
      workflow_id: optionalString(record.workflow_id ?? record.run_identity),
      goal_id: optionalString(record.goal_id),
      criterion_id: optionalString(record.criterion_id),
      candidate_id: optionalString(record.candidate_id),
      approval_receipt: record.approval_receipt && typeof record.approval_receipt === "object" && !Array.isArray(record.approval_receipt)
        ? record.approval_receipt as Record<string, unknown>
        : null,
      session_id: optionalString(record.session_id),
      thread_id: optionalString(record.thread_id),
      approval_conversation_id: optionalString(record.approval_conversation_id ?? record.conversation_id),
      approval_owner_principal_id: optionalString(record.approval_owner_principal_id ?? record.owner_principal_id),
      approval_owner_operator_session_id: optionalString(record.approval_owner_operator_session_id ?? record.operator_session_id),
      approval_owner_source: optionalString(record.approval_owner_source),
      approval_source: optionalString(record.approval_source),
      approval_owner_expires_at: optionalTime(record.approval_owner_expires_at),
      approval_expires_at: optionalTime(record.approval_expires_at),
      decision_expires_at: optionalTime(record.decision_expires_at),
      expires_at: optionalTime(record.expires_at),
      approval_scope: approvalScope,
      approval_context: approvalContext,
      goal_revision: typeof record.goal_revision === "number" && Number.isInteger(record.goal_revision) ? record.goal_revision : null,
      plan_revision: typeof record.plan_revision === "number" && Number.isInteger(record.plan_revision) ? record.plan_revision : null,
      thread_label: optionalString(record.thread_label),
      tool_name: record.tool_name,
      risk_level: record.risk_level,
      status: record.status,
      summary: record.summary,
      created_at: record.created_at,
      resume_message: optionalString(record.resume_message),
      extension_id: optionalString(record.extension_id),
      extension_display_name: optionalString(record.extension_display_name),
      extension_action: optionalString(record.extension_action ?? record.action),
      package_path: optionalString(record.package_path),
      lifecycle_boundaries: Array.isArray(record.lifecycle_boundaries)
        ? record.lifecycle_boundaries.filter((item): item is string => typeof item === "string")
        : null,
      permissions,
      local_host_execution_required: record.local_host_execution_required === true,
      required_permissions: requiredPermissions,
    });
    return items;
  }, []);
}

export function isContinuityRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function isFiniteNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

export function hasConfirmedContinuityPayload(value: unknown): value is ObserverContinuitySnapshot {
  if (!isContinuityRecord(value)) return false;
  const daemon = isContinuityRecord(value.daemon) ? value.daemon : null;
  const reach = isContinuityRecord(value.reach) ? value.reach : null;
  const summary = isContinuityRecord(value.summary) ? value.summary : null;
  return (
    typeof daemon?.connected === "boolean"
    && isFiniteNonNegativeInteger(daemon.pending_notification_count)
    && Array.isArray(value.notifications)
    && Array.isArray(value.queued_insights)
    && isFiniteNonNegativeInteger(value.queued_insight_count)
    && Array.isArray(value.recent_interventions)
    && Array.isArray(reach?.route_statuses)
    && typeof summary?.continuity_health === "string"
    && typeof summary?.primary_surface === "string"
    && isFiniteNonNegativeInteger(summary?.actionable_thread_count)
    && isFiniteNonNegativeInteger(summary?.pending_notification_count)
    && isFiniteNonNegativeInteger(summary?.queued_insight_count)
    && isFiniteNonNegativeInteger(summary?.degraded_route_count)
    && isFiniteNonNegativeInteger(summary?.degraded_source_adapter_count)
    && isFiniteNonNegativeInteger(summary?.attention_family_count)
    && [
      "ambient_item_count",
      "recent_intervention_count",
      "presence_surface_count",
      "attention_presence_surface_count",
      "paired_presence_surface_count",
      "unpaired_presence_surface_count",
      "revoked_presence_surface_count",
      "blocked_device_surface_count",
    ].every((key) => summary?.[key] === undefined || isFiniteNonNegativeInteger(summary[key]))
  );
}

export function labelForRole(message: ChatMessage): string {
  if (message.role === "approval") return "approval";
  if (message.role === "clarification") return "clarification";
  if (message.role === "proactive") return message.interventionType ?? "proactive";
  if (message.role === "step") return message.toolUsed ?? "step";
  return message.role;
}

export function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(
    target.isContentEditable
    || target.closest("input, textarea, select, [contenteditable=\"true\"]"),
  );
}

export function isPresenceReachBlocked(value: {
  device_reach_allowed?: boolean | null;
  revoked?: boolean | null;
  pairing_state?: string | null;
  revocation_state?: string | null;
  trust_state?: string | null;
}): boolean {
  const pairingState = (value.pairing_state ?? "").toLowerCase();
  const revocationState = (value.revocation_state ?? "").toLowerCase();
  const trustState = (value.trust_state ?? "").toLowerCase();
  return value.device_reach_allowed === false
    || value.revoked === true
    || ["unpaired", "not_paired", "requires_pairing", "pairing_required", "revoked"].includes(pairingState)
    || ["revoked", "revocation_active", "blocked_revoked"].includes(revocationState)
    || ["untrusted", "not_trusted", "revoked", "staged"].includes(trustState);
}

export function continuityBoundaryParts(value: {
  boundary_posture?: string | null;
  boundary_scope?: string | null;
  trust_state?: string | null;
  pairing_state?: string | null;
  revocation_state?: string | null;
  device_reach_allowed?: boolean | null;
  blocked_reason?: string | null;
}): string[] {
  return [
    value.boundary_posture ? `boundary ${formatContinuityLabel(value.boundary_posture)}` : null,
    value.boundary_scope ? `scope ${formatContinuityLabel(value.boundary_scope)}` : null,
    value.trust_state ? `trust ${formatContinuityLabel(value.trust_state)}` : null,
    value.pairing_state ? `pairing ${formatContinuityLabel(value.pairing_state)}` : null,
    value.revocation_state ? `revocation ${formatContinuityLabel(value.revocation_state)}` : null,
    value.device_reach_allowed === false
      ? `device reach blocked${value.blocked_reason ? `: ${value.blocked_reason}` : ""}`
      : null,
  ].filter((part): part is string => Boolean(part));
}

export function formatCapabilityAction(action: Record<string, unknown>): string {
  const type = typeof action.type === "string" ? action.type : "action";
  const name = typeof action.name === "string" ? action.name : null;
  const mode = typeof action.mode === "string" ? action.mode : null;
  const status = typeof action.status === "string" ? action.status : null;
  const detail = typeof action.detail === "string" ? action.detail : null;
  const target = (typeof action.target === "string" ? action.target : null) ?? name ?? mode ?? detail ?? "";
  return `${type.replace(/_/g, " ")}${target ? ` · ${target}` : ""}${status ? ` · ${status}` : ""}`;
}

export function formatLifecyclePlanSummary(preview: ExtensionPathPreview | null | undefined): string | null {
  if (!preview) return null;
  const lifecyclePlan = preview.lifecycle_plan;
  if (!lifecyclePlan) return null;
  const currentVersion = lifecyclePlan.current_version?.trim();
  const candidateVersion = lifecyclePlan.candidate_version?.trim() ?? preview.version?.trim();
  const relation = lifecyclePlan.version_relation?.trim();
  const parts =
    lifecyclePlan.recommended_action === "update"
      ? [lifecyclePlan.mode.replace(/_/g, " "), currentVersion ? `${currentVersion} -> ${candidateVersion ?? "candidate"}` : candidateVersion ?? null, relation]
      : lifecyclePlan.recommended_action === "none"
        ? ["up to date", candidateVersion ?? currentVersion ?? null]
        : [lifecyclePlan.mode.replace(/_/g, " "), candidateVersion ?? null, relation];
  return parts.filter(Boolean).join(" · ");
}

export function normalizeBrowserProviders(payload: unknown): BrowserProviderControlInfo[] {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return [];
  const providers = (payload as Record<string, unknown>).providers;
  if (!Array.isArray(providers)) return [];
  return providers.flatMap((entry) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const record = entry as Record<string, unknown>;
    if (typeof record.name !== "string" || typeof record.provider_kind !== "string") return [];
    return [{
      extension_id: typeof record.extension_id === "string" ? record.extension_id : "",
      name: record.name,
      provider_kind: record.provider_kind,
      description: typeof record.description === "string" ? record.description : "",
      enabled: Boolean(record.enabled),
      configured: Boolean(record.configured),
      selected: Boolean(record.selected),
      execution_mode: typeof record.execution_mode === "string" ? record.execution_mode : "unknown",
      runtime_state: typeof record.runtime_state === "string" ? record.runtime_state : "unknown",
      requires_network: Boolean(record.requires_network),
      requires_daemon: Boolean(record.requires_daemon),
      capabilities: Array.isArray(record.capabilities)
        ? record.capabilities.filter((item): item is string => typeof item === "string")
        : [],
      credential_surface: typeof record.credential_surface === "string" ? record.credential_surface : null,
      cookie_scope: typeof record.cookie_scope === "string" ? record.cookie_scope : null,
      profile_persistence: typeof record.profile_persistence === "string" ? record.profile_persistence : null,
      owner_scope: typeof record.owner_scope === "string" ? record.owner_scope : null,
      remote_transport: typeof record.remote_transport === "string" ? record.remote_transport : null,
      fallback_policy: typeof record.fallback_policy === "string" ? record.fallback_policy : null,
    }];
  });
}

export function normalizeBrowserSessions(payload: unknown): BrowserSessionControlInfo[] {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return [];
  const sessionsValue = (payload as Record<string, unknown>).sessions;
  if (!Array.isArray(sessionsValue)) return [];
  return sessionsValue.flatMap((entry) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const record = entry as Record<string, unknown>;
    if (typeof record.session_id !== "string" || typeof record.owner_session_id !== "string") return [];
    const boundaryRecord = record.boundary_decisions && typeof record.boundary_decisions === "object" && !Array.isArray(record.boundary_decisions)
      ? record.boundary_decisions as Record<string, unknown>
      : {};
    const boundaryDecisions = Object.fromEntries(
      Object.entries(boundaryRecord).flatMap(([key, value]) => {
        if (!value || typeof value !== "object" || Array.isArray(value)) return [];
        const boundary = value as Record<string, unknown>;
        return [[key, {
          state: typeof boundary.state === "string" ? boundary.state : "unknown",
          enforced: Boolean(boundary.enforced),
          operator_visible: Boolean(boundary.operator_visible),
        }]];
      }),
    );
    const providerDegradation = record.provider_degradation && typeof record.provider_degradation === "object" && !Array.isArray(record.provider_degradation)
      ? record.provider_degradation as BrowserSessionControlInfo["provider_degradation"]
      : {};
    const provenance = record.latest_artifact_provenance && typeof record.latest_artifact_provenance === "object" && !Array.isArray(record.latest_artifact_provenance)
      ? record.latest_artifact_provenance as BrowserSessionArtifactProvenance
      : null;
    return [{
      session_id: record.session_id,
      owner_session_id: record.owner_session_id,
      url: typeof record.url === "string" ? record.url : "",
      provider_name: typeof record.provider_name === "string" ? record.provider_name : "unknown",
      provider_kind: typeof record.provider_kind === "string" ? record.provider_kind : "unknown",
      execution_mode: typeof record.execution_mode === "string" ? record.execution_mode : "unknown",
      status: typeof record.status === "string" ? record.status : "unknown",
      risk_state: typeof record.risk_state === "string" ? record.risk_state : "unknown",
      recovery_state: typeof record.recovery_state === "string" ? record.recovery_state : "unknown",
      partition_id: typeof record.partition_id === "string" ? record.partition_id : "",
      partition_revision: typeof record.partition_revision === "number" ? record.partition_revision : 0,
      boundary_decisions: boundaryDecisions,
      provider_degradation: providerDegradation,
      snapshot_count: typeof record.snapshot_count === "number" ? record.snapshot_count : 0,
      latest_ref: typeof record.latest_ref === "string" ? record.latest_ref : null,
      latest_capture: typeof record.latest_capture === "string" ? record.latest_capture : null,
      latest_summary: typeof record.latest_summary === "string" ? record.latest_summary : null,
      latest_artifact_provenance: provenance,
      control_events: Array.isArray(record.control_events)
        ? record.control_events.filter((item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item))
        : [],
      journal_entry_count: typeof record.journal_entry_count === "number" ? record.journal_entry_count : 0,
      journal_schema: typeof record.journal_schema === "string" ? record.journal_schema : null,
      updated_at: typeof record.updated_at === "string" ? record.updated_at : "",
    }];
  });
}

export function normalizeBrowserJournal(payload: unknown): BrowserSessionJournalEntry[] {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return [];
  const journalValue = (payload as Record<string, unknown>).journal;
  if (!Array.isArray(journalValue)) return [];
  return journalValue.flatMap((entry) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const record = entry as Record<string, unknown>;
    const session = record.session && typeof record.session === "object" && !Array.isArray(record.session)
      ? record.session as Record<string, unknown>
      : {};
    const redaction = record.redaction && typeof record.redaction === "object" && !Array.isArray(record.redaction)
      ? record.redaction as BrowserSessionJournalEntry["redaction"]
      : {};
    return [{
      entry_id: typeof record.entry_id === "string" ? record.entry_id : `${String(session.session_id ?? "browser")}:${String(record.recorded_at ?? "")}`,
      recorded_at: typeof record.recorded_at === "string" ? record.recorded_at : "",
      action: typeof record.action === "string" ? record.action : "unknown",
      status: typeof record.status === "string" ? record.status : "unknown",
      session_id: typeof session.session_id === "string" ? session.session_id : "",
      redaction,
    }];
  });
}

export function loadStoredRuntimeReceipt(): RuntimeReceipt | null {
  if (typeof window === "undefined") return null;
  try {
    const value = window.localStorage.getItem(RUNTIME_RECEIPT_STORAGE_KEY);
    if (!value) return null;
    const status = normalizeRuntimeStatus(JSON.parse(value));
    return status ? { status, source: "retained" } : null;
  } catch {
    return null;
  }
}

/** Why the backend uses the strictest modes, or null. With no answer at all, what was known stays. */
export function strictReasonOf(current: string | null, results: CockpitFetchResult[]): string | null {
  const answers = results.filter((result) => result.ok);
  if (answers.length === 0) return current;
  return answers.map((result) => (result.payload as { reason?: string } | null)?.reason).find(Boolean) ?? null;
}

export function githubFollowthroughUiState(status: unknown): OutcomeCockpitState {
  switch (String(status ?? "")) {
    case "awaiting_approval":
      return "awaiting_approval";
    case "succeeded":
      return "recovered";
    case "failed":
    case "cancelled":
      return "failed";
    case "blocked":
    case "degraded":
      return "blocked";
    case "running":
    case "queued":
    case "accepted":
      return "active";
    default:
      return "partial_metadata";
  }
}

export function normalizeGitHubFollowthrough(
  payload: unknown,
  connectionReady: boolean,
): CockpitGitHubFollowthrough | null {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return null;
  const value = payload as Record<string, unknown>;
  const preview = value.preview && typeof value.preview === "object" && !Array.isArray(value.preview)
    ? value.preview as Record<string, unknown>
    : null;
  const action = preview?.action === "create_comment" ? "create_comment" : preview?.action === "create_issue" ? "create_issue" : null;
  if (!action) return null;
  const closure = githubCapacityClosure(value.github_capacity_closure);
  if (closure && closure.native_kind !== "github_followthrough_v1") return null;
  const issueNumber = typeof preview?.issue_number === "number" ? preview.issue_number : null;
  const remoteId = typeof value.remote_id === "number" ? value.remote_id : null;
  return {
    state: githubFollowthroughUiState(value.status),
    repository: typeof preview?.repository === "string" ? preview.repository : "",
    action,
    issueNumber,
    previewTitle: typeof preview?.title === "string" ? preview.title : null,
    previewBody: typeof preview?.body === "string" ? preview.body : null,
    marker: typeof preview?.marker === "string" ? preview.marker : null,
    sourceArtifactId: typeof preview?.dossier_artifact_id === "string" ? preview.dossier_artifact_id : null,
    approvalExpiry: typeof value.approval_expires_at === "string" ? value.approval_expires_at : null,
    approvalStatus: null,
    connectionReady,
    remoteId,
    remoteUrl: typeof value.remote_url === "string" ? value.remote_url : null,
    recoveryReason: typeof value.recovery_reason === "string" ? value.recovery_reason : null,
    jobRevision: typeof value.revision === "number" && Number.isSafeInteger(value.revision) ? value.revision : null,
    capacityClosure: closure,
    jobId: typeof value.job_id === "string" ? value.job_id : null,
    approvalId: typeof value.approval_id === "string" ? value.approval_id : null,
  };
}
