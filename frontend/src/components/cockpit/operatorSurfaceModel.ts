// Operator terminal window data: types, normalizers and constants used only by
// OperatorSurfacePane (#1368). Moved verbatim from CockpitView.tsx.
import type { WorkflowRunRecord, WorkflowStepRecord } from "./inspector";
import { formatExtensionCompatibilityLabel, formatExtensionDiagnosticsSummary, shortIdentifier } from "./cockpitViewShared";
import type { CatalogItemInfo, ExtensionContributionInfo, ExtensionPackageInfo, ExtensionPermissionSummary, MarketplaceFlowInfo, RuntimeStatus } from "./cockpitViewTypes";

export interface OperatorControlPlaneRole {
  id: string;
  label: string;
  scope: string;
  summary: string;
  status: string;
  permissions: string[];
  boundaries: string[];
}

export interface OperatorControlPlaneGovernance {
  workspace_mode: string;
  review_posture: string;
  approval_mode: string;
  tool_policy_mode: string;
  mcp_policy_mode: string;
  delegation_enabled: boolean;
  workspace_dir?: string;
  roles: OperatorControlPlaneRole[];
}

export interface OperatorControlPlaneUsage {
  window_hours: number;
  llm_call_count: number;
  llm_cost_usd: number;
  input_tokens: number;
  output_tokens: number;
  user_triggered_llm_calls: number;
  autonomous_llm_calls: number;
  failure_count: number;
  pending_approvals: number;
  active_workflows: number;
  blocked_workflows: number;
}

export interface OperatorControlPlaneRuntimeExtensions {
  total: number;
  ready: number;
  degraded: number;
  governed: number;
  issue_count: number;
  degraded_connector_count: number;
}

export interface OperatorControlPlaneRuntimeContinuity {
  continuity_health: string;
  primary_surface?: string | null;
  recommended_focus?: string | null;
  actionable_thread_count: number;
  degraded_route_count: number;
  degraded_source_adapter_count: number;
  attention_presence_surface_count: number;
}

export interface OperatorControlPlaneHandoffEntry {
  id: string;
  kind: string;
  label: string;
  detail: string;
  status: string;
  thread_id?: string | null;
  thread_label?: string | null;
  continue_message?: string | null;
}

export interface OperatorControlPlaneReviewReceipt {
  id: string;
  title: string;
  summary: string;
  status: string;
  created_at: string;
  thread_id?: string | null;
  thread_label?: string | null;
}

export interface OperatorControlPlane {
  governance: OperatorControlPlaneGovernance;
  usage: OperatorControlPlaneUsage;
  runtime_posture: {
    runtime: RuntimeStatus;
    extensions: OperatorControlPlaneRuntimeExtensions;
    continuity: OperatorControlPlaneRuntimeContinuity;
  };
  handoff: {
    pending_approvals: OperatorControlPlaneHandoffEntry[];
    blocked_workflows: OperatorControlPlaneHandoffEntry[];
    follow_ups: OperatorControlPlaneHandoffEntry[];
    review_receipts: OperatorControlPlaneReviewReceipt[];
  };
}

export interface WorkflowOrchestrationStepFocus {
  kind: string;
  step_id?: string | null;
  tool?: string | null;
  status?: string | null;
  summary?: string | null;
  error_summary?: string | null;
  recovery_hint?: string | null;
  recovery_action_count: number;
  is_recoverable: boolean;
}

export interface WorkflowOrchestrationRecoveryDensity {
  recommended_path: string;
  approval_pending: boolean;
  boundary_blocked: boolean;
  retry_ready: boolean;
  checkpoint_ready: boolean;
  repair_ready: boolean;
  branch_ready: boolean;
  replay_ready: boolean;
  stalled: boolean;
  checkpoint_candidate_count: number;
  recovery_action_count: number;
  repair_action_types: string[];
  repair_hint?: string | null;
  failure_step_id?: string | null;
  failure_step_tool?: string | null;
}

export interface WorkflowOrchestrationOutputDebugger {
  family_run_count: number;
  branch_run_count: number;
  history_output_count: number;
  primary_output_path?: string | null;
  related_output_paths: string[];
  history_outputs: Array<{
    path: string;
    run_identity?: string | null;
    summary?: string | null;
    status?: string | null;
    branch_kind?: string | null;
    updated_at?: string | null;
    is_primary: boolean;
  }>;
  latest_branch_run_identity?: string | null;
  latest_branch_summary?: string | null;
  latest_branch_status?: string | null;
  latest_branch_output_path?: string | null;
  comparison_ready: boolean;
  checkpoint_labels: string[];
}

export interface WorkflowOrchestrationCondensationFidelity {
  state: string;
  watch_required: boolean;
  visible_step_count: number;
  total_step_count: number;
  preserved_path_count: number;
  history_output_count: number;
  branch_run_count: number;
  summary?: string | null;
}

export interface WorkflowOrchestrationAnticipatoryPlan {
  risk_level: string;
  anticipatory_ready: boolean;
  signal_count: number;
  signals: string[];
  summary?: string | null;
  backup_branch_ready: boolean;
  backup_branch_step_id?: string | null;
  backup_branch_label?: string | null;
  backup_branch_draft?: string | null;
  anticipatory_repair_draft?: string | null;
  family_failure_count: number;
}

export interface WorkflowOrchestrationSessionEntry {
  thread_id?: string | null;
  thread_label?: string | null;
  workflow_count: number;
  active_workflows: number;
  blocked_workflows: number;
  awaiting_approval_workflows: number;
  recoverable_workflows: number;
  latest_updated_at: string;
  lead_run_identity?: string | null;
  lead_workflow_name?: string | null;
  lead_status?: string | null;
  lead_summary?: string | null;
  continue_message?: string | null;
  lead_step_focus?: WorkflowOrchestrationStepFocus | null;
  total_step_count: number;
  compacted_step_count: number;
  compacted_workflow_count: number;
  long_running_workflow_count: number;
  artifact_count: number;
  lead_state_capsule?: string | null;
  boundary_blocked_workflows: number;
  repair_ready_workflows: number;
  branch_ready_workflows: number;
  anticipatory_ready_workflows: number;
  backup_branch_ready_workflows: number;
  fidelity_watch_workflows: number;
  stalled_workflows: number;
  output_debugger_ready_workflows: number;
  queue_state?: string | null;
  queue_position?: number;
  queue_reason?: string | null;
  attention_summary?: string | null;
  queue_draft?: string | null;
  handoff_draft?: string | null;
  lead_recommended_recovery_path?: string | null;
  lead_anticipatory_risk_level?: string | null;
  lead_anticipatory_summary?: string | null;
  lead_backup_branch_label?: string | null;
  lead_backup_branch_draft?: string | null;
  lead_anticipatory_repair_draft?: string | null;
  lead_condensation_fidelity_state?: string | null;
  lead_condensation_fidelity_summary?: string | null;
  lead_output_path?: string | null;
  lead_related_output_paths?: string[];
  lead_output_history?: WorkflowOrchestrationOutputDebugger["history_outputs"];
  lead_latest_branch_run_identity?: string | null;
  lead_latest_branch_summary?: string | null;
}

export interface WorkflowOrchestrationWorkflowEntry {
  id?: string | null;
  tool_name?: string | null;
  run_identity?: string | null;
  root_run_identity?: string | null;
  parent_run_identity?: string | null;
  workflow_name: string;
  summary: string;
  status: string;
  availability?: string | null;
  session_id?: string | null;
  started_at?: string;
  updated_at: string;
  thread_id?: string | null;
  thread_label?: string | null;
  continue_message?: string | null;
  thread_continue_message?: string | null;
  output_path?: string | null;
  artifact_paths?: string[];
  step_records?: Array<Record<string, unknown>>;
  pending_approval_count: number;
  pending_approval_ids?: string[];
  checkpoint_candidate_count: number;
  checkpoint_candidates?: Array<Record<string, unknown>>;
  retry_from_step_available: boolean;
  retry_from_step_draft?: string | null;
  replay_allowed?: boolean;
  replay_block_reason?: string | null;
  replay_recommended_actions?: Array<Record<string, unknown>>;
  step_focus?: WorkflowOrchestrationStepFocus | null;
  is_long_running: boolean;
  is_compacted: boolean;
  duration_minutes: number;
  step_count: number;
  visible_step_count: number;
  compacted_step_count: number;
  artifact_count: number;
  preserved_recovery_paths: string[];
  recent_step_labels: string[];
  state_capsule?: string | null;
  recovery_density?: WorkflowOrchestrationRecoveryDensity | null;
  output_debugger?: WorkflowOrchestrationOutputDebugger | null;
  condensation_fidelity?: WorkflowOrchestrationCondensationFidelity | null;
  anticipatory_plan?: WorkflowOrchestrationAnticipatoryPlan | null;
}

export interface OperatorWorkflowOrchestration {
  summary: {
    tracked_sessions: number;
    workflow_count: number;
    active_workflows: number;
    blocked_workflows: number;
    awaiting_approval_workflows: number;
    recoverable_workflows: number;
    long_running_workflows: number;
    compacted_workflows: number;
    total_step_count: number;
    compacted_step_count: number;
    boundary_blocked_workflows: number;
    repair_ready_workflows: number;
    branch_ready_workflows: number;
    anticipatory_ready_workflows: number;
    backup_branch_ready_workflows: number;
    fidelity_watch_workflows: number;
    stalled_workflows: number;
    output_debugger_ready_workflows: number;
    attention_sessions: number;
  };
  sessions: WorkflowOrchestrationSessionEntry[];
  workflows: WorkflowOrchestrationWorkflowEntry[];
}

export interface OperatorBackgroundSessionHandoff {
  available: boolean;
  target_type: string;
  continue_message?: string | null;
  workflow_name?: string | null;
  run_identity?: string | null;
  branch_kind?: string | null;
  branch_depth: number;
  artifact_paths: string[];
  resume_checkpoint_label?: string | null;
  summary?: string | null;
}

export interface OperatorBackgroundProcessEntry {
  process_id: string;
  pid?: number | null;
  command?: string | null;
  args: string[];
  cwd?: string | null;
  status?: string | null;
  started_at?: string | null;
  session_id?: string | null;
}

export interface OperatorBackgroundSessionEntry {
  session_id: string;
  title: string;
  latest_updated_at: string;
  last_message?: string | null;
  workflow_count: number;
  active_workflows: number;
  blocked_workflows: number;
  background_process_count: number;
  running_background_process_count: number;
  lead_workflow_name?: string | null;
  lead_workflow_status?: string | null;
  continue_message?: string | null;
  branch_handoff_available: boolean;
  branch_handoff: OperatorBackgroundSessionHandoff;
  lead_process?: OperatorBackgroundProcessEntry | null;
  background_processes: OperatorBackgroundProcessEntry[];
}

export interface OperatorBackgroundSessions {
  summary: {
    tracked_sessions: number;
    background_process_count: number;
    running_background_process_count: number;
    sessions_with_branch_handoff: number;
    sessions_with_active_workflows: number;
  };
  sessions: OperatorBackgroundSessionEntry[];
}

export interface OperatorM5JobRunReceipt {
  id: string;
  status: string;
  outcome?: string | null;
  approval_id?: string | null;
  workflow_run_identity?: string | null;
  error?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  audit_event_id?: string | null;
}

export interface OperatorM5JobEntry {
  id: string;
  name: string;
  status: string;
  enabled: boolean;
  trigger_type: string;
  trigger_label: string;
  action_type: string;
  action_label: string;
  session_id?: string | null;
  created_by_session_id?: string | null;
  next_run_at?: string | null;
  last_run_at?: string | null;
  last_outcome?: string | null;
  last_error?: string | null;
  last_approval_id?: string | null;
  run_count: number;
  run_history: OperatorM5JobRunReceipt[];
  lifecycle_controls: string[];
  audit_receipts: string[];
}

export interface OperatorM5DelegationPartition {
  id: string;
  specialist: string;
  owner: string;
  status: string;
  risk_level: string;
  task_summary: string;
  execution_boundaries: string[];
  delegated_tool_names: string[];
  artifact_count: number;
  review_state: string;
  trust_partition: {
    mode: string;
    background_capable: boolean;
    authenticated_source: boolean;
    credential_egress_policy_count: number;
    blocked: boolean;
  };
}

export interface OperatorM5QueueEntry {
  id: string;
  kind: string;
  label: string;
  status: string;
  detail: string;
  priority: string;
  thread_id?: string | null;
  continue_message?: string | null;
  checkpoint_ready: boolean;
  repair_ready: boolean;
  branch_ready: boolean;
  delegation_ready: boolean;
  approval_required: boolean;
  actions: string[];
}

export interface OperatorM5OperatingLayer {
  summary: {
    work_item_count: number;
    scheduled_job_count: number;
    routine_count: number;
    workflow_run_count: number;
    delegation_partition_count: number;
    active_work_count: number;
    paused_work_count: number;
    awaiting_approval_count: number;
    failed_work_count: number;
    repair_ready_count: number;
    checkpoint_ready_count: number;
    branch_ready_count: number;
    session_churn_risk_count: number;
    durable_run_receipt_count: number;
    operator_status: string;
    claim_boundary: string;
  };
  jobs: OperatorM5JobEntry[];
  routines: OperatorM5JobEntry[];
  delegations: OperatorM5DelegationPartition[];
  work_queue: OperatorM5QueueEntry[];
  missing_trigger_classes: string[];
  proof_receipts: string[];
}

export interface OperatorM6BehaviorReceipt {
  id: string;
  changed: boolean;
  changed_dimensions: string[];
  action_posture: string;
  intent_resolution: string;
  memory_confidence: string;
  evidence: string[];
  diagnostics: string[];
  receipt_contract: string;
}

export interface OperatorM6MemoryRecord {
  id: string;
  kind: string;
  status: string;
  summary: string;
  content: string;
  confidence: number;
  importance: number;
  reinforcement: number;
  last_confirmed_at?: string | null;
  updated_at: string;
  provenance: {
    source_session_id?: string | null;
    source_count: number;
    source_types: string[];
    has_source_receipt: boolean;
  };
  control: {
    pinned: boolean;
    corrected: boolean;
    forgotten: boolean;
    privacy_boundary: string;
    provider_writeback_allowed: boolean;
  };
  conflict: {
    superseded_by_memory_id?: string | null;
    superseded_reason?: string | null;
    archived_reason?: string | null;
  };
}

export interface OperatorM6ControlReceipt {
  id: string;
  action: string;
  event_type: string;
  memory_id?: string | null;
  summary: string;
  risk_level: string;
  session_id?: string | null;
  created_at: string;
  details: Record<string, unknown>;
}

export interface OperatorM6MemorySuperiority {
  summary: {
    operator_status: string;
    active_memory_count: number;
    superseded_memory_count: number;
    archived_memory_count: number;
    source_receipt_count: number;
    control_receipt_count: number;
    behavior_receipt_count: number;
    privacy_boundary_count: number;
    provider_writeback_blocked_count: number;
    memory_confidence: string;
    action_posture: string;
    claim_boundary: string;
  };
  behavior_receipts: OperatorM6BehaviorReceipt[];
  memory_records: OperatorM6MemoryRecord[];
  control_receipts: OperatorM6ControlReceipt[];
  privacy_boundaries: string[];
  reconciliation: Record<string, unknown>;
  benchmark: Record<string, unknown>;
  policy: Record<string, unknown>;
}

export interface OperatorM7Control {
  action: string;
  enabled: boolean;
  label: string;
  target_kind?: string | null;
  control_mode: string;
  receipt_required: boolean;
}

export interface OperatorM7Cockpit {
  summary: {
    operator_status: string;
    active_work_count: number;
    pending_approval_count: number;
    trust_boundary_count: number;
    memory_evidence_count: number;
    tool_call_count: number;
    artifact_count: number;
    job_count: number;
    delegation_count: number;
    background_session_count: number;
    recovery_action_count: number;
    fast_control_count: number;
    claim_boundary: string;
  };
  fast_controls: OperatorM7Control[];
  proof_receipts: string[];
  claim_boundaries: {
    source: string;
    not_claimed: string[];
  };
}

export interface OperatorEngineeringMemorySessionMatch {
  session_id?: string | null;
  title?: string | null;
  matched_at?: string | null;
  snippet?: string | null;
  source?: string | null;
}

export interface OperatorEngineeringMemoryBundle {
  reference: string;
  target_kind: string;
  repository_reference?: string | null;
  latest_updated_at: string;
  workflow_count: number;
  approval_count: number;
  audit_event_count: number;
  session_match_count: number;
  thread_ids: string[];
  thread_labels: string[];
  artifact_paths: string[];
  continue_message?: string | null;
  session_matches: OperatorEngineeringMemorySessionMatch[];
}

export interface OperatorEngineeringMemory {
  summary: {
    query?: string | null;
    tracked_bundles: number;
    repository_bundle_count: number;
    pull_request_bundle_count: number;
    work_item_bundle_count: number;
    search_match_count: number;
  };
  bundles: OperatorEngineeringMemoryBundle[];
}

export interface OperatorContinuityGraphSessionEntry {
  id: string;
  kind: string;
  title: string;
  summary?: string | null;
  updated_at: string;
  thread_id?: string | null;
  continue_message?: string | null;
  metadata: {
    pending_notification_count: number;
    queued_insight_count: number;
    recent_intervention_count: number;
    item_count: number;
    primary_surface?: string | null;
    continuity_surface?: string | null;
    workflow_count: number;
    approval_count: number;
    notification_count: number;
    intervention_count: number;
    artifact_count: number;
    linked_item_count: number;
  };
}

export interface OperatorContinuityGraph {
  summary: {
    continuity_health?: string | null;
    primary_surface?: string | null;
    recommended_focus?: string | null;
    tracked_sessions: number;
    workflow_count: number;
    approval_count: number;
    notification_count: number;
    queued_insight_count: number;
    intervention_count: number;
    artifact_count: number;
    edge_count: number;
  };
  sessions: OperatorContinuityGraphSessionEntry[];
}

export interface ImportedCapabilityFamilySummary {
  type: string;
  label: string;
  total: number;
  installed: number;
  ready: number;
  attention: number;
  approval: number;
  contractCount: number;
  packages: string[];
  entries: Array<{
    packageId: string;
    packageLabel: string;
    contribution: ExtensionContributionInfo;
  }>;
}

export interface ExtensionGovernanceSummary {
  packageId: string;
  label: string;
  riskLevel: string;
  status: string;
  detail: string;
  packageInfo: ExtensionPackageInfo;
}

export interface GovernedExtensionConsoleRow {
  id: string;
  kind: "installed" | "marketplace";
  label: string;
  status: string;
  source: string;
  trust: string;
  publisher: string;
  version: string;
  compatibility: string;
  health: string;
  permissions: string;
  risk: string;
  provenance: string;
  contributionFamilies: string;
  actionReadiness: string;
  actionReady: boolean;
  rollback: string;
  rollbackReceipt: string | null;
  rollbackSnapshotId: string | null;
  reasons: string[];
  alternatives: string[];
  extensionPackage?: ExtensionPackageInfo;
  catalogItem?: CatalogItemInfo;
  marketplaceFlow?: MarketplaceFlowInfo;
}

export interface OperatorWorkflowOrchestrationEntry {
  id: string;
  threadId: string | null;
  threadLabel: string;
  workflowCount: number;
  activeWorkflows: number;
  blockedWorkflows: number;
  awaitingApprovalWorkflows: number;
  recoverableWorkflows: number;
  latestUpdatedAt: string;
  continueMessage: string | null;
  leadWorkflowName: string | null;
  leadStatus: string | null;
  leadSummary: string | null;
  leadStepFocus: WorkflowOrchestrationStepFocus | null;
  leadStateCapsule: string | null;
  totalStepCount: number;
  visibleStepCount: number;
  compactedStepCount: number;
  compactedWorkflowCount: number;
  longRunningWorkflowCount: number;
  artifactCount: number;
  recentStepLabels: string[];
  queueState: string | null;
  attentionSummary: string | null;
  queuePosition: number;
  queueReason: string | null;
  repairReadyWorkflows: number;
  branchReadyWorkflows: number;
  anticipatoryReadyWorkflows: number;
  backupBranchReadyWorkflows: number;
  fidelityWatchWorkflows: number;
  stalledWorkflows: number;
  outputDebuggerReadyWorkflows: number;
  queueDraft: string | null;
  handoffDraft: string | null;
  backupBranchDraft: string | null;
  backupBranchLabel: string | null;
  anticipatoryRepairDraft: string | null;
  anticipatoryRiskLevel: string | null;
  anticipatorySummary: string | null;
  condensationFidelityState: string | null;
  condensationFidelitySummary: string | null;
  leadRecommendedRecoveryPath: string | null;
  leadRelatedOutputPaths: string[];
  leadOutputHistory: WorkflowOrchestrationOutputDebugger["history_outputs"];
  leadLatestBranchSummary: string | null;
  workflow: WorkflowRunRecord | null;
  latestBranchWorkflow: WorkflowRunRecord | null;
  latestFailure: { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null;
  outputPath: string | null;
  compareOutputPath: string | null;
}

export interface OperatorBackgroundSupervisionEntry {
  id: string;
  sessionId: string;
  title: string;
  detail: string;
  meta: string;
  threadId: string | null;
  continueMessage: string | null;
  workflow: WorkflowRunRecord | null;
  latestBranch: WorkflowRunRecord | null;
  outputPath: string | null;
}

export interface OperatorEngineeringMemoryEntry {
  id: string;
  reference: string;
  detail: string;
  meta: string;
  threadId: string | null;
  continueMessage: string | null;
}

export function formatExtensionPublisherLabel(
  value: { name: string; homepage?: string | null; support?: string | null } | null | undefined,
): string | null {
  if (!value?.name?.trim()) return null;
  return `publisher ${value.name.trim()}`;
}

export function formatExtensionPermissionSummary(
  summary: ExtensionPermissionSummary | null | undefined,
  contributions: ExtensionContributionInfo[] = [],
): string {
  const parts: string[] = [];
  if (summary) {
    parts.push(summary.status.replace(/_/g, " "));
    const missingPermissions = summarizeMissingPermissions(summary);
    if (missingPermissions.length) {
      parts.push(`missing ${missingPermissions.join(", ")}`);
    }
  }
  const missingContributionTools = Array.from(new Set(
    contributions.flatMap((item) => item.permission_profile?.missing_tools ?? []),
  ));
  const missingContributionBoundaries = Array.from(new Set(
    contributions.flatMap((item) => item.permission_profile?.missing_execution_boundaries ?? []),
  ));
  if (missingContributionTools.length) {
    parts.push(`tools ${missingContributionTools.slice(0, 3).join(", ")}`);
  }
  if (missingContributionBoundaries.length) {
    parts.push(`boundaries ${missingContributionBoundaries.slice(0, 3).join(", ")}`);
  }
  const approvalCount = contributions.filter((item) => (
    item.permission_profile?.requires_approval || item.requires_approval || item.approval_behavior === "always"
  )).length;
  if (approvalCount) {
    parts.push(`${approvalCount} approval gated`);
  }
  return parts.length ? parts.join(" · ") : "permissions not declared";
}

export function summarizeExtensionContributionFamilies(contributions: ExtensionContributionInfo[]): string {
  if (!contributions.length) return "no contribution families";
  const counts = contributions.reduce<Record<string, { total: number; ready: number; attention: number }>>((acc, contribution) => {
    const key = contribution.type;
    const current = acc[key] ?? { total: 0, ready: 0, attention: 0 };
    current.total += 1;
    if (isContributionActive(contribution)) {
      current.ready += 1;
    }
    const state = (contribution.status ?? contribution.health?.state ?? "").toLowerCase();
    if (
      ["blocked", "degraded", "disabled", "invalid", "invalid_config", "requires_config", "revoked", "unloaded"].includes(state)
      || contribution.loaded === false
      || contribution.permission_profile?.status === "missing_permissions"
    ) {
      current.attention += 1;
    }
    acc[key] = current;
    return acc;
  }, {});
  return Object.entries(counts)
    .map(([type, count]) => {
      const label = IMPORTED_CAPABILITY_FAMILY_DEFS.find((item) => item.type === type)?.label ?? type.replace(/_/g, " ");
      return `${label} ${count.ready}/${count.total}${count.attention ? ` · ${count.attention} attention` : ""}`;
    })
    .slice(0, 4)
    .join(" · ");
}

export function summarizeCatalogContributionFamilies(item: CatalogItemInfo, flow: MarketplaceFlowInfo | null): string {
  const families = item.contribution_types?.length
    ? item.contribution_types
    : flow?.contribution_types ?? [];
  return families.length
    ? families.slice(0, 4).map((family) => family.replace(/_/g, " ")).join(" · ")
    : "families pending manifest";
}

export function issueMessageFromUnknown(value: unknown): string | null {
  if (typeof value === "string" && value.trim()) return value.trim();
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const message = typeof record.message === "string"
    ? record.message
    : typeof record.detail === "string"
      ? record.detail
      : typeof record.code === "string"
        ? record.code
        : null;
  return message?.trim() || null;
}

export function extensionPackageReceipt(extensionPackage: ExtensionPackageInfo): string | null {
  return extensionPackage.lifecycle?.rollback_snapshots?.[0]?.id
    ?? extensionPackage.rollback_receipt_id
    ?? extensionPackage.rollback_receipt_path
    ?? extensionPackage.lifecycle_receipt_id
    ?? null;
}

export function extensionPackageRollbackSnapshotId(extensionPackage: ExtensionPackageInfo): string | null {
  return extensionPackage.lifecycle?.rollback_snapshots?.[0]?.id ?? null;
}

export function extensionPackageQuarantined(extensionPackage: ExtensionPackageInfo): boolean {
  return extensionPackage.status === "quarantined"
    || Boolean(extensionPackage.lifecycle?.quarantine?.active);
}

export function extensionPackageRevoked(extensionPackage: ExtensionPackageInfo): boolean {
  return ["revoked", "removed", "disabled_revoked"].includes(extensionPackage.status)
    || ["revoked", "revocation_active", "blocked_revoked"].includes(extensionPackage.revocation_state ?? "");
}

export function buildInstalledExtensionConsoleRow(
  extensionPackage: ExtensionPackageInfo,
  catalogItem: CatalogItemInfo | null,
): GovernedExtensionConsoleRow {
  const receipt = extensionPackageReceipt(extensionPackage);
  const rollbackSnapshotId = extensionPackageRollbackSnapshotId(extensionPackage);
  const revoked = extensionPackageRevoked(extensionPackage);
  const quarantined = extensionPackageQuarantined(extensionPackage);
  const issueReasons = [
    ...extensionPackage.issues.map((issue) => `${issue.severity}: ${issue.message}`),
    ...extensionPackage.load_errors.map((error) => `load ${error.phase}: ${error.message}`),
    ...(extensionPackage.diagnostics_summary?.highlighted_messages ?? []),
    extensionPackage.compatibility?.compatible === false ? "incompatible with current Seraph build" : null,
    extensionPackage.permission_summary?.ok === false ? formatExtensionPermissionSummary(extensionPackage.permission_summary, extensionPackage.contributions) : null,
    extensionPackage.approval_profile?.requires_lifecycle_approval ? "lifecycle review required before privileged change" : null,
    extensionPackage.approval_profile?.requires_runtime_approval ? `runtime approval ${extensionPackage.approval_profile.runtime_behavior}` : null,
    revoked ? `revocation ${extensionPackage.revocation_state ?? extensionPackage.status}` : null,
    quarantined ? `quarantine ${extensionPackage.lifecycle?.quarantine?.reason ?? "active"}` : null,
  ].filter((reason): reason is string => Boolean(reason));
  const updateReady = Boolean(catalogItem?.update_available);
  const actionReady = !revoked && !quarantined && extensionPackage.compatibility?.compatible !== false && extensionPackage.status === "ready";
  const alternatives = [
    extensionPackage.disable_supported && !revoked && !quarantined ? "disable live" : null,
    extensionPackage.removable && !revoked ? "remove live" : null,
    !revoked && !quarantined ? "quarantine live" : null,
    quarantined ? "re-entry review" : null,
    "review live",
  ].filter((item): item is string => Boolean(item));
  return {
    id: `installed:${extensionPackage.id}`,
    kind: "installed",
    label: extensionPackage.display_name,
    status: extensionPackage.review_state
      ? `${extensionPackage.status} · review ${extensionPackage.review_state.replace(/_/g, " ")}`
      : extensionPackage.status,
    source: `${extensionPackage.location} · ${extensionPackage.source}`,
    trust: extensionPackage.trust,
    publisher: extensionPackage.publisher?.name ?? "publisher unknown",
    version: catalogItem?.update_available && catalogItem.version
      ? `${catalogItem.installed_version ?? extensionPackage.version ?? "installed"} -> ${catalogItem.version}`
      : extensionPackage.version_line ?? extensionPackage.version ?? "version unknown",
    compatibility: formatExtensionCompatibilityLabel(extensionPackage.compatibility) ?? "compatibility not declared",
    health: [
      formatExtensionDiagnosticsSummary(extensionPackage.diagnostics_summary),
      extensionPackage.connector_summary
        ? `connectors ${extensionPackage.connector_summary.ready}/${extensionPackage.connector_summary.total} ready`
        : null,
      extensionPackage.load_errors.length ? `${extensionPackage.load_errors.length} load errors` : null,
    ].filter(Boolean).join(" · ") || `${extensionPackage.status} · diagnostics pending`,
    permissions: formatExtensionPermissionSummary(extensionPackage.permission_summary, extensionPackage.contributions),
    risk: extensionPackage.permission_summary?.risk_level ?? extensionPackage.approval_profile?.risk_level ?? "risk unknown",
    provenance: [
      `manifest ${extensionPackage.kind}`,
      extensionPackage.location,
      extensionPackage.provenance?.source ? `source ${String(extensionPackage.provenance.source)}` : null,
    ].filter(Boolean).join(" · "),
    contributionFamilies: summarizeExtensionContributionFamilies(extensionPackage.contributions),
    actionReadiness: revoked
      ? "revoked · lifecycle actions blocked"
      : quarantined
        ? "quarantined · re-entry required"
        : updateReady
        ? "update ready"
        : actionReady
          ? "live controls ready"
          : issueReasons.length
            ? "guarded · review required"
            : "action readiness unknown",
    actionReady: actionReady || updateReady,
    rollback: receipt
      ? `rollback ready · receipt ${shortIdentifier(receipt, 18)}`
      : "rollback unavailable · no backend receipt",
    rollbackReceipt: receipt,
    rollbackSnapshotId,
    reasons: issueReasons.length ? issueReasons : ["no blocking reasons reported"],
    alternatives,
    extensionPackage,
    catalogItem: catalogItem ?? undefined,
  };
}

export function buildCatalogExtensionConsoleRow(
  item: CatalogItemInfo,
  flow: MarketplaceFlowInfo | null,
): GovernedExtensionConsoleRow {
  const issueReasons = [
    ...(item.issues ?? []).map(issueMessageFromUnknown),
    ...(item.load_errors ?? []).map(issueMessageFromUnknown).map((message) => (message ? `load error: ${message}` : null)),
    ...(item.diagnostics_summary?.highlighted_messages ?? []),
    ...(item.blocking_reasons ?? []),
    ...(flow?.blocking_reasons ?? []),
    item.compatibility?.compatible === false ? "incompatible with current Seraph build" : null,
    item.status && item.status !== "ready" ? `catalog status ${item.status.replace(/_/g, " ")}` : null,
    item.permission_summary?.ok === false ? formatExtensionPermissionSummary(item.permission_summary) : null,
    item.approval_profile?.requires_lifecycle_approval ? "lifecycle approval required before install/update" : null,
  ].filter((reason): reason is string => Boolean(reason));
  const blocked = item.compatibility?.compatible === false
    || item.status === "blocked"
    || item.status === "revoked"
    || flow?.availability === "blocked";
  const needsReview = issueReasons.length > 0
    || item.status === "attention"
    || item.status === "degraded"
    || flow?.availability === "attention"
    || flow?.availability === "partial";
  const actionReady = !blocked && !needsReview;
  return {
    id: `catalog:${item.catalog_id ?? item.name}`,
    kind: "marketplace",
    label: item.name,
    status: [
      item.installed && item.update_available ? "update" : item.installed ? "installed" : "installable",
      flow?.availability ? `flow ${flow.availability}` : null,
      item.status && item.status !== "ready" ? item.status.replace(/_/g, " ") : null,
    ].filter(Boolean).join(" · "),
    source: item.source ?? (item.bundled ? "bundled catalog" : "catalog marketplace"),
    trust: item.trust ?? "trust not declared",
    publisher: item.publisher?.name ?? "publisher unknown",
    version: item.installed && item.update_available
      ? `${item.installed_version ?? "installed"} -> ${item.version ?? "candidate"}`
      : item.version_line ?? item.version ?? "version unknown",
    compatibility: formatExtensionCompatibilityLabel(item.compatibility) ?? "compatibility not declared",
    health: [
      formatExtensionDiagnosticsSummary(item.diagnostics_summary),
      item.doctor_ok === false ? "doctor blocked" : null,
      item.load_errors?.length ? `${item.load_errors.length} load errors` : null,
    ].filter(Boolean).join(" · ") || "catalog health pending manifest",
    permissions: formatExtensionPermissionSummary(item.permission_summary),
    risk: item.risk_level ?? item.permission_summary?.risk_level ?? item.approval_profile?.risk_level ?? "risk unknown",
    provenance: [
      item.catalog_id ? `catalog ${item.catalog_id}` : "catalog",
      item.category ? `category ${item.category}` : null,
      flow?.id ? `flow ${flow.id}` : null,
    ].filter(Boolean).join(" · "),
    contributionFamilies: summarizeCatalogContributionFamilies(item, flow),
    actionReadiness: blocked
      ? "blocked · install guarded"
      : needsReview
        ? "review required · install guarded"
        : item.installed && item.update_available
          ? "update ready"
          : "install ready",
    actionReady,
    rollback: "rollback unavailable · package not installed with receipt",
    rollbackReceipt: null,
    rollbackSnapshotId: null,
    reasons: issueReasons.length ? issueReasons : ["no blocking reasons reported"],
    alternatives: ["draft review", ...(item.recommended_actions?.length ? ["repair action available"] : [])],
    catalogItem: item,
    marketplaceFlow: flow ?? undefined,
  };
}

export const IMPORTED_CAPABILITY_FAMILY_DEFS = [
  { type: "toolset_presets", label: "toolsets" },
  { type: "context_packs", label: "context packs" },
  { type: "browser_providers", label: "browser providers" },
  { type: "automation_triggers", label: "automation triggers" },
  { type: "messaging_connectors", label: "messaging" },
  { type: "speech_profiles", label: "speech" },
  { type: "node_adapters", label: "node adapters" },
  { type: "canvas_outputs", label: "canvas outputs" },
  { type: "workflow_runtimes", label: "workflow runtimes" },
  { type: "channel_adapters", label: "channel adapters" },
  { type: "observer_definitions", label: "observer sources" },
] as const;

export function summarizeMissingPermissions(summary: ExtensionPermissionSummary | null | undefined): string[] {
  if (!summary) return [];
  const parts: string[] = [];
  if (summary.missing.network === true) {
    parts.push("network");
  }
  if (Array.isArray(summary.missing.tools) && summary.missing.tools.length) {
    parts.push(`${summary.missing.tools.length} tool${summary.missing.tools.length === 1 ? "" : "s"}`);
  }
  if (
    Array.isArray(summary.missing.execution_boundaries)
    && summary.missing.execution_boundaries.length
  ) {
    parts.push(`${summary.missing.execution_boundaries.length} ${summary.missing.execution_boundaries.length === 1 ? "boundary" : "boundaries"}`);
  }
  return parts;
}

export function formatExtensionGovernanceSummary(extensionPackage: ExtensionPackageInfo): string | null {
  const parts: string[] = [];
  const missingPermissions = summarizeMissingPermissions(extensionPackage.permission_summary);
  if (missingPermissions.length) {
    parts.push(`missing ${missingPermissions.join(", ")}`);
  }
  if (extensionPackage.approval_profile?.requires_lifecycle_approval) {
    parts.push("lifecycle approval");
  }
  if (extensionPackage.approval_profile?.requires_runtime_approval) {
    parts.push("runtime approval");
  }
  const degradedConnectors = extensionPackage.diagnostics_summary?.degraded_connector_count ?? 0;
  if (degradedConnectors > 0) {
    parts.push(`${degradedConnectors} degraded ${degradedConnectors === 1 ? "connector" : "connectors"}`);
  }
  return parts.length ? parts.join(" · ") : null;
}

export function isContributionActive(contribution: ExtensionContributionInfo): boolean {
  const status = (contribution.status ?? contribution.health?.state ?? "").trim().toLowerCase();
  if (contribution.loaded === false) return false;
  if (contribution.enabled === false) return false;
  if (contribution.health?.enabled === false) return false;
  if (contribution.configured === false || contribution.health?.configured === false) return false;
  return ![
    "planned",
    "requires_config",
    "invalid",
    "invalid_config",
    "overridden",
    "disabled",
    "unloaded",
  ].includes(status);
}

export function normalizeOperatorControlPlane(value: unknown): OperatorControlPlane | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const governance = record.governance;
  const usage = record.usage;
  const runtimePosture = record.runtime_posture;
  const handoff = record.handoff;
  if (
    !governance || typeof governance !== "object" || Array.isArray(governance)
    || !usage || typeof usage !== "object" || Array.isArray(usage)
    || !runtimePosture || typeof runtimePosture !== "object" || Array.isArray(runtimePosture)
    || !handoff || typeof handoff !== "object" || Array.isArray(handoff)
  ) {
    return null;
  }
  const governanceRecord = governance as Record<string, unknown>;
  const usageRecord = usage as Record<string, unknown>;
  const runtimePostureRecord = runtimePosture as Record<string, unknown>;
  const handoffRecord = handoff as Record<string, unknown>;
  const runtime = runtimePostureRecord.runtime;
  const extensions = runtimePostureRecord.extensions;
  const continuity = runtimePostureRecord.continuity;
  if (
    !runtime || typeof runtime !== "object" || Array.isArray(runtime)
    || !extensions || typeof extensions !== "object" || Array.isArray(extensions)
    || !continuity || typeof continuity !== "object" || Array.isArray(continuity)
  ) {
    return null;
  }
  return {
    governance: {
      workspace_mode: typeof governanceRecord.workspace_mode === "string" ? governanceRecord.workspace_mode : "unknown",
      review_posture: typeof governanceRecord.review_posture === "string" ? governanceRecord.review_posture : "",
      approval_mode: typeof governanceRecord.approval_mode === "string" ? governanceRecord.approval_mode : "unknown",
      tool_policy_mode: typeof governanceRecord.tool_policy_mode === "string" ? governanceRecord.tool_policy_mode : "unknown",
      mcp_policy_mode: typeof governanceRecord.mcp_policy_mode === "string" ? governanceRecord.mcp_policy_mode : "unknown",
      delegation_enabled: Boolean(governanceRecord.delegation_enabled),
      workspace_dir: typeof governanceRecord.workspace_dir === "string" ? governanceRecord.workspace_dir : undefined,
      roles: Array.isArray(governanceRecord.roles)
        ? governanceRecord.roles.flatMap((entry) => (
          entry && typeof entry === "object" && !Array.isArray(entry)
            ? [{
              id: typeof (entry as Record<string, unknown>).id === "string" ? String((entry as Record<string, unknown>).id) : "role",
              label: typeof (entry as Record<string, unknown>).label === "string" ? String((entry as Record<string, unknown>).label) : "role",
              scope: typeof (entry as Record<string, unknown>).scope === "string" ? String((entry as Record<string, unknown>).scope) : "unknown",
              summary: typeof (entry as Record<string, unknown>).summary === "string" ? String((entry as Record<string, unknown>).summary) : "",
              status: typeof (entry as Record<string, unknown>).status === "string" ? String((entry as Record<string, unknown>).status) : "unknown",
              permissions: Array.isArray((entry as Record<string, unknown>).permissions)
                ? ((entry as Record<string, unknown>).permissions as unknown[]).filter((item): item is string => typeof item === "string")
                : [],
              boundaries: Array.isArray((entry as Record<string, unknown>).boundaries)
                ? ((entry as Record<string, unknown>).boundaries as unknown[]).filter((item): item is string => typeof item === "string")
                : [],
            }]
            : []
        ))
        : [],
    },
    usage: {
      window_hours: typeof usageRecord.window_hours === "number" ? usageRecord.window_hours : 24,
      llm_call_count: typeof usageRecord.llm_call_count === "number" ? usageRecord.llm_call_count : 0,
      llm_cost_usd: typeof usageRecord.llm_cost_usd === "number" ? usageRecord.llm_cost_usd : 0,
      input_tokens: typeof usageRecord.input_tokens === "number" ? usageRecord.input_tokens : 0,
      output_tokens: typeof usageRecord.output_tokens === "number" ? usageRecord.output_tokens : 0,
      user_triggered_llm_calls: typeof usageRecord.user_triggered_llm_calls === "number" ? usageRecord.user_triggered_llm_calls : 0,
      autonomous_llm_calls: typeof usageRecord.autonomous_llm_calls === "number" ? usageRecord.autonomous_llm_calls : 0,
      failure_count: typeof usageRecord.failure_count === "number" ? usageRecord.failure_count : 0,
      pending_approvals: typeof usageRecord.pending_approvals === "number" ? usageRecord.pending_approvals : 0,
      active_workflows: typeof usageRecord.active_workflows === "number" ? usageRecord.active_workflows : 0,
      blocked_workflows: typeof usageRecord.blocked_workflows === "number" ? usageRecord.blocked_workflows : 0,
    },
    runtime_posture: {
      runtime: runtime as RuntimeStatus,
      extensions: extensions as OperatorControlPlaneRuntimeExtensions,
      continuity: continuity as OperatorControlPlaneRuntimeContinuity,
    },
    handoff: {
      pending_approvals: Array.isArray(handoffRecord.pending_approvals)
        ? handoffRecord.pending_approvals as OperatorControlPlaneHandoffEntry[]
        : [],
      blocked_workflows: Array.isArray(handoffRecord.blocked_workflows)
        ? handoffRecord.blocked_workflows as OperatorControlPlaneHandoffEntry[]
        : [],
      follow_ups: Array.isArray(handoffRecord.follow_ups)
        ? handoffRecord.follow_ups as OperatorControlPlaneHandoffEntry[]
        : [],
      review_receipts: Array.isArray(handoffRecord.review_receipts)
        ? handoffRecord.review_receipts as OperatorControlPlaneReviewReceipt[]
        : [],
    },
  };
}

export function normalizeWorkflowOrchestration(value: unknown): OperatorWorkflowOrchestration | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  const normalizeStepFocus = (entry: unknown): WorkflowOrchestrationStepFocus | null => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
      return null;
    }
    const step = entry as Record<string, unknown>;
    return {
      kind: typeof step.kind === "string" ? step.kind : "latest",
      step_id: typeof step.step_id === "string" ? step.step_id : null,
      tool: typeof step.tool === "string" ? step.tool : null,
      status: typeof step.status === "string" ? step.status : null,
      summary: typeof step.summary === "string" ? step.summary : null,
      error_summary: typeof step.error_summary === "string" ? step.error_summary : null,
      recovery_hint: typeof step.recovery_hint === "string" ? step.recovery_hint : null,
      recovery_action_count: typeof step.recovery_action_count === "number" ? step.recovery_action_count : 0,
      is_recoverable: Boolean(step.is_recoverable),
    };
  };
  const normalizeRecoveryDensity = (entry: unknown): WorkflowOrchestrationRecoveryDensity | null => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
      return null;
    }
    const record = entry as Record<string, unknown>;
    return {
      recommended_path: typeof record.recommended_path === "string" ? record.recommended_path : "observe",
      approval_pending: Boolean(record.approval_pending),
      boundary_blocked: Boolean(record.boundary_blocked),
      retry_ready: Boolean(record.retry_ready),
      checkpoint_ready: Boolean(record.checkpoint_ready),
      repair_ready: Boolean(record.repair_ready),
      branch_ready: Boolean(record.branch_ready),
      replay_ready: Boolean(record.replay_ready),
      stalled: Boolean(record.stalled),
      checkpoint_candidate_count: typeof record.checkpoint_candidate_count === "number" ? record.checkpoint_candidate_count : 0,
      recovery_action_count: typeof record.recovery_action_count === "number" ? record.recovery_action_count : 0,
      repair_action_types: Array.isArray(record.repair_action_types)
        ? record.repair_action_types.filter((item): item is string => typeof item === "string")
        : [],
      repair_hint: typeof record.repair_hint === "string" ? record.repair_hint : null,
      failure_step_id: typeof record.failure_step_id === "string" ? record.failure_step_id : null,
      failure_step_tool: typeof record.failure_step_tool === "string" ? record.failure_step_tool : null,
    };
  };
  const normalizeOutputDebugger = (entry: unknown): WorkflowOrchestrationOutputDebugger | null => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
      return null;
    }
    const record = entry as Record<string, unknown>;
    return {
      family_run_count: typeof record.family_run_count === "number" ? record.family_run_count : 0,
      branch_run_count: typeof record.branch_run_count === "number" ? record.branch_run_count : 0,
      history_output_count: typeof record.history_output_count === "number" ? record.history_output_count : 0,
      primary_output_path: typeof record.primary_output_path === "string" ? record.primary_output_path : null,
      related_output_paths: Array.isArray(record.related_output_paths)
        ? record.related_output_paths.filter((item): item is string => typeof item === "string")
        : [],
      history_outputs: Array.isArray(record.history_outputs)
        ? record.history_outputs.flatMap((entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
            return [];
          }
          const item = entry as Record<string, unknown>;
          const path = typeof item.path === "string" ? item.path : null;
          if (!path) {
            return [];
          }
          return [{
            path,
            run_identity: typeof item.run_identity === "string" ? item.run_identity : null,
            summary: typeof item.summary === "string" ? item.summary : null,
            status: typeof item.status === "string" ? item.status : null,
            branch_kind: typeof item.branch_kind === "string" ? item.branch_kind : null,
            updated_at: typeof item.updated_at === "string" ? item.updated_at : null,
            is_primary: Boolean(item.is_primary),
          }];
        })
        : [],
      latest_branch_run_identity: typeof record.latest_branch_run_identity === "string" ? record.latest_branch_run_identity : null,
      latest_branch_summary: typeof record.latest_branch_summary === "string" ? record.latest_branch_summary : null,
      latest_branch_status: typeof record.latest_branch_status === "string" ? record.latest_branch_status : null,
      latest_branch_output_path: typeof record.latest_branch_output_path === "string" ? record.latest_branch_output_path : null,
      comparison_ready: Boolean(record.comparison_ready),
      checkpoint_labels: Array.isArray(record.checkpoint_labels)
        ? record.checkpoint_labels.filter((item): item is string => typeof item === "string")
        : [],
    };
  };
  const normalizeCondensationFidelity = (entry: unknown): WorkflowOrchestrationCondensationFidelity | null => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
      return null;
    }
    const fidelity = entry as Record<string, unknown>;
    return {
      state: typeof fidelity.state === "string" ? fidelity.state : "unknown",
      watch_required: Boolean(fidelity.watch_required),
      visible_step_count: typeof fidelity.visible_step_count === "number" ? fidelity.visible_step_count : 0,
      total_step_count: typeof fidelity.total_step_count === "number" ? fidelity.total_step_count : 0,
      preserved_path_count: typeof fidelity.preserved_path_count === "number" ? fidelity.preserved_path_count : 0,
      history_output_count: typeof fidelity.history_output_count === "number" ? fidelity.history_output_count : 0,
      branch_run_count: typeof fidelity.branch_run_count === "number" ? fidelity.branch_run_count : 0,
      summary: typeof fidelity.summary === "string" ? fidelity.summary : null,
    };
  };
  const normalizeAnticipatoryPlan = (entry: unknown): WorkflowOrchestrationAnticipatoryPlan | null => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) {
      return null;
    }
    const plan = entry as Record<string, unknown>;
    return {
      risk_level: typeof plan.risk_level === "string" ? plan.risk_level : "unknown",
      anticipatory_ready: Boolean(plan.anticipatory_ready),
      signal_count: typeof plan.signal_count === "number" ? plan.signal_count : 0,
      signals: Array.isArray(plan.signals)
        ? plan.signals.filter((item): item is string => typeof item === "string")
        : [],
      summary: typeof plan.summary === "string" ? plan.summary : null,
      backup_branch_ready: Boolean(plan.backup_branch_ready),
      backup_branch_step_id: typeof plan.backup_branch_step_id === "string" ? plan.backup_branch_step_id : null,
      backup_branch_label: typeof plan.backup_branch_label === "string" ? plan.backup_branch_label : null,
      backup_branch_draft: typeof plan.backup_branch_draft === "string" ? plan.backup_branch_draft : null,
      anticipatory_repair_draft: typeof plan.anticipatory_repair_draft === "string" ? plan.anticipatory_repair_draft : null,
      family_failure_count: typeof plan.family_failure_count === "number" ? plan.family_failure_count : 0,
    };
  };
  return {
    summary: {
      tracked_sessions: typeof summaryRecord.tracked_sessions === "number" ? summaryRecord.tracked_sessions : 0,
      workflow_count: typeof summaryRecord.workflow_count === "number" ? summaryRecord.workflow_count : 0,
      active_workflows: typeof summaryRecord.active_workflows === "number" ? summaryRecord.active_workflows : 0,
      blocked_workflows: typeof summaryRecord.blocked_workflows === "number" ? summaryRecord.blocked_workflows : 0,
      awaiting_approval_workflows: typeof summaryRecord.awaiting_approval_workflows === "number" ? summaryRecord.awaiting_approval_workflows : 0,
      recoverable_workflows: typeof summaryRecord.recoverable_workflows === "number" ? summaryRecord.recoverable_workflows : 0,
      long_running_workflows: typeof summaryRecord.long_running_workflows === "number" ? summaryRecord.long_running_workflows : 0,
      compacted_workflows: typeof summaryRecord.compacted_workflows === "number" ? summaryRecord.compacted_workflows : 0,
      total_step_count: typeof summaryRecord.total_step_count === "number" ? summaryRecord.total_step_count : 0,
      compacted_step_count: typeof summaryRecord.compacted_step_count === "number" ? summaryRecord.compacted_step_count : 0,
      boundary_blocked_workflows: typeof summaryRecord.boundary_blocked_workflows === "number" ? summaryRecord.boundary_blocked_workflows : 0,
      repair_ready_workflows: typeof summaryRecord.repair_ready_workflows === "number" ? summaryRecord.repair_ready_workflows : 0,
      branch_ready_workflows: typeof summaryRecord.branch_ready_workflows === "number" ? summaryRecord.branch_ready_workflows : 0,
      anticipatory_ready_workflows: typeof summaryRecord.anticipatory_ready_workflows === "number" ? summaryRecord.anticipatory_ready_workflows : 0,
      backup_branch_ready_workflows: typeof summaryRecord.backup_branch_ready_workflows === "number" ? summaryRecord.backup_branch_ready_workflows : 0,
      fidelity_watch_workflows: typeof summaryRecord.fidelity_watch_workflows === "number" ? summaryRecord.fidelity_watch_workflows : 0,
      stalled_workflows: typeof summaryRecord.stalled_workflows === "number" ? summaryRecord.stalled_workflows : 0,
      output_debugger_ready_workflows: typeof summaryRecord.output_debugger_ready_workflows === "number" ? summaryRecord.output_debugger_ready_workflows : 0,
      attention_sessions: typeof summaryRecord.attention_sessions === "number" ? summaryRecord.attention_sessions : 0,
    },
    sessions: Array.isArray(record.sessions)
      ? record.sessions.flatMap((entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const session = entry as Record<string, unknown>;
          return [{
            thread_id: typeof session.thread_id === "string" ? session.thread_id : null,
            thread_label: typeof session.thread_label === "string" ? session.thread_label : null,
            workflow_count: typeof session.workflow_count === "number" ? session.workflow_count : 0,
            active_workflows: typeof session.active_workflows === "number" ? session.active_workflows : 0,
            blocked_workflows: typeof session.blocked_workflows === "number" ? session.blocked_workflows : 0,
            awaiting_approval_workflows: typeof session.awaiting_approval_workflows === "number" ? session.awaiting_approval_workflows : 0,
            recoverable_workflows: typeof session.recoverable_workflows === "number" ? session.recoverable_workflows : 0,
            latest_updated_at: typeof session.latest_updated_at === "string" ? session.latest_updated_at : "",
            lead_run_identity: typeof session.lead_run_identity === "string" ? session.lead_run_identity : null,
            lead_workflow_name: typeof session.lead_workflow_name === "string" ? session.lead_workflow_name : null,
            lead_status: typeof session.lead_status === "string" ? session.lead_status : null,
            lead_summary: typeof session.lead_summary === "string" ? session.lead_summary : null,
            continue_message: typeof session.continue_message === "string" ? session.continue_message : null,
            lead_step_focus: normalizeStepFocus(session.lead_step_focus),
            total_step_count: typeof session.total_step_count === "number" ? session.total_step_count : 0,
            compacted_step_count: typeof session.compacted_step_count === "number" ? session.compacted_step_count : 0,
            compacted_workflow_count: typeof session.compacted_workflow_count === "number" ? session.compacted_workflow_count : 0,
            long_running_workflow_count: typeof session.long_running_workflow_count === "number" ? session.long_running_workflow_count : 0,
            artifact_count: typeof session.artifact_count === "number" ? session.artifact_count : 0,
            lead_state_capsule: typeof session.lead_state_capsule === "string" ? session.lead_state_capsule : null,
            boundary_blocked_workflows: typeof session.boundary_blocked_workflows === "number" ? session.boundary_blocked_workflows : 0,
            repair_ready_workflows: typeof session.repair_ready_workflows === "number" ? session.repair_ready_workflows : 0,
            branch_ready_workflows: typeof session.branch_ready_workflows === "number" ? session.branch_ready_workflows : 0,
            anticipatory_ready_workflows: typeof session.anticipatory_ready_workflows === "number" ? session.anticipatory_ready_workflows : 0,
            backup_branch_ready_workflows: typeof session.backup_branch_ready_workflows === "number" ? session.backup_branch_ready_workflows : 0,
            fidelity_watch_workflows: typeof session.fidelity_watch_workflows === "number" ? session.fidelity_watch_workflows : 0,
            stalled_workflows: typeof session.stalled_workflows === "number" ? session.stalled_workflows : 0,
            output_debugger_ready_workflows: typeof session.output_debugger_ready_workflows === "number" ? session.output_debugger_ready_workflows : 0,
            queue_state: typeof session.queue_state === "string" ? session.queue_state : null,
            queue_position: typeof session.queue_position === "number" ? session.queue_position : 0,
            queue_reason: typeof session.queue_reason === "string" ? session.queue_reason : null,
            attention_summary: typeof session.attention_summary === "string" ? session.attention_summary : null,
            queue_draft: typeof session.queue_draft === "string" ? session.queue_draft : null,
            handoff_draft: typeof session.handoff_draft === "string" ? session.handoff_draft : null,
            lead_recommended_recovery_path: typeof session.lead_recommended_recovery_path === "string" ? session.lead_recommended_recovery_path : null,
            lead_anticipatory_risk_level: typeof session.lead_anticipatory_risk_level === "string" ? session.lead_anticipatory_risk_level : null,
            lead_anticipatory_summary: typeof session.lead_anticipatory_summary === "string" ? session.lead_anticipatory_summary : null,
            lead_backup_branch_label: typeof session.lead_backup_branch_label === "string" ? session.lead_backup_branch_label : null,
            lead_backup_branch_draft: typeof session.lead_backup_branch_draft === "string" ? session.lead_backup_branch_draft : null,
            lead_anticipatory_repair_draft: typeof session.lead_anticipatory_repair_draft === "string" ? session.lead_anticipatory_repair_draft : null,
            lead_condensation_fidelity_state: typeof session.lead_condensation_fidelity_state === "string" ? session.lead_condensation_fidelity_state : null,
            lead_condensation_fidelity_summary: typeof session.lead_condensation_fidelity_summary === "string" ? session.lead_condensation_fidelity_summary : null,
            lead_output_path: typeof session.lead_output_path === "string" ? session.lead_output_path : null,
            lead_related_output_paths: Array.isArray(session.lead_related_output_paths)
              ? session.lead_related_output_paths.filter((item): item is string => typeof item === "string")
              : [],
            lead_output_history: normalizeOutputDebugger({ history_outputs: session.lead_output_history })?.history_outputs ?? [],
            lead_latest_branch_run_identity: typeof session.lead_latest_branch_run_identity === "string" ? session.lead_latest_branch_run_identity : null,
            lead_latest_branch_summary: typeof session.lead_latest_branch_summary === "string" ? session.lead_latest_branch_summary : null,
          }];
        })
      : [],
    workflows: Array.isArray(record.workflows)
      ? record.workflows.flatMap((entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const workflow = entry as Record<string, unknown>;
          return [{
            id: typeof workflow.id === "string" ? workflow.id : null,
            tool_name: typeof workflow.tool_name === "string" ? workflow.tool_name : null,
            run_identity: typeof workflow.run_identity === "string" ? workflow.run_identity : null,
            root_run_identity: typeof workflow.root_run_identity === "string" ? workflow.root_run_identity : null,
            parent_run_identity: typeof workflow.parent_run_identity === "string" ? workflow.parent_run_identity : null,
            workflow_name: typeof workflow.workflow_name === "string" ? workflow.workflow_name : "workflow",
            summary: typeof workflow.summary === "string" ? workflow.summary : "",
            status: typeof workflow.status === "string" ? workflow.status : "unknown",
            availability: typeof workflow.availability === "string" ? workflow.availability : null,
            session_id: typeof workflow.session_id === "string" ? workflow.session_id : null,
            started_at: typeof workflow.started_at === "string" ? workflow.started_at : "",
            updated_at: typeof workflow.updated_at === "string" ? workflow.updated_at : "",
            thread_id: typeof workflow.thread_id === "string" ? workflow.thread_id : null,
            thread_label: typeof workflow.thread_label === "string" ? workflow.thread_label : null,
            continue_message: typeof workflow.continue_message === "string" ? workflow.continue_message : null,
            thread_continue_message: typeof workflow.thread_continue_message === "string" ? workflow.thread_continue_message : null,
            output_path: typeof workflow.output_path === "string" ? workflow.output_path : null,
            artifact_paths: Array.isArray(workflow.artifact_paths)
              ? workflow.artifact_paths.filter((item): item is string => typeof item === "string")
              : [],
            step_records: Array.isArray(workflow.step_records)
              ? workflow.step_records.flatMap((item) => (
                item && typeof item === "object" && !Array.isArray(item) ? [item as Record<string, unknown>] : []
              ))
              : [],
            pending_approval_count: typeof workflow.pending_approval_count === "number" ? workflow.pending_approval_count : 0,
            pending_approval_ids: Array.isArray(workflow.pending_approval_ids)
              ? workflow.pending_approval_ids.filter((item): item is string => typeof item === "string")
              : [],
            checkpoint_candidate_count: typeof workflow.checkpoint_candidate_count === "number" ? workflow.checkpoint_candidate_count : 0,
            checkpoint_candidates: Array.isArray(workflow.checkpoint_candidates)
              ? workflow.checkpoint_candidates.flatMap((item) => (
                item && typeof item === "object" && !Array.isArray(item) ? [item as Record<string, unknown>] : []
              ))
              : [],
            retry_from_step_available: Boolean(workflow.retry_from_step_available),
            retry_from_step_draft: typeof workflow.retry_from_step_draft === "string" ? workflow.retry_from_step_draft : null,
            replay_allowed: typeof workflow.replay_allowed === "boolean" ? workflow.replay_allowed : true,
            replay_block_reason: typeof workflow.replay_block_reason === "string" ? workflow.replay_block_reason : null,
            replay_recommended_actions: Array.isArray(workflow.replay_recommended_actions)
              ? workflow.replay_recommended_actions.flatMap((item) => (
                item && typeof item === "object" && !Array.isArray(item) ? [item as Record<string, unknown>] : []
              ))
              : [],
            step_focus: normalizeStepFocus(workflow.step_focus),
            is_long_running: Boolean(workflow.is_long_running),
            is_compacted: Boolean(workflow.is_compacted),
            duration_minutes: typeof workflow.duration_minutes === "number" ? workflow.duration_minutes : 0,
            step_count: typeof workflow.step_count === "number" ? workflow.step_count : 0,
            visible_step_count: typeof workflow.visible_step_count === "number" ? workflow.visible_step_count : 0,
            compacted_step_count: typeof workflow.compacted_step_count === "number" ? workflow.compacted_step_count : 0,
            artifact_count: typeof workflow.artifact_count === "number" ? workflow.artifact_count : 0,
            preserved_recovery_paths: Array.isArray(workflow.preserved_recovery_paths)
              ? workflow.preserved_recovery_paths.filter((item): item is string => typeof item === "string")
              : [],
            recent_step_labels: Array.isArray(workflow.recent_step_labels)
              ? workflow.recent_step_labels.filter((item): item is string => typeof item === "string")
              : [],
            state_capsule: typeof workflow.state_capsule === "string" ? workflow.state_capsule : null,
            recovery_density: normalizeRecoveryDensity(workflow.recovery_density),
            output_debugger: normalizeOutputDebugger(workflow.output_debugger),
            condensation_fidelity: normalizeCondensationFidelity(workflow.condensation_fidelity),
            anticipatory_plan: normalizeAnticipatoryPlan(workflow.anticipatory_plan),
          }];
        })
      : [],
  };
}

export function normalizeOperatorBackgroundSessions(value: unknown): OperatorBackgroundSessions | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  return {
    summary: {
      tracked_sessions: typeof summaryRecord.tracked_sessions === "number" ? summaryRecord.tracked_sessions : 0,
      background_process_count: typeof summaryRecord.background_process_count === "number" ? summaryRecord.background_process_count : 0,
      running_background_process_count: typeof summaryRecord.running_background_process_count === "number" ? summaryRecord.running_background_process_count : 0,
      sessions_with_branch_handoff: typeof summaryRecord.sessions_with_branch_handoff === "number" ? summaryRecord.sessions_with_branch_handoff : 0,
      sessions_with_active_workflows: typeof summaryRecord.sessions_with_active_workflows === "number" ? summaryRecord.sessions_with_active_workflows : 0,
    },
    sessions: Array.isArray(record.sessions)
      ? record.sessions.flatMap((entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const session = entry as Record<string, unknown>;
          const handoff = session.branch_handoff;
          const leadProcess = session.lead_process;
          return [{
            session_id: typeof session.session_id === "string" ? session.session_id : "",
            title: typeof session.title === "string" ? session.title : "Untitled session",
            latest_updated_at: typeof session.latest_updated_at === "string" ? session.latest_updated_at : "",
            last_message: typeof session.last_message === "string" ? session.last_message : null,
            workflow_count: typeof session.workflow_count === "number" ? session.workflow_count : 0,
            active_workflows: typeof session.active_workflows === "number" ? session.active_workflows : 0,
            blocked_workflows: typeof session.blocked_workflows === "number" ? session.blocked_workflows : 0,
            background_process_count: typeof session.background_process_count === "number" ? session.background_process_count : 0,
            running_background_process_count: typeof session.running_background_process_count === "number" ? session.running_background_process_count : 0,
            lead_workflow_name: typeof session.lead_workflow_name === "string" ? session.lead_workflow_name : null,
            lead_workflow_status: typeof session.lead_workflow_status === "string" ? session.lead_workflow_status : null,
            continue_message: typeof session.continue_message === "string" ? session.continue_message : null,
            branch_handoff_available: Boolean(session.branch_handoff_available),
            branch_handoff: handoff && typeof handoff === "object" && !Array.isArray(handoff)
              ? {
                  available: Boolean((handoff as Record<string, unknown>).available),
                  target_type: typeof (handoff as Record<string, unknown>).target_type === "string" ? String((handoff as Record<string, unknown>).target_type) : "none",
                  continue_message: typeof (handoff as Record<string, unknown>).continue_message === "string" ? String((handoff as Record<string, unknown>).continue_message) : null,
                  workflow_name: typeof (handoff as Record<string, unknown>).workflow_name === "string" ? String((handoff as Record<string, unknown>).workflow_name) : null,
                  run_identity: typeof (handoff as Record<string, unknown>).run_identity === "string" ? String((handoff as Record<string, unknown>).run_identity) : null,
                  branch_kind: typeof (handoff as Record<string, unknown>).branch_kind === "string" ? String((handoff as Record<string, unknown>).branch_kind) : null,
                  branch_depth: typeof (handoff as Record<string, unknown>).branch_depth === "number" ? Number((handoff as Record<string, unknown>).branch_depth) : 0,
                  artifact_paths: Array.isArray((handoff as Record<string, unknown>).artifact_paths)
                    ? ((handoff as Record<string, unknown>).artifact_paths as unknown[]).filter((item): item is string => typeof item === "string")
                    : [],
                  resume_checkpoint_label: typeof (handoff as Record<string, unknown>).resume_checkpoint_label === "string" ? String((handoff as Record<string, unknown>).resume_checkpoint_label) : null,
                  summary: typeof (handoff as Record<string, unknown>).summary === "string" ? String((handoff as Record<string, unknown>).summary) : null,
                }
              : {
                  available: false,
                  target_type: "none",
                  continue_message: null,
                  workflow_name: null,
                  run_identity: null,
                  branch_kind: null,
                  branch_depth: 0,
                  artifact_paths: [],
                  resume_checkpoint_label: null,
                  summary: null,
                },
            lead_process: leadProcess && typeof leadProcess === "object" && !Array.isArray(leadProcess)
              ? {
                  process_id: typeof (leadProcess as Record<string, unknown>).process_id === "string" ? String((leadProcess as Record<string, unknown>).process_id) : "process",
                  pid: typeof (leadProcess as Record<string, unknown>).pid === "number" ? Number((leadProcess as Record<string, unknown>).pid) : null,
                  command: typeof (leadProcess as Record<string, unknown>).command === "string" ? String((leadProcess as Record<string, unknown>).command) : null,
                  args: Array.isArray((leadProcess as Record<string, unknown>).args)
                    ? ((leadProcess as Record<string, unknown>).args as unknown[]).filter((item): item is string => typeof item === "string")
                    : [],
                  cwd: typeof (leadProcess as Record<string, unknown>).cwd === "string" ? String((leadProcess as Record<string, unknown>).cwd) : null,
                  status: typeof (leadProcess as Record<string, unknown>).status === "string" ? String((leadProcess as Record<string, unknown>).status) : null,
                  started_at: typeof (leadProcess as Record<string, unknown>).started_at === "string" ? String((leadProcess as Record<string, unknown>).started_at) : null,
                  session_id: typeof (leadProcess as Record<string, unknown>).session_id === "string" ? String((leadProcess as Record<string, unknown>).session_id) : null,
                }
              : null,
            background_processes: Array.isArray(session.background_processes)
              ? session.background_processes.flatMap((process) => {
                  if (!process || typeof process !== "object" || Array.isArray(process)) return [];
                  const processRecord = process as Record<string, unknown>;
                  return [{
                    process_id: typeof processRecord.process_id === "string" ? processRecord.process_id : "process",
                    pid: typeof processRecord.pid === "number" ? processRecord.pid : null,
                    command: typeof processRecord.command === "string" ? processRecord.command : null,
                    args: Array.isArray(processRecord.args)
                      ? processRecord.args.filter((item): item is string => typeof item === "string")
                      : [],
                    cwd: typeof processRecord.cwd === "string" ? processRecord.cwd : null,
                    status: typeof processRecord.status === "string" ? processRecord.status : null,
                    started_at: typeof processRecord.started_at === "string" ? processRecord.started_at : null,
                    session_id: typeof processRecord.session_id === "string" ? processRecord.session_id : null,
                  }];
                })
              : [],
          }];
        }).filter((entry) => entry.session_id)
      : [],
  };
}

export function normalizeOperatorM5OperatingLayer(value: unknown): OperatorM5OperatingLayer | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  const stringList = (entry: unknown) => Array.isArray(entry)
    ? entry.filter((item): item is string => typeof item === "string")
    : [];
  const normalizeJob = (entry: unknown): OperatorM5JobEntry[] => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const job = entry as Record<string, unknown>;
    const id = typeof job.id === "string" ? job.id : "";
    if (!id) return [];
    return [{
      id,
      name: typeof job.name === "string" ? job.name : "Scheduled job",
      status: typeof job.status === "string" ? job.status : (job.enabled === false ? "paused" : "active"),
      enabled: typeof job.enabled === "boolean" ? job.enabled : true,
      trigger_type: typeof job.trigger_type === "string" ? job.trigger_type : "cron",
      trigger_label: typeof job.trigger_label === "string" ? job.trigger_label : "cron",
      action_type: typeof job.action_type === "string" ? job.action_type : "unknown",
      action_label: typeof job.action_label === "string" ? job.action_label : "action",
      session_id: typeof job.session_id === "string" ? job.session_id : null,
      created_by_session_id: typeof job.created_by_session_id === "string" ? job.created_by_session_id : null,
      next_run_at: typeof job.next_run_at === "string" ? job.next_run_at : null,
      last_run_at: typeof job.last_run_at === "string" ? job.last_run_at : null,
      last_outcome: typeof job.last_outcome === "string" ? job.last_outcome : null,
      last_error: typeof job.last_error === "string" ? job.last_error : null,
      last_approval_id: typeof job.last_approval_id === "string" ? job.last_approval_id : null,
      run_count: typeof job.run_count === "number" ? job.run_count : 0,
      run_history: Array.isArray(job.run_history)
        ? job.run_history.flatMap((item) => {
          if (!item || typeof item !== "object" || Array.isArray(item)) return [];
          const run = item as Record<string, unknown>;
          return [{
            id: typeof run.id === "string" ? run.id : "run",
            status: typeof run.status === "string" ? run.status : "unknown",
            outcome: typeof run.outcome === "string" ? run.outcome : null,
            approval_id: typeof run.approval_id === "string" ? run.approval_id : null,
            workflow_run_identity: typeof run.workflow_run_identity === "string" ? run.workflow_run_identity : null,
            error: typeof run.error === "string" ? run.error : null,
            started_at: typeof run.started_at === "string" ? run.started_at : null,
            finished_at: typeof run.finished_at === "string" ? run.finished_at : null,
            audit_event_id: typeof run.audit_event_id === "string" ? run.audit_event_id : null,
          }];
        })
        : [],
      lifecycle_controls: stringList(job.lifecycle_controls),
      audit_receipts: stringList(job.audit_receipts),
    }];
  };
  const jobs = Array.isArray(record.jobs) ? record.jobs.flatMap(normalizeJob) : [];
  const routines = Array.isArray(record.routines) ? record.routines.flatMap(normalizeJob) : [];
  return {
    summary: {
      work_item_count: typeof summaryRecord.work_item_count === "number" ? summaryRecord.work_item_count : 0,
      scheduled_job_count: typeof summaryRecord.scheduled_job_count === "number" ? summaryRecord.scheduled_job_count : jobs.length,
      routine_count: typeof summaryRecord.routine_count === "number" ? summaryRecord.routine_count : routines.length,
      workflow_run_count: typeof summaryRecord.workflow_run_count === "number" ? summaryRecord.workflow_run_count : 0,
      delegation_partition_count: typeof summaryRecord.delegation_partition_count === "number" ? summaryRecord.delegation_partition_count : 0,
      active_work_count: typeof summaryRecord.active_work_count === "number" ? summaryRecord.active_work_count : 0,
      paused_work_count: typeof summaryRecord.paused_work_count === "number" ? summaryRecord.paused_work_count : 0,
      awaiting_approval_count: typeof summaryRecord.awaiting_approval_count === "number" ? summaryRecord.awaiting_approval_count : 0,
      failed_work_count: typeof summaryRecord.failed_work_count === "number" ? summaryRecord.failed_work_count : 0,
      repair_ready_count: typeof summaryRecord.repair_ready_count === "number" ? summaryRecord.repair_ready_count : 0,
      checkpoint_ready_count: typeof summaryRecord.checkpoint_ready_count === "number" ? summaryRecord.checkpoint_ready_count : 0,
      branch_ready_count: typeof summaryRecord.branch_ready_count === "number" ? summaryRecord.branch_ready_count : 0,
      session_churn_risk_count: typeof summaryRecord.session_churn_risk_count === "number" ? summaryRecord.session_churn_risk_count : 0,
      durable_run_receipt_count: typeof summaryRecord.durable_run_receipt_count === "number" ? summaryRecord.durable_run_receipt_count : 0,
      operator_status: typeof summaryRecord.operator_status === "string" ? summaryRecord.operator_status : "unknown",
      claim_boundary: typeof summaryRecord.claim_boundary === "string" ? summaryRecord.claim_boundary : "audit_projected_supervision_not_full_durable_executor",
    },
    jobs,
    routines,
    delegations: Array.isArray(record.delegations)
      ? record.delegations.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const delegation = entry as Record<string, unknown>;
        const trustPartition = delegation.trust_partition;
        const trust = trustPartition && typeof trustPartition === "object" && !Array.isArray(trustPartition)
          ? trustPartition as Record<string, unknown>
          : {};
        return [{
          id: typeof delegation.id === "string" ? delegation.id : "delegation",
          specialist: typeof delegation.specialist === "string" ? delegation.specialist : "unknown",
          owner: typeof delegation.owner === "string" ? delegation.owner : "operator",
          status: typeof delegation.status === "string" ? delegation.status : "available",
          risk_level: typeof delegation.risk_level === "string" ? delegation.risk_level : "unknown",
          task_summary: typeof delegation.task_summary === "string" ? delegation.task_summary : "",
          execution_boundaries: stringList(delegation.execution_boundaries),
          delegated_tool_names: stringList(delegation.delegated_tool_names),
          artifact_count: typeof delegation.artifact_count === "number" ? delegation.artifact_count : 0,
          review_state: typeof delegation.review_state === "string" ? delegation.review_state : "not_started",
          trust_partition: {
            mode: typeof trust.mode === "string" ? trust.mode : "unknown",
            background_capable: Boolean(trust.background_capable),
            authenticated_source: Boolean(trust.authenticated_source),
            credential_egress_policy_count: typeof trust.credential_egress_policy_count === "number" ? trust.credential_egress_policy_count : 0,
            blocked: Boolean(trust.blocked),
          },
        }];
      })
      : [],
    work_queue: Array.isArray(record.work_queue)
      ? record.work_queue.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const item = entry as Record<string, unknown>;
        return [{
          id: typeof item.id === "string" ? item.id : "work",
          kind: typeof item.kind === "string" ? item.kind : "work",
          label: typeof item.label === "string" ? item.label : "Work item",
          status: typeof item.status === "string" ? item.status : "unknown",
          detail: typeof item.detail === "string" ? item.detail : "",
          priority: typeof item.priority === "string" ? item.priority : "normal",
          thread_id: typeof item.thread_id === "string" ? item.thread_id : null,
          continue_message: typeof item.continue_message === "string" ? item.continue_message : null,
          checkpoint_ready: Boolean(item.checkpoint_ready),
          repair_ready: Boolean(item.repair_ready),
          branch_ready: Boolean(item.branch_ready),
          delegation_ready: Boolean(item.delegation_ready),
          approval_required: Boolean(item.approval_required),
          actions: stringList(item.actions),
        }];
      })
      : [],
    missing_trigger_classes: stringList(record.missing_trigger_classes),
    proof_receipts: stringList(record.proof_receipts),
  };
}

export function normalizeOperatorM6MemorySuperiority(value: unknown): OperatorM6MemorySuperiority | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  const stringList = (entry: unknown) => Array.isArray(entry)
    ? entry.filter((item): item is string => typeof item === "string")
    : [];
  const numberValue = (entry: unknown) => (typeof entry === "number" ? entry : 0);
  return {
    summary: {
      operator_status: typeof summaryRecord.operator_status === "string" ? summaryRecord.operator_status : "unknown",
      active_memory_count: numberValue(summaryRecord.active_memory_count),
      superseded_memory_count: numberValue(summaryRecord.superseded_memory_count),
      archived_memory_count: numberValue(summaryRecord.archived_memory_count),
      source_receipt_count: numberValue(summaryRecord.source_receipt_count),
      control_receipt_count: numberValue(summaryRecord.control_receipt_count),
      behavior_receipt_count: numberValue(summaryRecord.behavior_receipt_count),
      privacy_boundary_count: numberValue(summaryRecord.privacy_boundary_count),
      provider_writeback_blocked_count: numberValue(summaryRecord.provider_writeback_blocked_count),
      memory_confidence: typeof summaryRecord.memory_confidence === "string" ? summaryRecord.memory_confidence : "unknown",
      action_posture: typeof summaryRecord.action_posture === "string" ? summaryRecord.action_posture : "unknown",
      claim_boundary: typeof summaryRecord.claim_boundary === "string" ? summaryRecord.claim_boundary : "unknown",
    },
    behavior_receipts: Array.isArray(record.behavior_receipts)
      ? record.behavior_receipts.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const receipt = entry as Record<string, unknown>;
        return [{
          id: typeof receipt.id === "string" ? receipt.id : "behavior",
          changed: Boolean(receipt.changed),
          changed_dimensions: stringList(receipt.changed_dimensions),
          action_posture: typeof receipt.action_posture === "string" ? receipt.action_posture : "unknown",
          intent_resolution: typeof receipt.intent_resolution === "string" ? receipt.intent_resolution : "unknown",
          memory_confidence: typeof receipt.memory_confidence === "string" ? receipt.memory_confidence : "unknown",
          evidence: stringList(receipt.evidence),
          diagnostics: stringList(receipt.diagnostics),
          receipt_contract: typeof receipt.receipt_contract === "string" ? receipt.receipt_contract : "unknown",
        }];
      })
      : [],
    memory_records: Array.isArray(record.memory_records)
      ? record.memory_records.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const item = entry as Record<string, unknown>;
        const provenance = item.provenance && typeof item.provenance === "object" && !Array.isArray(item.provenance)
          ? item.provenance as Record<string, unknown>
          : {};
        const control = item.control && typeof item.control === "object" && !Array.isArray(item.control)
          ? item.control as Record<string, unknown>
          : {};
        const conflict = item.conflict && typeof item.conflict === "object" && !Array.isArray(item.conflict)
          ? item.conflict as Record<string, unknown>
          : {};
        const id = typeof item.id === "string" ? item.id : "";
        if (!id) return [];
        return [{
          id,
          kind: typeof item.kind === "string" ? item.kind : "memory",
          status: typeof item.status === "string" ? item.status : "unknown",
          summary: typeof item.summary === "string" ? item.summary : "",
          content: typeof item.content === "string" ? item.content : "",
          confidence: numberValue(item.confidence),
          importance: numberValue(item.importance),
          reinforcement: numberValue(item.reinforcement),
          last_confirmed_at: typeof item.last_confirmed_at === "string" ? item.last_confirmed_at : null,
          updated_at: typeof item.updated_at === "string" ? item.updated_at : "",
          provenance: {
            source_session_id: typeof provenance.source_session_id === "string" ? provenance.source_session_id : null,
            source_count: numberValue(provenance.source_count),
            source_types: stringList(provenance.source_types),
            has_source_receipt: Boolean(provenance.has_source_receipt),
          },
          control: {
            pinned: Boolean(control.pinned),
            corrected: Boolean(control.corrected),
            forgotten: Boolean(control.forgotten),
            privacy_boundary: typeof control.privacy_boundary === "string" ? control.privacy_boundary : "standard",
            provider_writeback_allowed: Boolean(control.provider_writeback_allowed),
          },
          conflict: {
            superseded_by_memory_id: typeof conflict.superseded_by_memory_id === "string" ? conflict.superseded_by_memory_id : null,
            superseded_reason: typeof conflict.superseded_reason === "string" ? conflict.superseded_reason : null,
            archived_reason: typeof conflict.archived_reason === "string" ? conflict.archived_reason : null,
          },
        }];
      })
      : [],
    control_receipts: Array.isArray(record.control_receipts)
      ? record.control_receipts.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const receipt = entry as Record<string, unknown>;
        const id = typeof receipt.id === "string" ? receipt.id : "";
        if (!id) return [];
        return [{
          id,
          action: typeof receipt.action === "string" ? receipt.action : "audit",
          event_type: typeof receipt.event_type === "string" ? receipt.event_type : "memory.audited",
          memory_id: typeof receipt.memory_id === "string" ? receipt.memory_id : null,
          summary: typeof receipt.summary === "string" ? receipt.summary : "",
          risk_level: typeof receipt.risk_level === "string" ? receipt.risk_level : "low",
          session_id: typeof receipt.session_id === "string" ? receipt.session_id : null,
          created_at: typeof receipt.created_at === "string" ? receipt.created_at : "",
          details: receipt.details && typeof receipt.details === "object" && !Array.isArray(receipt.details)
            ? receipt.details as Record<string, unknown>
            : {},
        }];
      })
      : [],
    privacy_boundaries: stringList(record.privacy_boundaries),
    reconciliation: record.reconciliation && typeof record.reconciliation === "object" && !Array.isArray(record.reconciliation)
      ? record.reconciliation as Record<string, unknown>
      : {},
    benchmark: record.benchmark && typeof record.benchmark === "object" && !Array.isArray(record.benchmark)
      ? record.benchmark as Record<string, unknown>
      : {},
    policy: record.policy && typeof record.policy === "object" && !Array.isArray(record.policy)
      ? record.policy as Record<string, unknown>
      : {},
  };
}

export function normalizeOperatorM7Cockpit(value: unknown): OperatorM7Cockpit | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  const numberValue = (entry: unknown) => (typeof entry === "number" ? entry : 0);
  const stringList = (entry: unknown) => Array.isArray(entry)
    ? entry.filter((item): item is string => typeof item === "string")
    : [];
  const normalizeControl = (entry: unknown): OperatorM7Control[] => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const control = entry as Record<string, unknown>;
    const action = typeof control.action === "string" ? control.action : "";
    if (!action) return [];
    return [{
      action,
      enabled: Boolean(control.enabled),
      label: typeof control.label === "string" ? control.label : action.replace(/_/g, " "),
      target_kind: typeof control.target_kind === "string" ? control.target_kind : null,
      control_mode: typeof control.control_mode === "string" ? control.control_mode : "operator_draft_control",
      receipt_required: Boolean(control.receipt_required),
    }];
  };
  const claimBoundaries = record.claim_boundaries;
  const claimBoundaryRecord = claimBoundaries && typeof claimBoundaries === "object" && !Array.isArray(claimBoundaries)
    ? claimBoundaries as Record<string, unknown>
    : {};
  return {
    summary: {
      operator_status: typeof summaryRecord.operator_status === "string" ? summaryRecord.operator_status : "unknown",
      active_work_count: numberValue(summaryRecord.active_work_count),
      pending_approval_count: numberValue(summaryRecord.pending_approval_count),
      trust_boundary_count: numberValue(summaryRecord.trust_boundary_count),
      memory_evidence_count: numberValue(summaryRecord.memory_evidence_count),
      tool_call_count: numberValue(summaryRecord.tool_call_count),
      artifact_count: numberValue(summaryRecord.artifact_count),
      job_count: numberValue(summaryRecord.job_count),
      delegation_count: numberValue(summaryRecord.delegation_count),
      background_session_count: numberValue(summaryRecord.background_session_count),
      recovery_action_count: numberValue(summaryRecord.recovery_action_count),
      fast_control_count: numberValue(summaryRecord.fast_control_count),
      claim_boundary: typeof summaryRecord.claim_boundary === "string"
        ? summaryRecord.claim_boundary
        : "composed_operator_projection_from_existing_receipts_not_new_executor_state",
    },
    fast_controls: Array.isArray(record.fast_controls) ? record.fast_controls.flatMap(normalizeControl) : [],
    proof_receipts: stringList(record.proof_receipts),
    claim_boundaries: {
      source: typeof claimBoundaryRecord.source === "string" ? claimBoundaryRecord.source : "unknown",
      not_claimed: stringList(claimBoundaryRecord.not_claimed),
    },
  };
}

export function normalizeOperatorEngineeringMemory(value: unknown): OperatorEngineeringMemory | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  return {
    summary: {
      query: typeof summaryRecord.query === "string" ? summaryRecord.query : null,
      tracked_bundles: typeof summaryRecord.tracked_bundles === "number" ? summaryRecord.tracked_bundles : 0,
      repository_bundle_count: typeof summaryRecord.repository_bundle_count === "number" ? summaryRecord.repository_bundle_count : 0,
      pull_request_bundle_count: typeof summaryRecord.pull_request_bundle_count === "number" ? summaryRecord.pull_request_bundle_count : 0,
      work_item_bundle_count: typeof summaryRecord.work_item_bundle_count === "number" ? summaryRecord.work_item_bundle_count : 0,
      search_match_count: typeof summaryRecord.search_match_count === "number" ? summaryRecord.search_match_count : 0,
    },
    bundles: Array.isArray(record.bundles)
      ? record.bundles.flatMap((entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const bundle = entry as Record<string, unknown>;
          return [{
            reference: typeof bundle.reference === "string" ? bundle.reference : "",
            target_kind: typeof bundle.target_kind === "string" ? bundle.target_kind : "unknown",
            repository_reference: typeof bundle.repository_reference === "string" ? bundle.repository_reference : null,
            latest_updated_at: typeof bundle.latest_updated_at === "string" ? bundle.latest_updated_at : "",
            workflow_count: typeof bundle.workflow_count === "number" ? bundle.workflow_count : 0,
            approval_count: typeof bundle.approval_count === "number" ? bundle.approval_count : 0,
            audit_event_count: typeof bundle.audit_event_count === "number" ? bundle.audit_event_count : 0,
            session_match_count: typeof bundle.session_match_count === "number" ? bundle.session_match_count : 0,
            thread_ids: Array.isArray(bundle.thread_ids)
              ? bundle.thread_ids.filter((item): item is string => typeof item === "string")
              : [],
            thread_labels: Array.isArray(bundle.thread_labels)
              ? bundle.thread_labels.filter((item): item is string => typeof item === "string")
              : [],
            artifact_paths: Array.isArray(bundle.artifact_paths)
              ? bundle.artifact_paths.filter((item): item is string => typeof item === "string")
              : [],
            continue_message: typeof bundle.continue_message === "string" ? bundle.continue_message : null,
            session_matches: Array.isArray(bundle.session_matches)
              ? bundle.session_matches.flatMap((item) => {
                  if (!item || typeof item !== "object" || Array.isArray(item)) return [];
                  const match = item as Record<string, unknown>;
                  return [{
                    session_id: typeof match.session_id === "string" ? match.session_id : null,
                    title: typeof match.title === "string" ? match.title : null,
                    matched_at: typeof match.matched_at === "string" ? match.matched_at : null,
                    snippet: typeof match.snippet === "string" ? match.snippet : null,
                    source: typeof match.source === "string" ? match.source : null,
                  }];
                })
              : [],
          }];
        }).filter((entry) => entry.reference)
      : [],
  };
}

export function normalizeOperatorContinuityGraph(value: unknown): OperatorContinuityGraph | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  if (!summary || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  return {
    summary: {
      continuity_health: typeof summaryRecord.continuity_health === "string" ? summaryRecord.continuity_health : null,
      primary_surface: typeof summaryRecord.primary_surface === "string" ? summaryRecord.primary_surface : null,
      recommended_focus: typeof summaryRecord.recommended_focus === "string" ? summaryRecord.recommended_focus : null,
      tracked_sessions: typeof summaryRecord.tracked_sessions === "number" ? summaryRecord.tracked_sessions : 0,
      workflow_count: typeof summaryRecord.workflow_count === "number" ? summaryRecord.workflow_count : 0,
      approval_count: typeof summaryRecord.approval_count === "number" ? summaryRecord.approval_count : 0,
      notification_count: typeof summaryRecord.notification_count === "number" ? summaryRecord.notification_count : 0,
      queued_insight_count: typeof summaryRecord.queued_insight_count === "number" ? summaryRecord.queued_insight_count : 0,
      intervention_count: typeof summaryRecord.intervention_count === "number" ? summaryRecord.intervention_count : 0,
      artifact_count: typeof summaryRecord.artifact_count === "number" ? summaryRecord.artifact_count : 0,
      edge_count: typeof summaryRecord.edge_count === "number" ? summaryRecord.edge_count : 0,
    },
    sessions: Array.isArray(record.sessions)
      ? record.sessions.flatMap((entry) => {
          if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
          const session = entry as Record<string, unknown>;
          const metadata = session.metadata;
          if (!metadata || typeof metadata !== "object" || Array.isArray(metadata)) return [];
          const metadataRecord = metadata as Record<string, unknown>;
          return [{
            id: typeof session.id === "string" ? session.id : "session",
            kind: typeof session.kind === "string" ? session.kind : "session",
            title: typeof session.title === "string" ? session.title : "Untitled session",
            summary: typeof session.summary === "string" ? session.summary : null,
            updated_at: typeof session.updated_at === "string" ? session.updated_at : "",
            thread_id: typeof session.thread_id === "string" ? session.thread_id : null,
            continue_message: typeof session.continue_message === "string" ? session.continue_message : null,
            metadata: {
              pending_notification_count: typeof metadataRecord.pending_notification_count === "number" ? metadataRecord.pending_notification_count : 0,
              queued_insight_count: typeof metadataRecord.queued_insight_count === "number" ? metadataRecord.queued_insight_count : 0,
              recent_intervention_count: typeof metadataRecord.recent_intervention_count === "number" ? metadataRecord.recent_intervention_count : 0,
              item_count: typeof metadataRecord.item_count === "number" ? metadataRecord.item_count : 0,
              primary_surface: typeof metadataRecord.primary_surface === "string" ? metadataRecord.primary_surface : null,
              continuity_surface: typeof metadataRecord.continuity_surface === "string" ? metadataRecord.continuity_surface : null,
              workflow_count: typeof metadataRecord.workflow_count === "number" ? metadataRecord.workflow_count : 0,
              approval_count: typeof metadataRecord.approval_count === "number" ? metadataRecord.approval_count : 0,
              notification_count: typeof metadataRecord.notification_count === "number" ? metadataRecord.notification_count : 0,
              intervention_count: typeof metadataRecord.intervention_count === "number" ? metadataRecord.intervention_count : 0,
              artifact_count: typeof metadataRecord.artifact_count === "number" ? metadataRecord.artifact_count : 0,
              linked_item_count: typeof metadataRecord.linked_item_count === "number" ? metadataRecord.linked_item_count : 0,
            },
          }];
        })
      : [],
  };
}

export function buildExtensionPackageReviewDraft(
  extension: ExtensionPackageInfo,
  catalogItem: CatalogItemInfo | null = null,
): string {
  const lines = [
    `Review extension package "${extension.display_name}" and recommend the next lifecycle action.`,
    extension.version ? `Installed version: ${extension.version}.` : null,
    catalogItem?.update_available && catalogItem.version
      ? `Catalog candidate: ${catalogItem.version}${catalogItem.installed_version ? ` (currently ${catalogItem.installed_version})` : ""}.`
      : null,
    formatExtensionCompatibilityLabel(extension.compatibility)
      ? `Compatibility: ${formatExtensionCompatibilityLabel(extension.compatibility)}.`
      : null,
    formatExtensionDiagnosticsSummary(extension.diagnostics_summary)
      ? `Diagnostics: ${formatExtensionDiagnosticsSummary(extension.diagnostics_summary)}.`
      : null,
    formatExtensionGovernanceSummary(extension)
      ? `Governance: ${formatExtensionGovernanceSummary(extension)}.`
      : null,
  ].filter(Boolean);
  return lines.join(" ");
}

export function runtimeReadinessPresent(value: RuntimeStatus["effective_runtime"] | undefined): boolean {
  return value?.inference_ready !== undefined
    || value?.inference_readiness?.status !== undefined
    || value?.inference_readiness?.reasons !== undefined;
}

export function mergeRuntimeReadiness(current: RuntimeStatus | null, next: RuntimeStatus): RuntimeStatus {
  const currentEffective = current?.effective_runtime;
  if (!currentEffective || !runtimeReadinessPresent(currentEffective)) return next;

  const nextEffective = next.effective_runtime;
  return {
    ...next,
    effective_runtime: {
      ...currentEffective,
      ...(nextEffective ?? {}),
      // Operator posture can carry newer route/model metadata even when its
      // runtime shape predates the readiness fields from /api/runtime/status.
      provider: nextEffective?.provider ?? next.provider ?? currentEffective.provider,
      provider_label: nextEffective?.provider_label ?? next.provider ?? currentEffective.provider_label,
      model: nextEffective?.model ?? next.model ?? currentEffective.model,
      model_label: nextEffective?.model_label ?? next.model_label ?? currentEffective.model_label,
      route_label: nextEffective?.route_label ?? next.provider ?? currentEffective.route_label,
      inference_ready: nextEffective?.inference_ready ?? currentEffective.inference_ready,
      inference_readiness: runtimeReadinessPresent(nextEffective)
        ? nextEffective?.inference_readiness
        : currentEffective.inference_readiness,
    },
  };
}
