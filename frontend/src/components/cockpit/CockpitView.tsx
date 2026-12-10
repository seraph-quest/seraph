import { RuntimeOwnerBanner } from "./RuntimeOwnerBanner";
import { lifecycleRuntimeOrUnavailable, normalizeGuardianRuntime, normalizeRuntimeDomains } from "../../lib/cordisRuntime";
import type { GuardianRuntimeStatus, LifecycleRuntimeStatus, RuntimeDomainStatus } from "../../lib/cordisRuntime";
import { HomeMethodInspection } from "./HomeMethodInspection";
import type { HomeTarget } from "../../lib/homeContinuation";
import { githubCapacityClosure, githubCapacityClosePending, githubCapacityCloseStored, githubCapacityCloseInspection, type GitHubCapacityCloseInspection } from "../../lib/githubReadback";
import { publicationKey } from "../../lib/repoPublication";
import { EffectiveGrantsPanel } from "../settings/EffectiveGrantsPanel";
import { DocumentReader } from "./DocumentReader";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";

import { appEventBus } from "../../lib/appEventBus";
import type { ModelFabricRuntimeStatus } from "../../lib/modelFabric";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { useOptionalOperatorAuth } from "../auth/OperatorAuthGate";
import { useAttentionNavigation } from "../../hooks/useAttentionNavigation";
import { RelatedSourcesReview } from "./ConnectionSyncPanel";
import type { RelatedSources } from "../../lib/connectionSync";
import { validateCalendarResultPreview } from "../../lib/calendar";
import { SERAPH_BUILD_ID } from "../../config/release";
import { useChatStore } from "../../stores/chatStore";
import { useQuestStore } from "../../stores/questStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import type { CockpitSection } from "../../stores/cockpitLayoutStore";
import { PANEL_MIN_SIZES, usePanelLayoutStore } from "../../stores/panelLayoutStore";
import type {
  ChatMessage,
  CanonicalMemoryLink,
  ConnectionStatus,
  GuardianInboxEvidencePreview,
  GuardianInboxEvidenceRef,
  GuardianInboxItem,
  GoalInfo,
  GoalLoopReceipt,
  WorkBoardTask,
  WorkBoardReceiptReference,
} from "../../types";
import {
  buildWorkflowDraft,
  workflowAcceptsArtifact,
  workflowArtifactInputs,
  type WorkflowInfo,
} from "../settings/workflowDraft";
import { useDragResize } from "../../hooks/useDragResize";
import { ResizeHandles } from "../ResizeHandles";
import {
  collectArtifacts,
  formatInspectorValue,
  resolveWorkBoardArtifact,
  type ArtifactRecord,
  type CockpitAuditEvent,
  type WorkflowRunRecord,
  type WorkflowStepRecord,
  type WorkflowTimelineEntry,
} from "./inspector";
import {
  COCKPIT_PANES,
  COCKPIT_LAYOUTS,
  CORE_PANE_IDS,
  getCockpitLayout,
  getDefaultPaneVisibility,
  type CockpitPaneId,
} from "./layouts";
import {
  OutcomeCockpitPanel,
  type OutcomeCockpitState,
  type OutcomeEvidenceSummary,
  type OutcomeGoalSummary,
  type OutcomeResultSummary,
  type OutcomeRouteSummary,
  type OutcomeWorkSummary,
  type OutcomeApprovalSummary,
  type GitHubFollowthroughSummary,
} from "./OutcomeCockpitPanel";
import { GuardianInboxPanel, type GuardianInboxPanelHandle } from "./GuardianInboxPanel";
import { COCKPIT_SECTIONS, CockpitSectionNav } from "./CockpitSectionNav";
import { CockpitHome } from "./CockpitHome";
import { ReportsPanel } from "./ReportsPanel";
import { GuardianCandidateInspector } from "./GuardianCandidateInspector";
import { CanonicalMemoryPanel } from "./CanonicalMemoryPanel";
import { ProcedureV2Review } from "./ProcedureV2Review";
import {
  displayApprovalScopeTarget,
  displayApprovalOwnerMetadata,
  goalWorkflowBindingState,
  isApprovalAuthorityReady,
  redactApprovalText,
  redactIdentifier,
  selectApprovalForWorkflow,
  type ApprovalLoadState,
} from "./cockpitAuthority";
import { SeraphPresencePane } from "./SeraphPresencePane";
import { deriveSeraphPresenceMetadataState, deriveSeraphPresenceState } from "./seraphPresence";
import { CockpitStatusMenu } from "./CockpitStatusMenu";
import { CockpitMoreMenu, type CockpitMenuItem } from "./CockpitMoreMenu";
import { CockpitConversationDock, conversationWindowMeta } from "./CockpitConversationDock";
import { Button, Fold } from "../ui";
import { ConnectionsOverview } from "./ConnectionsOverview";
import { useGoalsInlineHost } from "../quest/QuestPanel";
import { openSettingsSection } from "../../lib/settingsNavigation";
import { CockpitPaneMessage } from "./CockpitPaneMessage";
import {
  chatFabricRouteDegraded,
  deriveChatRuntimeIdentity,
  deriveConnectionItem,
  deriveContextItem,
  deriveDesktopItem,
  deriveInterruptionItem,
  derivePolicyItem,
  deriveVersionItem,
  summarizeShellStatus,
  type ShellStatusAction,
  type ShellStatusItem,
} from "../../lib/cockpitShellStatus";
import "./CockpitShell.css";
import { TelegramCaptureControl } from "./TelegramCaptureControl";
import { ChannelOutputReview } from "./ChannelOutputReview";
import { ChannelTaskReview } from "./ChannelTaskReview";
import { partialInspectionKey, partialJobHasExactReceipt, type PartialArtifactInspectionBinding, type PartialArtifactInspectionRequest, type PartialArtifactInspectionReceipt } from "./partialArtifactInspection";
import { WorkBoardPanel, type WorkBoardArtifactInspectRequest } from "./WorkBoardPanel";
import { RUNTIME_RECEIPT_STORAGE_KEY, activitySpendBucketLabel, approvalActionLabel, buildExtensionManifestEntity, buildMcpEntity, buildSkillEntity, buildWorkflowDefinitionEntity, canOpenLedgerThread, formatAge, formatContinuityLabel, formatExtensionCompatibilityLabel, formatExtensionDiagnosticsSummary, formatOperatorMode, formatUsd, isLocalHostExecutionApproval, normalizeRuntimeStatus, normalizeWorkflowRun, readActionList, shortIdentifier, storeRuntimeReceipt, workflowStepSummary } from "./cockpitViewShared";
import { OperatorSurfacePane, useLatestCallbacks, useOperatorSurfaceState } from "./OperatorSurfacePane";

interface CockpitViewProps {
  onSend: (message: string) => boolean | void | Promise<boolean | void>;
  onSkipOnboarding?: () => void | boolean | Promise<boolean | void>;
}

interface ObserverState {
  time_of_day?: string;
  day_of_week?: string;
  is_working_hours?: boolean;
  user_state?: string;
  interruption_mode?: string;
  attention_budget_remaining?: number;
  active_window?: string | null;
  screen_context?: string | null;
  active_goals_summary?: string;
  data_quality?: string;
  /** #1172: why data_quality is not "good" (comma-separated codes). */
  data_quality_reason?: string | null;
  upcoming_events?: Array<{ summary?: string; start?: string }>;
}

export interface RuntimeInferenceReadiness {
  status?: string;
  reasons?: string[];
  provider?: string;
  active_only?: boolean;
  cloud_egress?: string;
  cloud_consent?: boolean;
  profile_id?: string | null;
}

export interface RuntimeStatus {
  version: string;
  build_id: string;
  provider: string;
  model: string;
  model_label: string;
  api_base?: string;
  effective_runtime?: {
    runtime_path?: string;
    active_profile?: string;
    provider?: string;
    provider_label?: string;
    model?: string;
    model_label?: string;
    mode?: string;
    route_label?: string;
    summary_label?: string;
    api_base?: string;
    vlm_base_url?: string;
    vlm_backend_url?: string;
    vlm_configured?: boolean;
    queue_status_endpoint?: string;
    health_endpoint?: string;
    backend_health_endpoint?: string;
    inference_ready?: boolean;
    inference_readiness?: RuntimeInferenceReadiness;
    legacy_local_route_blocked?: boolean;
  };
  timezone?: string;
  llm_logging_enabled?: boolean;
  model_fabric?: ModelFabricRuntimeStatus;
}

type RuntimeReceiptSource = "runtime_status" | "operator_posture" | "retained";

export interface RuntimeReceipt {
  status: RuntimeStatus;
  source: RuntimeReceiptSource;
}

export interface CapabilityPackReadback {
  pack_id?: string;
  active?: {
    version?: string;
    digest?: string;
    goal_id?: string;
    authority_digest?: string;
    owner_principal_id?: string;
    session_id?: string;
    status?: string;
  } | null;
  jobs?: Array<{ job_id?: string; status?: string; domain?: string; readback_ok?: boolean; reconciliation_required?: boolean }>;
  local_executions?: Array<{ job_id?: string; domain?: string; outcome?: string; artifact?: { readback_ok?: boolean } }>;
  reconciliation?: { status?: string; changes?: Array<{ job_id?: string; status?: string; reason?: string }>; resolved_job_id?: string; resolution_action?: string };
  generation?: number;
}

interface OperatorBenchmarkProofSummary {
  suite_count: number;
  scenario_count: number;
  benchmark_posture: string;
  operator_status: string;
  remaining_gap: string;
  governed_improvement_status: string;
  memory_benchmark_posture?: string;
  user_model_benchmark_posture?: string;
  workflow_endurance_benchmark_posture?: string;
  live_workflow_endurance_canary_posture?: string;
  one_reach_channel_canary_posture?: string;
  trust_boundary_benchmark_posture?: string;
  secure_capability_host_benchmark_posture?: string;
  computer_use_benchmark_posture?: string;
  governed_improvement_benchmark_posture?: string;
}

interface OperatorBenchmarkProofSuite {
  name: string;
  label: string;
  description: string;
  benchmark_axis: string;
  operator_summary: string;
  remaining_gap: string;
  scenario_count: number;
  scenario_names: string[];
}

interface OperatorMemoryBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorMemoryBenchmark {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    dimension_count: number;
    failure_mode_count: number;
    active_failure_count: number;
    contradiction_state: string;
    selective_forgetting_state: string;
  };
  failure_report: OperatorMemoryBenchmarkFailure[];
  policy: {
    retrieval_ranking_policy: string;
    ci_gate_mode: string;
  };
}

interface OperatorGovernedImprovementBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorGovernedImprovementReceipt {
  id: string;
  candidate_name: string;
  target_type: string;
  quality_state: string;
  score: number;
  rollout_state: string;
  acceptance_state: string;
  diversity_guard_state: string;
  rollback_ready: boolean;
  blocked_constraints: string[];
  saved_candidate_path: string;
  receipt_path: string;
  updated_at: string;
}

export interface OperatorBenchmarkProof {
  summary: OperatorBenchmarkProofSummary;
  suites: OperatorBenchmarkProofSuite[];
  memory_benchmark: OperatorMemoryBenchmark | null;
  user_model_benchmark: OperatorUserModelBenchmark | null;
  workflow_endurance_benchmark: OperatorWorkflowEnduranceBenchmark | null;
  live_workflow_endurance_canary: OperatorLiveWorkflowEnduranceCanary | null;
  one_reach_channel_canary: OperatorOneReachChannelCanary | null;
  trust_boundary_benchmark: OperatorTrustBoundaryBenchmark | null;
  secure_capability_host_benchmark: OperatorSecureCapabilityHostBenchmark | null;
  computer_use_benchmark: OperatorComputerUseBenchmark | null;
  governed_improvement: {
    target_count: number;
    target_types: string[];
    required_suite_count: number;
    gate_policy: {
      min_review_ready_score: number;
      min_strong_score: number;
      requires_human_review: boolean;
      blocks_on_constraint_failure: boolean;
      required_benchmark_suites: string[];
      proof_contract: string;
    };
    summary: {
      suite_name: string;
      benchmark_posture: string;
      operator_status: string;
      scenario_count: number;
      dimension_count: number;
      failure_mode_count: number;
      active_failure_count: number;
      anti_misevolution_state: string;
      canary_rollout_state: string;
      rollback_state: string;
      operator_receipt_state: string;
      recent_receipt_count: number;
      held_receipt_count: number;
    } | null;
    failure_report: OperatorGovernedImprovementBenchmarkFailure[];
    policy: {
      preference_diversity_policy: string;
      canary_rollout_policy: string;
      rollback_policy: string;
      acceptance_policy: string;
      operator_visibility: string;
      receipt_surfaces: string[];
      ci_gate_mode: string;
    } | null;
    recent_receipts: OperatorGovernedImprovementReceipt[];
  };
}

interface OperatorUserModelBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorUserModelBenchmark {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    dimension_count: number;
    failure_mode_count: number;
    active_failure_count: number;
    clarification_policy_state: string;
    restraint_policy_state: string;
  };
  failure_report: OperatorUserModelBenchmarkFailure[];
  policy: {
    canonical_authority: string;
    clarify_before_action_policy: string;
    personalization_override_policy: string;
    operator_visibility: string;
    ci_gate_mode: string;
  };
}

interface OperatorWorkflowEnduranceBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorTrustBoundaryBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorSecureCapabilityHostBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorWorkflowEnduranceBenchmark {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    dimension_count: number;
    failure_mode_count: number;
    active_failure_count: number;
    anticipatory_repair_state: string;
    condensation_fidelity_state: string;
    branch_continuity_state: string;
  };
  failure_report: OperatorWorkflowEnduranceBenchmarkFailure[];
  policy: {
    anticipatory_repair_policy: string;
    backup_branch_policy: string;
    condensation_fidelity_policy: string;
    operator_visibility: string;
    ci_gate_mode: string;
  };
}

interface OperatorLiveWorkflowEnduranceCanary {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    session_count: number;
    run_count: number;
    branch_run_count: number;
    checkpoint_count: number;
    failure_injection_count: number;
    recovery_action_count: number;
    artifact_receipt_count: number;
    approval_preservation_count: number;
    trust_boundary_block_count: number;
    audit_receipt_count: number;
    active_failure_count: number;
    claim_boundary: string;
  };
  protocol: {
    replay_command: string;
    time_anchor: string;
    receipt_contract: string[];
  };
  policy: {
    claim_boundary: string;
    receipt_surfaces: string[];
    not_claimed: string[];
    required_receipts: string[];
  };
  sessions: Record<string, unknown>[];
  runs: Record<string, unknown>[];
  operator_story: Record<string, boolean>;
  failure_report: OperatorWorkflowEnduranceBenchmarkFailure[];
}

interface OperatorOneReachChannelCanary {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    selected_channel: string;
    scenario_count: number;
    active_failure_count: number;
    pairing_state: string;
    revocation_state: string;
    health_state: string;
    degraded_state: string;
    retry_state: string;
    thread_continuity_state: string;
    approval_handoff_state: string;
    audit_receipt_count: number;
    e2e_step_count: number;
    channel_sprawl_state: string;
    claim_boundary: string;
  };
  protocol: {
    replay_command: string;
    time_anchor: string;
  };
  policy: {
    claim_boundary: string;
    receipt_surfaces: string[];
    not_claimed: string[];
  };
  receipt: Record<string, unknown>;
  operator_story: Record<string, boolean>;
  failure_report: OperatorWorkflowEnduranceBenchmarkFailure[];
}

interface OperatorTrustBoundaryBenchmark {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    dimension_count: number;
    failure_mode_count: number;
    active_failure_count: number;
    secret_egress_state: string;
    delegation_partition_state: string;
    workflow_replay_state: string;
    operator_receipt_state: string;
  };
  failure_report: OperatorTrustBoundaryBenchmarkFailure[];
  policy: {
    secret_egress_policy: string;
    delegation_partition_policy: string;
    background_execution_policy: string;
    workflow_replay_policy: string;
    operator_visibility: string;
    receipt_surfaces: string[];
    ci_gate_mode: string;
  };
}

interface OperatorSecureCapabilityHostBenchmark {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    dimension_count: number;
    failure_mode_count: number;
    active_failure_count: number;
    credential_egress_state: string;
    workspace_secret_file_state: string;
    process_environment_state: string;
    prompt_surface_state: string;
    delegation_provider_state: string;
  };
  failure_report: OperatorSecureCapabilityHostBenchmarkFailure[];
  policy: {
    credential_egress_policy: string;
    workspace_secret_file_policy: string;
    process_environment_policy: string;
    prompt_surface_policy: string;
    delegation_provider_policy: string;
    operator_visibility: string;
    claim_boundary: string;
    receipt_surfaces: string[];
    ci_gate_mode: string;
  };
}

interface OperatorComputerUseBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

interface OperatorComputerUseBenchmark {
  summary: {
    suite_name: string;
    benchmark_posture: string;
    operator_status: string;
    scenario_count: number;
    dimension_count: number;
    failure_mode_count: number;
    active_failure_count: number;
    browser_replay_state: string;
    desktop_action_state: string;
    cross_surface_receipt_state: string;
  };
  failure_report: OperatorComputerUseBenchmarkFailure[];
  policy: {
    browser_task_replay_policy: string;
    desktop_action_replay_policy: string;
    cross_surface_continuity_policy: string;
    operator_visibility: string;
    receipt_surfaces: string[];
    ci_gate_mode: string;
  };
}

interface OperatorGuardianStateSummary {
  session_id?: string | null;
  overall_confidence: string;
  observer_confidence: string;
  world_model_confidence: string;
  memory_confidence: string;
  current_session_confidence: string;
  recent_sessions_confidence: string;
  intent_uncertainty_level: string;
  intent_resolution: string;
  action_posture: string;
  current_focus: string;
  focus_source: string;
  focus_alignment: string;
  intervention_receptivity: string;
  dominant_thread: string;
  user_model_confidence: string;
}

interface OperatorGuardianStateExplanation {
  judgment_proof_lines: string[];
  intent_uncertainty_diagnostics: string[];
  judgment_risks: string[];
  corroboration_sources: string[];
  preference_inference_diagnostics: string[];
  learning_diagnostics: string[];
  restraint_reasons: string[];
  user_model_benchmark_diagnostics: string[];
  memory_provider_diagnostics: string[];
  memory_reconciliation_diagnostics: string[];
}

interface OperatorGuardianUserModelFacet {
  key: string;
  label: string;
  value: string;
  confidence: string;
  evidence_sources: string[];
  evidence_lines: string[];
}

interface OperatorGuardianUserModelProfile {
  confidence: string;
  restraint_posture: string;
  continuity_strategy: string;
  clarification_watchpoints: string[];
  restraint_reasons: string[];
  evidence_store: string[];
  facets: OperatorGuardianUserModelFacet[];
}

interface OperatorGuardianStateGuidance {
  active_projects: string[];
  active_commitments: string[];
  active_blockers: string[];
  next_up: string[];
  learning_guidance: string | null;
  recent_execution_summary: string | null;
}

interface OperatorGuardianStateObserver {
  user_state?: string | null;
  interruption_mode?: string | null;
  active_window?: string | null;
  active_project?: string | null;
  active_goals_summary?: string | null;
  screen_context?: string | null;
  data_quality?: string | null;
  is_working_hours?: boolean | null;
}

interface OperatorGuardianState {
  summary: OperatorGuardianStateSummary;
  explanation: OperatorGuardianStateExplanation;
  user_model: OperatorGuardianUserModelProfile;
  operator_guidance: OperatorGuardianStateGuidance;
  observer: OperatorGuardianStateObserver;
}

interface GuardianMemoryLiveCandidate {
  id: string;
  kind: string;
  status: string;
  summary: string;
  content: string;
  confidence: number;
  privacy_boundary: string;
  learning_outcome: string;
  stale_evidence: boolean;
  rollback_available: boolean;
  delete_export_state: string;
  recommended_actions: string[];
}

interface GuardianMemoryProviderControl {
  name: string;
  runtime_state: string;
  control_state: string;
  retrieval_allowed: boolean;
  writeback_allowed: boolean;
  advisory_only: boolean;
  notes: string[];
  recommended_actions: string[];
}

interface GuardianMemoryControlReceipt {
  id: string;
  action: string;
  target_kind: string;
  target_id: string;
  summary: string;
  outcome: string;
  changed_memory: boolean;
  changed_provider_state: boolean;
  risk_level: string;
  created_at: string;
}

export interface GuardianMemoryLiveControl {
  summary: {
    operator_status: string;
    memory_candidate_count: number;
    provider_count: number;
    quarantined_provider_count: number;
    stale_candidate_count: number;
    rollback_available_count: number;
    delete_export_pending_count: number;
    action_receipt_count: number;
    claim_boundary: string;
  };
  memory_candidates: GuardianMemoryLiveCandidate[];
  provider_controls: GuardianMemoryProviderControl[];
  action_receipts: GuardianMemoryControlReceipt[];
  blocked_claims: string[];
  policy: Record<string, unknown>;
}

interface OperatorM8GuardianBrainReceipt {
  scenario_id: string;
  action: string;
  reason: string;
  signal: string;
  selected_capability?: {
    id: string;
    label: string;
    lane: string;
    risk_level: string;
    requires_approval: boolean;
    trust_level?: string;
    channel?: string;
  } | null;
  rejected_capabilities: Array<{
    id: string;
    label: string;
    lane: string;
    risk_level: string;
  }>;
  inputs: Record<string, unknown>;
  scores: {
    timing?: string;
    usefulness?: string;
    false_positive_risk?: string;
    false_negative_risk?: string;
    trust_preservation?: string;
    recovery?: string;
  };
  operator_correction: {
    can_correct_action: boolean;
    can_correct_capability: boolean;
    receipt_surface: string;
  };
  claim_boundary: string;
}

interface OperatorM8GuardianBrain {
  summary: {
    operator_status: string;
    decision_count: number;
    action_count: number;
    restraint_count: number;
    capability_choice_count: number;
    approval_preservation_count: number;
    score_dimensions: string[];
    guardian_action_posture: string;
    intent_resolution: string;
    claim_boundary: string;
    receipt_source?: string;
  };
  decision_receipts: OperatorM8GuardianBrainReceipt[];
  capability_choices: NonNullable<OperatorM8GuardianBrainReceipt["selected_capability"]>[];
  restraint_receipts: OperatorM8GuardianBrainReceipt[];
  approval_receipts: OperatorM8GuardianBrainReceipt[];
  proof_receipts: string[];
}

export interface PendingApproval {
  id: string;
  workflow_id?: string | null;
  goal_id?: string | null;
  criterion_id?: string | null;
  candidate_id?: string | null;
  approval_receipt?: Record<string, unknown> | null;
  session_id?: string | null;
  thread_id?: string | null;
  approval_conversation_id?: string | null;
  approval_owner_principal_id?: string | null;
  approval_owner_operator_session_id?: string | null;
  approval_owner_source?: string | null;
  approval_source?: string | null;
  approval_owner_expires_at?: string | number | null;
  approval_expires_at?: string | number | null;
  decision_expires_at?: string | number | null;
  expires_at?: string | number | null;
  approval_scope?: Record<string, unknown> | null;
  approval_context?: Record<string, unknown> | null;
  goal_revision?: number | null;
  plan_revision?: number | null;
  thread_label?: string | null;
  tool_name: string;
  risk_level: string;
  status: string;
  summary: string;
  created_at: string;
  resume_message?: string | null;
  extension_id?: string | null;
  extension_display_name?: string | null;
  extension_action?: string | null;
  package_path?: string | null;
  lifecycle_boundaries?: string[] | null;
  permissions?: Record<string, unknown> | null;
  local_host_execution_required?: boolean;
  required_permissions?: string[];
}

const MAX_APPROVAL_PERMISSION_BYTES = 128;

function isBoundedApprovalPermission(value: unknown): value is string {
  return typeof value === "string"
    && value.trim().length > 0
    && value.length <= MAX_APPROVAL_PERMISSION_BYTES
    && !value.includes("\u0000");
}

function normalizeApprovalPermissionList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter(isBoundedApprovalPermission) : [];
}

function normalizeApprovalPermissions(value: unknown): Record<string, unknown> | null {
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

function approvalPermissionLabels(value: Record<string, unknown> | null | undefined): string[] {
  if (!value) return [];
  const required = normalizeApprovalPermissionList(value.required_permissions);
  const keys = Object.keys(value).filter(isBoundedApprovalPermission).filter((key) => key !== "required_permissions");
  return [...new Set([...required, ...keys])];
}

type ExactApprovalLoadState = "idle" | "loading" | "ready" | "missing" | "unavailable";

function normalizePendingApprovals(value: unknown): PendingApproval[] {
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

interface DaemonPresenceState {
  connected: boolean;
  daemon_alive?: boolean;
  pending_notification_count: number;
  last_native_notification_outcome?: string | null;
  daemon_state?: string | null;
  last_error_kind?: string | null;
  status_reason?: string | null;
  recovery_hint?: string | null;
}

interface GuardianContinuityIntervention {
  id: string;
  session_id?: string | null;
  thread_id?: string | null;
  thread_label?: string | null;
  thread_source?: string | null;
  intervention_type: string;
  content_excerpt: string;
  policy_action: string;
  policy_reason: string;
  delivery_decision?: string | null;
  latest_outcome: string;
  transport?: string | null;
  notification_id?: string | null;
  feedback_type?: string | null;
  continuation_mode?: string | null;
  resume_message?: string | null;
  updated_at: string;
  continuity_surface: string;
}

interface ObserverReachRouteStatus {
  route: string;
  label: string;
  status: string;
  summary: string;
  selected_transport?: string | null;
  selected_mode?: string | null;
  repair_hint?: string | null;
}

interface ObserverImportedReachFamily {
  type: string;
  label: string;
  total: number;
  installed: number;
  ready: number;
  attention: number;
  approval: number;
  packages: string[];
}

interface ObserverImportedReachSummary {
  family_count: number;
  active_family_count: number;
  attention_family_count: number;
  approval_family_count: number;
}

interface ObserverImportedReachSnapshot {
  summary: ObserverImportedReachSummary;
  families: ObserverImportedReachFamily[];
}

interface ObserverSourceAdapterSummary {
  adapter_count: number;
  ready_adapter_count: number;
  degraded_adapter_count: number;
  authenticated_adapter_count: number;
  authenticated_ready_adapter_count: number;
  authenticated_degraded_adapter_count: number;
}

interface ObserverSourceAdapter {
  name: string;
  provider: string;
  source_kind: string;
  authenticated: boolean;
  runtime_state: string;
  adapter_state: string;
  contracts: string[];
  degraded_reason?: string | null;
  next_best_sources: Array<{
    name: string;
    reason: string;
    description: string;
  }>;
}

interface ObserverSourceAdapterSnapshot {
  summary: ObserverSourceAdapterSummary;
  adapters: ObserverSourceAdapter[];
}

interface ObserverPresenceSurface {
  id: string;
  kind: string;
  label: string;
  package_label: string;
  package_id?: string | null;
  status: string;
  active: boolean;
  ready: boolean;
  attention: boolean;
  detail: string;
  repair_hint?: string | null;
  follow_up_hint?: string | null;
  follow_up_prompt?: string | null;
  transport?: string | null;
  source_type?: string | null;
  boundary_posture?: string | null;
  boundary_scope?: string | null;
  trust_state?: string | null;
  pairing_state?: string | null;
  revocation_state?: string | null;
  paired?: boolean | null;
  revoked?: boolean;
  requires_pairing?: boolean;
  device_reach_allowed?: boolean | null;
  blocked_reason?: string | null;
  last_seen_at?: string | null;
  last_ingest_at?: string | null;
  last_capture_at?: string | null;
  last_transport_status?: string | null;
  spool_count?: number;
  spool_bytes?: number;
  spool_oldest_at?: string | null;
  recovery_state?: string | null;
  degraded_state?: string | null;
  revision?: number;
}

interface ObserverPresenceSurfaceSummary {
  surface_count: number;
  active_surface_count: number;
  ready_surface_count: number;
  attention_surface_count: number;
  paired_surface_count?: number;
  unpaired_surface_count?: number;
  revoked_surface_count?: number;
  blocked_device_surface_count?: number;
}

export interface ObserverPresenceSurfaceSnapshot {
  summary: ObserverPresenceSurfaceSummary;
  surfaces: ObserverPresenceSurface[];
}

interface ObserverContinuitySummary {
  continuity_health: string;
  primary_surface: string;
  recommended_focus?: string | null;
  actionable_thread_count: number;
  ambient_item_count: number;
  pending_notification_count: number;
  queued_insight_count: number;
  recent_intervention_count: number;
  degraded_route_count: number;
  degraded_source_adapter_count: number;
  attention_family_count: number;
  presence_surface_count: number;
  attention_presence_surface_count: number;
  paired_presence_surface_count?: number;
  unpaired_presence_surface_count?: number;
  revoked_presence_surface_count?: number;
  blocked_device_surface_count?: number;
}

interface ObserverContinuityThread {
  id: string;
  thread_id?: string | null;
  thread_label?: string | null;
  thread_source?: string | null;
  continuation_mode?: string | null;
  continue_message?: string | null;
  item_count: number;
  pending_notification_count: number;
  queued_insight_count: number;
  recent_intervention_count: number;
  latest_updated_at?: string | null;
  primary_surface: string;
  surfaces: string[];
  summary: string;
  open_thread_available: boolean;
}

interface ObserverContinuityRecoveryAction {
  id: string;
  kind: string;
  label: string;
  detail: string;
  status: string;
  surface: string;
  route?: string | null;
  repair_hint?: string | null;
  thread_id?: string | null;
  continue_message?: string | null;
  open_thread_available: boolean;
  boundary_posture?: string | null;
  boundary_scope?: string | null;
  trust_state?: string | null;
  pairing_state?: string | null;
  revocation_state?: string | null;
  device_reach_allowed?: boolean | null;
  blocked_reason?: string | null;
}

interface ObserverContinuitySnapshot {
  daemon: DaemonPresenceState;
  notifications: Array<{
    id: string;
    intervention_id: string | null;
    title: string;
    body: string;
    intervention_type: string | null;
    urgency: number | null;
    created_at: string;
    surface?: string | null;
    session_id?: string | null;
    thread_id?: string | null;
    thread_label?: string | null;
    thread_source?: string | null;
    continuation_mode?: string | null;
    resume_message?: string | null;
  }>;
  queued_insights: Array<{
    id: string;
    intervention_id: string | null;
    content_excerpt: string;
    intervention_type: string;
    urgency: number;
    reasoning: string;
    session_id?: string | null;
    thread_id?: string | null;
    thread_label?: string | null;
    thread_source?: string | null;
    continuation_mode?: string | null;
    resume_message?: string | null;
    created_at: string;
  }>;
  queued_insight_count: number;
  recent_interventions: GuardianContinuityIntervention[];
  reach?: {
    route_statuses?: ObserverReachRouteStatus[];
  };
  imported_reach?: ObserverImportedReachSnapshot;
  source_adapters?: ObserverSourceAdapterSnapshot;
  presence_surfaces?: ObserverPresenceSurfaceSnapshot;
  summary?: ObserverContinuitySummary;
  threads?: ObserverContinuityThread[];
  recovery_actions?: ObserverContinuityRecoveryAction[];
}

function isContinuityRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function isFiniteNonNegativeInteger(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

function hasConfirmedContinuityPayload(value: unknown): value is ObserverContinuitySnapshot {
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

export interface SkillInfo {
  name: string;
  enabled: boolean;
  description?: string;
  file_path?: string;
  source?: string;
  extension_id?: string | null;
  requires_tools?: string[];
  user_invocable?: boolean;
  availability?: "ready" | "blocked" | "disabled";
  missing_tools?: string[];
  recommended_actions?: CapabilityAction[];
}

export interface McpServerInfo {
  name: string;
  enabled: boolean;
  url?: string;
  description?: string;
  headers?: Record<string, string> | null;
  connected?: boolean;
  tool_count?: number;
  status?: "disconnected" | "connected" | "auth_required" | "error";
  status_message?: string | null;
  has_headers?: boolean;
  auth_hint?: string;
  source?: string;
  extension_id?: string | null;
  extension_reference?: string | null;
  extension_display_name?: string | null;
  availability?: "ready" | "blocked" | "disabled";
  blocked_reason?: string | null;
  recommended_actions?: CapabilityAction[];
}

export interface ToolInfo {
  name: string;
  description?: string;
  risk_level?: string;
  execution_boundaries?: string[];
  accepts_secret_refs?: boolean;
  availability?: "ready" | "blocked";
  blocked_reason?: string | null;
  recommended_actions?: CapabilityAction[];
}

export interface OperatorEntity {
  entityType:
    | "tool"
    | "skill"
    | "mcp"
    | "starter_pack"
    | "workflow_definition"
    | "extension_manifest"
    | "browser_session"
    | "activity_item";
  name: string;
  meta: string;
  summary: string;
  details: Record<string, unknown>;
}

export interface StarterPackInfo {
  name: string;
  label: string;
  description: string;
  sample_prompt?: string;
  skills: string[];
  workflows: string[];
  ready_skills: string[];
  ready_workflows: string[];
  blocked_skills: Array<{ name: string; availability: string; missing_tools?: string[] }>;
  blocked_workflows: Array<{
    name: string;
    availability: string;
    missing_tools?: string[];
    missing_skills?: string[];
  }>;
  availability: "ready" | "partial" | "blocked";
  recommended_actions?: CapabilityAction[];
}

export interface CapabilityAction {
  type:
    | "toggle_skill"
    | "toggle_workflow"
    | "enable_extension"
    | "toggle_mcp_server"
    | "test_mcp_server"
    | "test_native_notification"
    | "set_tool_policy"
    | "set_mcp_policy"
    | "install_catalog_item"
    | "activate_starter_pack"
    | "draft_workflow"
    | "open_settings";
  label: string;
  name?: string;
  mode?: string;
  enabled?: boolean;
  target?: string;
  status?: string;
  detail?: string;
  [key: string]: unknown;
}

export interface CapabilityBootstrapResponse {
  target_type: string;
  name: string;
  label: string;
  status: string;
  ready: boolean;
  availability: string;
  blocking_reasons: string[];
  applied_actions: Array<Record<string, unknown>>;
  manual_actions: CapabilityAction[];
  command?: string | null;
  parameter_schema?: Record<string, unknown>;
  risk_level?: string | null;
  execution_boundaries?: string[];
  overview?: CapabilityOverview;
}

export interface CapabilityPreflightResponse {
  target_type: string;
  name: string;
  label: string;
  description: string;
  availability: string;
  blocking_reasons: string[];
  recommended_actions: CapabilityAction[];
  autorepair_actions: CapabilityAction[];
  command?: string | null;
  parameter_schema?: Record<string, unknown>;
  risk_level?: string | null;
  execution_boundaries?: string[];
  can_autorepair: boolean;
  ready: boolean;
}

interface WorkflowDiagnosticsPayload {
  loaded_count: number;
  error_count: number;
  workflows: Array<Record<string, unknown>>;
  load_errors: Array<{ file_path: string; message: string }>;
}

export interface DoctorPlanRecord {
  id: string;
  label: string;
  source: string;
  createdAt: string;
  availability: string;
  blockingReasons: string[];
  autorepairActions: CapabilityAction[];
  recommendedActions: CapabilityAction[];
  manualActions: CapabilityAction[];
  appliedActions: string[];
  command?: string | null;
  riskLevel?: string | null;
  executionBoundaries?: string[];
}

export interface ExtensionStudioEntry {
  id: string;
  entityType: "workflow_definition" | "skill" | "mcp" | "extension_manifest";
  name: string;
  summary: string;
  availability: string;
  meta: string;
  entity: OperatorEntity;
  extensionId?: string | null;
  packageReference?: string | null;
  packageDisplayName?: string | null;
  packageVersion?: string | null;
  packageLocation?: string | null;
  packageTrust?: string | null;
  studioFormat?: string | null;
  saveSupported?: boolean;
  validationSupported?: boolean;
}

interface ExtensionStudioFileInfo {
  key: string;
  role: "manifest" | "contribution";
  reference: string;
  resolved_path?: string | null;
  label: string;
  display_type: string;
  contribution_type?: string | null;
  format: string;
  editable: boolean;
  save_supported: boolean;
  validation_supported: boolean;
  loaded: boolean;
  name?: string | null;
  status?: string | null;
  source?: string | null;
}

interface ExtensionIssueInfo {
  code: string;
  severity: string;
  message: string;
  contribution_type?: string | null;
  reference?: string | null;
  suggested_fix?: string | null;
}

interface ExtensionLoadErrorInfo {
  source: string;
  message: string;
  phase: string;
  details: Array<Record<string, unknown>>;
}

interface ExtensionToggleTargetInfo {
  type: string;
  name: string;
}

export interface ExtensionPermissionSummary {
  status: string;
  ok: boolean;
  required: Record<string, unknown>;
  missing: Record<string, unknown>;
  risk_level: string;
}

interface ExtensionApprovalProfile {
  requires_runtime_approval: boolean;
  runtime_behavior: string;
  requires_lifecycle_approval: boolean;
  lifecycle_boundaries: string[];
  risk_level: string;
}

interface ExtensionContributionPermissionProfile {
  status: string;
  requires_network: boolean;
  missing_network: boolean;
  requires_approval: boolean;
  approval_behavior: string;
  missing_tools: string[];
  missing_execution_boundaries: string[];
}

export interface ExtensionCapabilityContract {
  schema_version?: string;
  version?: string;
  capability_id?: string;
  family?: string;
  trust_class?: string;
  operator?: {
    display_name?: string | null;
    description?: string | null;
  };
  operator_description?: string | null;
  provenance?: Record<string, unknown>;
  permissions?: {
    declared?: {
      tools?: string[];
      execution_boundaries?: string[];
      network?: boolean | null;
      data_access?: string[];
      mutation_rights?: string[] | Record<string, boolean>;
      audit_events?: string[];
      secrets?: string[];
      env?: string[];
    };
    required?: Record<string, unknown>;
    missing?: Record<string, unknown>;
  };
  runtime?: Record<string, unknown>;
  enforcement?: Record<string, unknown>;
  mutation_rights?: Record<string, boolean>;
  audit?: Record<string, unknown>;
  quarantine?: Record<string, unknown>;
}

interface ExtensionContributionHealth {
  state: string;
  summary?: string | null;
  ready?: boolean;
  enabled?: boolean;
  configured?: boolean;
  connected?: boolean;
  error?: string | null;
}

export interface ExtensionContributionInfo {
  type: string;
  reference: string;
  resolved_path?: string | null;
  name?: string | null;
  description?: string | null;
  status?: string | null;
  loaded: boolean;
  enabled?: boolean | null;
  configured?: boolean | null;
  default_enabled?: boolean | null;
  availability?: string | null;
  source?: string | null;
  platform?: string | null;
  provider_kind?: string | null;
  trigger_type?: string | null;
  schedule?: string | null;
  endpoint?: string | null;
  topic?: string | null;
  adapter_kind?: string | null;
  transport?: string | null;
  source_type?: string | null;
  runtime_profile?: string | null;
  surface_kind?: string | null;
  preferred_panel?: string | null;
  output_surface?: string | null;
  effective_output_surface?: string | null;
  health?: ExtensionContributionHealth | null;
  permission_profile?: ExtensionContributionPermissionProfile | null;
  capability_contract?: ExtensionCapabilityContract | null;
  capability_enforcement?: Record<string, unknown> | null;
  config_fields: Array<Record<string, unknown>>;
  config_keys: string[];
  capabilities: string[];
  delivery_modes: string[];
  requires_network: boolean;
  requires_daemon: boolean;
  approval_behavior?: string | null;
  requires_approval?: boolean;
}

export interface BrowserProviderControlInfo {
  extension_id: string;
  name: string;
  provider_kind: string;
  description: string;
  enabled: boolean;
  configured: boolean;
  selected: boolean;
  execution_mode: string;
  runtime_state: string;
  requires_network: boolean;
  requires_daemon: boolean;
  capabilities: string[];
  credential_surface?: string | null;
  cookie_scope?: string | null;
  profile_persistence?: string | null;
  owner_scope?: string | null;
  remote_transport?: string | null;
  fallback_policy?: string | null;
}

interface BrowserSessionBoundaryDecision {
  state: string;
  enforced: boolean;
  operator_visible: boolean;
}

interface BrowserSessionArtifactProvenance {
  artifact_handle?: string;
  handle?: string;
  artifact_body_digest?: string;
  raw_artifact_body_exposed?: boolean;
  safe_receipt?: Record<string, unknown>;
}

export interface BrowserSessionControlInfo {
  session_id: string;
  owner_session_id: string;
  url: string;
  provider_name: string;
  provider_kind: string;
  execution_mode: string;
  status: string;
  risk_state: string;
  recovery_state: string;
  partition_id: string;
  partition_revision: number;
  boundary_decisions: Record<string, BrowserSessionBoundaryDecision>;
  provider_degradation: {
    degraded?: boolean;
    fallback_labeled?: boolean;
    fallback_reason?: string;
    silent_fallback_allowed?: boolean;
  };
  snapshot_count: number;
  latest_ref?: string | null;
  latest_capture?: string | null;
  latest_summary?: string | null;
  latest_artifact_provenance?: BrowserSessionArtifactProvenance | null;
  control_events: Array<Record<string, unknown>>;
  journal_entry_count: number;
  journal_schema?: string | null;
  updated_at: string;
}

export interface BrowserSessionJournalEntry {
  entry_id: string;
  recorded_at: string;
  action: string;
  status: string;
  session_id: string;
  redaction: {
    metadata_only?: boolean;
    raw_dom_stored?: boolean;
    screenshot_stored?: boolean;
    secret_values_stored?: boolean;
    credential_values_stored?: boolean;
    private_page_content_stored?: boolean;
  };
}

interface ExtensionConnectorSummary {
  total: number;
  ready: number;
  states: Record<string, number>;
}

export interface ExtensionCompatibilityInfo {
  seraph: string;
  current_version?: string | null;
  compatible?: boolean;
}

export interface ExtensionDiagnosticsSummary {
  issue_count: number;
  error_issue_count: number;
  warning_issue_count: number;
  load_error_count: number;
  degraded_contribution_count: number;
  degraded_connector_count: number;
  state_counts: Record<string, number>;
  highlighted_messages: string[];
}

interface ExtensionRollbackSnapshotInfo {
  id: string;
  path?: string | null;
  version?: string | null;
  digest?: string | null;
  reason?: string | null;
  created_at?: string | null;
}

interface ExtensionLifecycleInfo {
  rollback_snapshots?: ExtensionRollbackSnapshotInfo[];
  quarantine?: {
    active?: boolean;
    state?: string | null;
    reason?: string | null;
    updated_at?: string | null;
  } | null;
  last_event?: Record<string, unknown> | null;
}

export interface ExtensionPackageInfo {
  id: string;
  display_name: string;
  version?: string | null;
  version_line?: string | null;
  kind: string;
  trust: string;
  source: string;
  location: string;
  status: string;
  summary?: string | null;
  description?: string | null;
  compatibility?: ExtensionCompatibilityInfo | null;
  publisher?: { name: string; homepage?: string | null; support?: string | null } | null;
  diagnostics_summary?: ExtensionDiagnosticsSummary | null;
  issues: ExtensionIssueInfo[];
  load_errors: ExtensionLoadErrorInfo[];
  toggle_targets: ExtensionToggleTargetInfo[];
  toggleable_contribution_types: string[];
  passive_contribution_types: string[];
  enable_supported: boolean;
  disable_supported: boolean;
  removable: boolean;
  enabled_scope: string;
  configurable: boolean;
  metadata_supported: boolean;
  config_scope: string;
  enabled?: boolean | null;
  config: Record<string, unknown>;
  permission_summary?: ExtensionPermissionSummary | null;
  approval_profile?: ExtensionApprovalProfile | null;
  connector_summary?: ExtensionConnectorSummary | null;
  lifecycle?: ExtensionLifecycleInfo | null;
  lifecycle_receipt_id?: string | null;
  rollback_receipt_id?: string | null;
  rollback_receipt_path?: string | null;
  rollback_ready?: boolean;
  review_state?: string | null;
  revocation_state?: string | null;
  provenance?: Record<string, unknown> | null;
  contributions: ExtensionContributionInfo[];
  studio_files: ExtensionStudioFileInfo[];
}

interface ExtensionLifecyclePlan {
  mode: string;
  recommended_action: "install" | "update" | "none";
  install_allowed: boolean;
  update_supported: boolean;
  current_location?: string | null;
  current_version?: string | null;
  current_source?: string | null;
  candidate_version?: string | null;
  version_relation?: string | null;
  package_changed: boolean;
}

interface ExtensionPathPreview {
  path: string;
  extension_id: string;
  display_name: string;
  version?: string | null;
  version_line?: string | null;
  compatibility?: ExtensionCompatibilityInfo | null;
  diagnostics_summary?: ExtensionDiagnosticsSummary | null;
  ok: boolean;
  results: Array<{ issues?: unknown[] }>;
  load_errors?: Array<Record<string, unknown>>;
  lifecycle_plan?: ExtensionLifecyclePlan | null;
}

interface ExtensionScaffoldResponse {
  status: string;
  path: string;
  created_files: string[];
  preview: ExtensionPathPreview;
}

interface ExtensionLifecycleApprovalDetail {
  type: "approval_required";
  approval_id: string;
  tool_name: string;
  risk_level: string;
  message: string;
}

type LoggedOperatorError = Error & { operatorLogged?: boolean };

export interface CatalogItemInfo {
  name: string;
  catalog_id?: string;
  type: "skill" | "mcp_server" | "extension_pack";
  description: string;
  category?: string;
  bundled?: boolean;
  installed: boolean;
  missing_tools?: string[];
  contribution_types?: string[];
  trust?: string;
  version?: string | null;
  version_line?: string | null;
  installed_version?: string | null;
  update_available?: boolean;
  compatibility?: ExtensionCompatibilityInfo | null;
  publisher?: { name: string; homepage?: string | null; support?: string | null } | null;
  status?: string;
  doctor_ok?: boolean;
  issues?: unknown[];
  load_errors?: unknown[];
  diagnostics_summary?: ExtensionDiagnosticsSummary | null;
  permission_summary?: ExtensionPermissionSummary | null;
  approval_profile?: ExtensionApprovalProfile | null;
  risk_level?: string | null;
  source?: string | null;
  blocking_reasons?: string[];
  recommended_actions?: CapabilityAction[];
}

export interface CapabilityRecommendation {
  id: string;
  label: string;
  description: string;
  action?: CapabilityAction | null;
}

export interface MarketplaceFlowInfo {
  id: string;
  label: string;
  kind: "starter_pack" | "extension_pack";
  availability: "ready" | "partial" | "blocked" | "attention" | "installed";
  summary: string;
  detail: string;
  ready_count: number;
  total_count: number;
  primary_action?: CapabilityAction | null;
  recommended_actions?: CapabilityAction[];
  draft_command?: string | null;
  blocking_reasons?: string[];
  install_items?: string[];
  skills?: string[];
  workflows?: string[];
  related_runbooks?: string[];
  catalog_id?: string;
  installed?: boolean;
  update_available?: boolean;
  version?: string | null;
  version_line?: string | null;
  installed_version?: string | null;
  contribution_types?: string[];
  trust?: string;
  publisher?: { name: string; homepage?: string | null; support?: string | null } | null;
  compatibility?: ExtensionCompatibilityInfo | null;
  diagnostics_summary?: ExtensionDiagnosticsSummary | null;
  status?: string;
}

export interface RunbookInfo {
  id: string;
  name?: string;
  label: string;
  description: string;
  source: "starter_pack" | "workflow";
  command: string;
  availability?: "ready" | "partial" | "blocked" | "disabled";
  blocking_reasons?: string[];
  recommended_actions?: CapabilityAction[];
  parameter_schema?: Record<string, unknown>;
  risk_level?: string;
  execution_boundaries?: string[];
  action?: CapabilityAction | null;
}

interface CapabilityOverview {
  tool_policy_mode: ToolPolicyMode;
  mcp_policy_mode: McpPolicyMode;
  approval_mode: ApprovalMode;
  summary: {
    native_tools_ready: number;
    native_tools_total: number;
    skills_ready: number;
    skills_total: number;
    workflows_ready: number;
    workflows_total: number;
    starter_packs_ready: number;
    starter_packs_total: number;
    mcp_servers_ready: number;
    mcp_servers_total: number;
    marketplace_flows_ready?: number;
    marketplace_flows_total?: number;
  };
  native_tools: ToolInfo[];
  skills: SkillInfo[];
  workflows: WorkflowInfo[];
  mcp_servers: McpServerInfo[];
  starter_packs: StarterPackInfo[];
  catalog_items: CatalogItemInfo[];
  recommendations: CapabilityRecommendation[];
  runbooks: RunbookInfo[];
  marketplace_flows?: MarketplaceFlowInfo[];
}

export interface ActivityLedgerSummary {
  window_hours: number;
  started_at: string;
  total_items: number;
  visible_items?: number;
  visible_groups?: number;
  is_partial?: boolean;
  partial_sources?: string[];
  pending_approvals: number;
  failure_count: number;
  llm_call_count: number;
  llm_cost_usd: number;
  input_tokens: number;
  output_tokens: number;
  user_triggered_llm_calls: number;
  autonomous_llm_calls: number;
  llm_cost_by_runtime_path?: Array<{
    key: string;
    calls: number;
    cost_usd: number;
    input_tokens: number;
    output_tokens: number;
  }>;
  llm_cost_by_capability_family?: Array<{
    key: string;
    calls: number;
    cost_usd: number;
    input_tokens: number;
    output_tokens: number;
  }>;
  categories: Record<string, number>;
}

type ActivityLedgerCategory = "llm" | "workflow" | "approval" | "guardian" | "agent" | "system";
type ActivityLedgerFilter = "all" | ActivityLedgerCategory;

interface ActivityLedgerEntry {
  id: string;
  kind: string;
  category: ActivityLedgerCategory;
  group_key?: string | null;
  title: string;
  summary: string;
  status: string;
  created_at: string;
  updated_at: string;
  thread_id?: string | null;
  thread_label?: string | null;
  continue_message?: string | null;
  replay_draft?: string | null;
  replay_allowed?: boolean;
  replay_block_reason?: string | null;
  recommended_actions?: CapabilityAction[];
  source: string;
  model?: string | null;
  provider?: string | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  cost_usd?: number | null;
  duration_ms?: number | null;
  metadata?: Record<string, unknown>;
}

interface ActivityLedgerGroupChild {
  key: string;
  icon: string;
  label: string;
  summary: string;
  meta: string;
  status: string;
  item?: ActivityLedgerEntry;
}

interface ActivityLedgerGroup {
  key: string;
  lead: ActivityLedgerEntry;
  icon: string;
  title: string;
  summary: string;
  detail?: string | null;
  meta: string;
  footer: string | null;
  updatedAt: string;
  children: ActivityLedgerGroupChild[];
}

export interface OperatorTriageEntry {
  id: string;
  kind: "approval" | "workflow" | "queued" | "reach";
  label: string;
  detail: string;
  meta: string;
  priority: number;
  threadId?: string | null;
  continueMessage?: string | null;
  repairDraft?: string | null;
  draftActionLabel?: "repair" | "follow-up";
  approval?: PendingApproval;
  workflow?: WorkflowRunRecord;
  route?: ObserverReachRouteStatus;
  recoveryAction?: ObserverContinuityRecoveryAction;
}

export interface OperatorEvidenceEntry {
  id: string;
  kind: "approval" | "artifact" | "trace";
  label: string;
  detail: string;
  meta: string;
  sortKey: number;
  threadId?: string | null;
  continueMessage?: string | null;
  approval?: PendingApproval;
  artifact?: ArtifactRecord;
  workflow?: WorkflowRunRecord;
  trace?: ChatMessage;
  audit?: CockpitAuditEvent | null;
}

export interface OperatorWorkflowEntry {
  id: string;
  label: string;
  detail: string;
  meta: string;
  priority: number;
  threadId?: string | null;
  workflow: WorkflowRunRecord;
  latestBranch: WorkflowRunRecord | null;
  bestContinuation: WorkflowRunRecord | null;
  latestFailure: { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null;
  outputPath: string | null;
  historySummary: string;
  branchSummary: string;
}

interface ArtifactLineageResolution {
  sourceWorkflow: WorkflowRunRecord | null;
  candidateWorkflows: WorkflowRunRecord[];
  ambiguous: boolean;
  unresolvedReason: "ambiguous" | "unavailable" | null;
}

export type ToolPolicyMode = "safe" | "balanced" | "full";
export type McpPolicyMode = "disabled" | "approval" | "full";
export type ApprovalMode = "off" | "high_risk";

export type InspectorSelection =
  | { kind: "approval"; approval: PendingApproval }
  | { kind: "workflow"; workflow: WorkflowRunRecord }
  | { kind: "intervention"; intervention: GuardianContinuityIntervention }
  | { kind: "trace"; message: ChatMessage }
  | { kind: "audit"; event: CockpitAuditEvent }
  | { kind: "operator"; entity: OperatorEntity }
  | { kind: "artifact"; artifact: BoardArtifactRecord };

function labelForRole(message: ChatMessage): string {
  if (message.role === "approval") return "approval";
  if (message.role === "clarification") return "clarification";
  if (message.role === "proactive") return message.interventionType ?? "proactive";
  if (message.role === "step") return message.toolUsed ?? "step";
  return message.role;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(
    target.isContentEditable
    || target.closest("input, textarea, select, [contenteditable=\"true\"]"),
  );
}

function isPresenceReachBlocked(value: {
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

function continuityBoundaryParts(value: {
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

function formatCapabilityAction(action: Record<string, unknown>): string {
  const type = typeof action.type === "string" ? action.type : "action";
  const name = typeof action.name === "string" ? action.name : null;
  const mode = typeof action.mode === "string" ? action.mode : null;
  const status = typeof action.status === "string" ? action.status : null;
  const detail = typeof action.detail === "string" ? action.detail : null;
  const target = (typeof action.target === "string" ? action.target : null) ?? name ?? mode ?? detail ?? "";
  return `${type.replace(/_/g, " ")}${target ? ` · ${target}` : ""}${status ? ` · ${status}` : ""}`;
}

function formatLifecyclePlanSummary(preview: ExtensionPathPreview | null | undefined): string | null {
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

const SUPPORTED_CAPABILITY_ACTION_TYPES = new Set<CapabilityAction["type"]>([
  "enable_extension",
  "toggle_skill",
  "toggle_workflow",
  "toggle_mcp_server",
  "test_mcp_server",
  "test_native_notification",
  "set_tool_policy",
  "set_mcp_policy",
  "install_catalog_item",
  "activate_starter_pack",
  "open_settings",
]);

const LOW_RISK_BATCH_CAPABILITY_ACTION_TYPES = new Set<CapabilityAction["type"]>([
  "toggle_skill",
  "toggle_workflow",
  "test_mcp_server",
  "test_native_notification",
  "open_settings",
]);

function isLowRiskBatchCapabilityAction(action: CapabilityAction): boolean {
  return LOW_RISK_BATCH_CAPABILITY_ACTION_TYPES.has(action.type);
}

function managedFileName(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  const segments = trimmed.split(/[\\/]/).filter(Boolean);
  const candidate = segments[segments.length - 1];
  return candidate && candidate.trim() ? candidate.trim() : null;
}

function normalizeExtensionStudioFile(value: Record<string, unknown>): ExtensionStudioFileInfo | null {
  if (typeof value.key !== "string" || typeof value.reference !== "string" || typeof value.label !== "string") {
    return null;
  }
  const role = value.role === "manifest" ? "manifest" : "contribution";
  return {
    key: value.key,
    role,
    reference: value.reference,
    resolved_path: typeof value.resolved_path === "string" ? value.resolved_path : null,
    label: value.label,
    display_type: typeof value.display_type === "string" ? value.display_type : "file",
    contribution_type: typeof value.contribution_type === "string" ? value.contribution_type : null,
    format: typeof value.format === "string" ? value.format : "text",
    editable: Boolean(value.editable),
    save_supported: Boolean(value.save_supported),
    validation_supported: Boolean(value.validation_supported),
    loaded: value.loaded !== false,
    name: typeof value.name === "string" ? value.name : null,
    status: typeof value.status === "string" ? value.status : null,
    source: typeof value.source === "string" ? value.source : null,
  };
}

function normalizeExtensionIssue(value: Record<string, unknown>): ExtensionIssueInfo | null {
  if (
    typeof value.code !== "string"
    || typeof value.severity !== "string"
    || typeof value.message !== "string"
  ) {
    return null;
  }
  return {
    code: value.code,
    severity: value.severity,
    message: value.message,
    contribution_type: typeof value.contribution_type === "string" ? value.contribution_type : null,
    reference: typeof value.reference === "string" ? value.reference : null,
    suggested_fix: typeof value.suggested_fix === "string" ? value.suggested_fix : null,
  };
}

function normalizeExtensionLoadError(value: Record<string, unknown>): ExtensionLoadErrorInfo | null {
  if (
    typeof value.source !== "string"
    || typeof value.message !== "string"
    || typeof value.phase !== "string"
  ) {
    return null;
  }
  return {
    source: value.source,
    message: value.message,
    phase: value.phase,
    details: Array.isArray(value.details)
      ? value.details.flatMap((entry) => (
        entry && typeof entry === "object" && !Array.isArray(entry)
          ? [entry as Record<string, unknown>]
          : []
      ))
      : [],
  };
}

function normalizeExtensionToggleTarget(value: Record<string, unknown>): ExtensionToggleTargetInfo | null {
  if (typeof value.type !== "string" || typeof value.name !== "string") {
    return null;
  }
  return {
    type: value.type,
    name: value.name,
  };
}

function normalizeExtensionPermissionSummary(value: unknown): ExtensionPermissionSummary | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    status: typeof record.status === "string" ? record.status : "unknown",
    ok: Boolean(record.ok),
    required: record.required && typeof record.required === "object" && !Array.isArray(record.required)
      ? record.required as Record<string, unknown>
      : {},
    missing: record.missing && typeof record.missing === "object" && !Array.isArray(record.missing)
      ? record.missing as Record<string, unknown>
      : {},
    risk_level: typeof record.risk_level === "string" ? record.risk_level : "low",
  };
}

function normalizeExtensionApprovalProfile(value: unknown): ExtensionApprovalProfile | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    requires_runtime_approval: Boolean(record.requires_runtime_approval),
    runtime_behavior: typeof record.runtime_behavior === "string" ? record.runtime_behavior : "never",
    requires_lifecycle_approval: Boolean(record.requires_lifecycle_approval),
    lifecycle_boundaries: Array.isArray(record.lifecycle_boundaries)
      ? record.lifecycle_boundaries.filter((entry): entry is string => typeof entry === "string")
      : [],
    risk_level: typeof record.risk_level === "string" ? record.risk_level : "low",
  };
}

function normalizeContributionPermissionProfile(value: unknown): ExtensionContributionPermissionProfile | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    status: typeof record.status === "string" ? record.status : "unknown",
    requires_network: Boolean(record.requires_network),
    missing_network: Boolean(record.missing_network),
    requires_approval: Boolean(record.requires_approval),
    approval_behavior: typeof record.approval_behavior === "string" ? record.approval_behavior : "never",
    missing_tools: Array.isArray(record.missing_tools)
      ? record.missing_tools.filter((entry): entry is string => typeof entry === "string")
      : [],
    missing_execution_boundaries: Array.isArray(record.missing_execution_boundaries)
      ? record.missing_execution_boundaries.filter((entry): entry is string => typeof entry === "string")
      : [],
  };
}

function normalizeContributionHealth(value: unknown): ExtensionContributionHealth | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    state: typeof record.state === "string" ? record.state : "unknown",
    summary: typeof record.summary === "string" ? record.summary : null,
    ready: typeof record.ready === "boolean" ? record.ready : undefined,
    enabled: typeof record.enabled === "boolean" ? record.enabled : undefined,
    configured: typeof record.configured === "boolean" ? record.configured : undefined,
    connected: typeof record.connected === "boolean" ? record.connected : undefined,
    error: typeof record.error === "string" ? record.error : null,
  };
}

function normalizeExtensionConnectorSummary(value: unknown): ExtensionConnectorSummary | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  return {
    total: typeof record.total === "number" ? record.total : 0,
    ready: typeof record.ready === "number" ? record.ready : 0,
    states: record.states && typeof record.states === "object" && !Array.isArray(record.states)
      ? Object.fromEntries(
        Object.entries(record.states as Record<string, unknown>).flatMap(([key, entry]) => (
          typeof entry === "number" ? [[key, entry]] : []
        )),
      )
      : {},
  };
}

function normalizeExtensionCompatibility(value: unknown): ExtensionCompatibilityInfo | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  if (typeof record.seraph !== "string") return null;
  return {
    seraph: record.seraph,
    current_version: typeof record.current_version === "string" ? record.current_version : null,
    compatible: typeof record.compatible === "boolean" ? record.compatible : undefined,
  };
}

function normalizeExtensionDiagnosticsSummary(value: unknown): ExtensionDiagnosticsSummary | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  return {
    issue_count: typeof record.issue_count === "number" ? record.issue_count : 0,
    error_issue_count: typeof record.error_issue_count === "number" ? record.error_issue_count : 0,
    warning_issue_count: typeof record.warning_issue_count === "number" ? record.warning_issue_count : 0,
    load_error_count: typeof record.load_error_count === "number" ? record.load_error_count : 0,
    degraded_contribution_count: typeof record.degraded_contribution_count === "number" ? record.degraded_contribution_count : 0,
    degraded_connector_count: typeof record.degraded_connector_count === "number" ? record.degraded_connector_count : 0,
    state_counts:
      record.state_counts && typeof record.state_counts === "object" && !Array.isArray(record.state_counts)
        ? (Object.fromEntries(
          Object.entries(record.state_counts as Record<string, unknown>)
            .filter(([, count]) => typeof count === "number"),
        ) as Record<string, number>)
        : {},
    highlighted_messages: Array.isArray(record.highlighted_messages)
      ? record.highlighted_messages.filter((entry): entry is string => typeof entry === "string")
      : [],
  };
}

function normalizeOperatorBenchmarkProof(value: unknown): OperatorBenchmarkProof | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  const governedImprovement = record.governed_improvement;
  if (
    !summary || typeof summary !== "object" || Array.isArray(summary)
    || !governedImprovement || typeof governedImprovement !== "object" || Array.isArray(governedImprovement)
  ) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  const governedRecord = governedImprovement as Record<string, unknown>;
  const gatePolicy = governedRecord.gate_policy;
  if (!gatePolicy || typeof gatePolicy !== "object" || Array.isArray(gatePolicy)) {
    return null;
  }
  const gatePolicyRecord = gatePolicy as Record<string, unknown>;
  const memoryBenchmark = record.memory_benchmark;
  const userModelBenchmark = record.user_model_benchmark;
  const workflowEnduranceBenchmark = record.workflow_endurance_benchmark;
  const liveWorkflowEnduranceCanary = record.live_workflow_endurance_canary;
  const oneReachChannelCanary = record.one_reach_channel_canary;
  const trustBoundaryBenchmark = record.trust_boundary_benchmark;
  const secureCapabilityHostBenchmark = record.secure_capability_host_benchmark;
  const computerUseBenchmark = record.computer_use_benchmark;
  const governedBenchmarkSummary = governedRecord.summary;
  const governedBenchmarkPolicy = governedRecord.policy;
  let normalizedMemoryBenchmark: OperatorMemoryBenchmark | null = null;
  let normalizedUserModelBenchmark: OperatorUserModelBenchmark | null = null;
  let normalizedWorkflowEnduranceBenchmark: OperatorWorkflowEnduranceBenchmark | null = null;
  let normalizedLiveWorkflowEnduranceCanary: OperatorLiveWorkflowEnduranceCanary | null = null;
  let normalizedOneReachChannelCanary: OperatorOneReachChannelCanary | null = null;
  let normalizedTrustBoundaryBenchmark: OperatorTrustBoundaryBenchmark | null = null;
  let normalizedSecureCapabilityHostBenchmark: OperatorSecureCapabilityHostBenchmark | null = null;
  let normalizedComputerUseBenchmark: OperatorComputerUseBenchmark | null = null;
  let normalizedGovernedBenchmarkSummary: OperatorBenchmarkProof["governed_improvement"]["summary"] = null;
  let normalizedGovernedBenchmarkPolicy: OperatorBenchmarkProof["governed_improvement"]["policy"] = null;
  let normalizedGovernedBenchmarkFailures: OperatorGovernedImprovementBenchmarkFailure[] = [];
  let normalizedGovernedBenchmarkReceipts: OperatorGovernedImprovementReceipt[] = [];
  if (memoryBenchmark && typeof memoryBenchmark === "object" && !Array.isArray(memoryBenchmark)) {
    const memoryBenchmarkRecord = memoryBenchmark as Record<string, unknown>;
    const memorySummary = memoryBenchmarkRecord.summary;
    const memoryPolicy = memoryBenchmarkRecord.policy;
    if (
      memorySummary && typeof memorySummary === "object" && !Array.isArray(memorySummary)
      && memoryPolicy && typeof memoryPolicy === "object" && !Array.isArray(memoryPolicy)
    ) {
      const memorySummaryRecord = memorySummary as Record<string, unknown>;
      const memoryPolicyRecord = memoryPolicy as Record<string, unknown>;
      normalizedMemoryBenchmark = {
        summary: {
          suite_name: typeof memorySummaryRecord.suite_name === "string" ? memorySummaryRecord.suite_name : "guardian_memory_quality",
          benchmark_posture: typeof memorySummaryRecord.benchmark_posture === "string" ? memorySummaryRecord.benchmark_posture : "unknown",
          operator_status: typeof memorySummaryRecord.operator_status === "string" ? memorySummaryRecord.operator_status : "unknown",
          scenario_count: typeof memorySummaryRecord.scenario_count === "number" ? memorySummaryRecord.scenario_count : 0,
          dimension_count: typeof memorySummaryRecord.dimension_count === "number" ? memorySummaryRecord.dimension_count : 0,
          failure_mode_count: typeof memorySummaryRecord.failure_mode_count === "number" ? memorySummaryRecord.failure_mode_count : 0,
          active_failure_count: typeof memorySummaryRecord.active_failure_count === "number" ? memorySummaryRecord.active_failure_count : 0,
          contradiction_state: typeof memorySummaryRecord.contradiction_state === "string" ? memorySummaryRecord.contradiction_state : "unknown",
          selective_forgetting_state: typeof memorySummaryRecord.selective_forgetting_state === "string" ? memorySummaryRecord.selective_forgetting_state : "unknown",
        },
        failure_report: Array.isArray(memoryBenchmarkRecord.failure_report)
          ? memoryBenchmarkRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : "",
              reason: typeof failure.reason === "string" ? failure.reason : "unknown",
            }];
          })
          : [],
        policy: {
          retrieval_ranking_policy: typeof memoryPolicyRecord.retrieval_ranking_policy === "string"
            ? memoryPolicyRecord.retrieval_ranking_policy
            : "unknown",
          ci_gate_mode: typeof memoryPolicyRecord.ci_gate_mode === "string" ? memoryPolicyRecord.ci_gate_mode : "unknown",
        },
      };
    }
  }
  if (userModelBenchmark && typeof userModelBenchmark === "object" && !Array.isArray(userModelBenchmark)) {
    const userModelBenchmarkRecord = userModelBenchmark as Record<string, unknown>;
    const userModelSummary = userModelBenchmarkRecord.summary;
    const userModelPolicy = userModelBenchmarkRecord.policy;
    if (
      userModelSummary && typeof userModelSummary === "object" && !Array.isArray(userModelSummary)
      && userModelPolicy && typeof userModelPolicy === "object" && !Array.isArray(userModelPolicy)
    ) {
      const userModelSummaryRecord = userModelSummary as Record<string, unknown>;
      const userModelPolicyRecord = userModelPolicy as Record<string, unknown>;
      normalizedUserModelBenchmark = {
        summary: {
          suite_name: typeof userModelSummaryRecord.suite_name === "string" ? userModelSummaryRecord.suite_name : "guardian_user_model_restraint",
          benchmark_posture: typeof userModelSummaryRecord.benchmark_posture === "string" ? userModelSummaryRecord.benchmark_posture : "unknown",
          operator_status: typeof userModelSummaryRecord.operator_status === "string" ? userModelSummaryRecord.operator_status : "unknown",
          scenario_count: typeof userModelSummaryRecord.scenario_count === "number" ? userModelSummaryRecord.scenario_count : 0,
          dimension_count: typeof userModelSummaryRecord.dimension_count === "number" ? userModelSummaryRecord.dimension_count : 0,
          failure_mode_count: typeof userModelSummaryRecord.failure_mode_count === "number" ? userModelSummaryRecord.failure_mode_count : 0,
          active_failure_count: typeof userModelSummaryRecord.active_failure_count === "number" ? userModelSummaryRecord.active_failure_count : 0,
          clarification_policy_state: typeof userModelSummaryRecord.clarification_policy_state === "string" ? userModelSummaryRecord.clarification_policy_state : "unknown",
          restraint_policy_state: typeof userModelSummaryRecord.restraint_policy_state === "string" ? userModelSummaryRecord.restraint_policy_state : "unknown",
        },
        failure_report: Array.isArray(userModelBenchmarkRecord.failure_report)
          ? userModelBenchmarkRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : "",
              reason: typeof failure.reason === "string" ? failure.reason : "unknown",
            }];
          })
          : [],
        policy: {
          canonical_authority: typeof userModelPolicyRecord.canonical_authority === "string" ? userModelPolicyRecord.canonical_authority : "unknown",
          clarify_before_action_policy: typeof userModelPolicyRecord.clarify_before_action_policy === "string"
            ? userModelPolicyRecord.clarify_before_action_policy
            : "unknown",
          personalization_override_policy: typeof userModelPolicyRecord.personalization_override_policy === "string"
            ? userModelPolicyRecord.personalization_override_policy
            : "unknown",
          operator_visibility: typeof userModelPolicyRecord.operator_visibility === "string" ? userModelPolicyRecord.operator_visibility : "unknown",
          ci_gate_mode: typeof userModelPolicyRecord.ci_gate_mode === "string" ? userModelPolicyRecord.ci_gate_mode : "unknown",
        },
      };
    }
  }
  if (workflowEnduranceBenchmark && typeof workflowEnduranceBenchmark === "object" && !Array.isArray(workflowEnduranceBenchmark)) {
    const workflowBenchmarkRecord = workflowEnduranceBenchmark as Record<string, unknown>;
    const workflowSummary = workflowBenchmarkRecord.summary;
    const workflowPolicy = workflowBenchmarkRecord.policy;
    if (
      workflowSummary && typeof workflowSummary === "object" && !Array.isArray(workflowSummary)
      && workflowPolicy && typeof workflowPolicy === "object" && !Array.isArray(workflowPolicy)
    ) {
      const workflowSummaryRecord = workflowSummary as Record<string, unknown>;
      const workflowPolicyRecord = workflowPolicy as Record<string, unknown>;
      normalizedWorkflowEnduranceBenchmark = {
        summary: {
          suite_name: typeof workflowSummaryRecord.suite_name === "string" ? workflowSummaryRecord.suite_name : "workflow_endurance_and_repair",
          benchmark_posture: typeof workflowSummaryRecord.benchmark_posture === "string" ? workflowSummaryRecord.benchmark_posture : "unknown",
          operator_status: typeof workflowSummaryRecord.operator_status === "string" ? workflowSummaryRecord.operator_status : "unknown",
          scenario_count: typeof workflowSummaryRecord.scenario_count === "number" ? workflowSummaryRecord.scenario_count : 0,
          dimension_count: typeof workflowSummaryRecord.dimension_count === "number" ? workflowSummaryRecord.dimension_count : 0,
          failure_mode_count: typeof workflowSummaryRecord.failure_mode_count === "number" ? workflowSummaryRecord.failure_mode_count : 0,
          active_failure_count: typeof workflowSummaryRecord.active_failure_count === "number" ? workflowSummaryRecord.active_failure_count : 0,
          anticipatory_repair_state: typeof workflowSummaryRecord.anticipatory_repair_state === "string"
            ? workflowSummaryRecord.anticipatory_repair_state
            : "unknown",
          condensation_fidelity_state: typeof workflowSummaryRecord.condensation_fidelity_state === "string"
            ? workflowSummaryRecord.condensation_fidelity_state
            : "unknown",
          branch_continuity_state: typeof workflowSummaryRecord.branch_continuity_state === "string"
            ? workflowSummaryRecord.branch_continuity_state
            : "unknown",
        },
        failure_report: Array.isArray(workflowBenchmarkRecord.failure_report)
          ? workflowBenchmarkRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : "",
              reason: typeof failure.reason === "string" ? failure.reason : "unknown",
            }];
          })
          : [],
        policy: {
          anticipatory_repair_policy: typeof workflowPolicyRecord.anticipatory_repair_policy === "string"
            ? workflowPolicyRecord.anticipatory_repair_policy
            : "unknown",
          backup_branch_policy: typeof workflowPolicyRecord.backup_branch_policy === "string"
            ? workflowPolicyRecord.backup_branch_policy
            : "unknown",
          condensation_fidelity_policy: typeof workflowPolicyRecord.condensation_fidelity_policy === "string"
            ? workflowPolicyRecord.condensation_fidelity_policy
            : "unknown",
          operator_visibility: typeof workflowPolicyRecord.operator_visibility === "string"
            ? workflowPolicyRecord.operator_visibility
            : "unknown",
          ci_gate_mode: typeof workflowPolicyRecord.ci_gate_mode === "string"
            ? workflowPolicyRecord.ci_gate_mode
            : "unknown",
        },
      };
    }
  }
  if (liveWorkflowEnduranceCanary && typeof liveWorkflowEnduranceCanary === "object" && !Array.isArray(liveWorkflowEnduranceCanary)) {
    const canaryRecord = liveWorkflowEnduranceCanary as Record<string, unknown>;
    const canarySummary = canaryRecord.summary;
    const canaryProtocol = canaryRecord.protocol;
    const canaryPolicy = canaryRecord.policy;
    const canaryStory = canaryRecord.operator_story;
    if (
      canarySummary && typeof canarySummary === "object" && !Array.isArray(canarySummary)
      && canaryProtocol && typeof canaryProtocol === "object" && !Array.isArray(canaryProtocol)
      && canaryPolicy && typeof canaryPolicy === "object" && !Array.isArray(canaryPolicy)
      && canaryStory && typeof canaryStory === "object" && !Array.isArray(canaryStory)
    ) {
      const summaryValue = canarySummary as Record<string, unknown>;
      const protocolValue = canaryProtocol as Record<string, unknown>;
      const policyValue = canaryPolicy as Record<string, unknown>;
      const storyValue = canaryStory as Record<string, unknown>;
      normalizedLiveWorkflowEnduranceCanary = {
        summary: {
          suite_name: typeof summaryValue.suite_name === "string" ? summaryValue.suite_name : "live_workflow_endurance_canary",
          benchmark_posture: typeof summaryValue.benchmark_posture === "string" ? summaryValue.benchmark_posture : "unknown",
          operator_status: typeof summaryValue.operator_status === "string" ? summaryValue.operator_status : "unknown",
          scenario_count: typeof summaryValue.scenario_count === "number" ? summaryValue.scenario_count : 0,
          session_count: typeof summaryValue.session_count === "number" ? summaryValue.session_count : 0,
          run_count: typeof summaryValue.run_count === "number" ? summaryValue.run_count : 0,
          branch_run_count: typeof summaryValue.branch_run_count === "number" ? summaryValue.branch_run_count : 0,
          checkpoint_count: typeof summaryValue.checkpoint_count === "number" ? summaryValue.checkpoint_count : 0,
          failure_injection_count: typeof summaryValue.failure_injection_count === "number" ? summaryValue.failure_injection_count : 0,
          recovery_action_count: typeof summaryValue.recovery_action_count === "number" ? summaryValue.recovery_action_count : 0,
          artifact_receipt_count: typeof summaryValue.artifact_receipt_count === "number" ? summaryValue.artifact_receipt_count : 0,
          approval_preservation_count: typeof summaryValue.approval_preservation_count === "number" ? summaryValue.approval_preservation_count : 0,
          trust_boundary_block_count: typeof summaryValue.trust_boundary_block_count === "number" ? summaryValue.trust_boundary_block_count : 0,
          audit_receipt_count: typeof summaryValue.audit_receipt_count === "number" ? summaryValue.audit_receipt_count : 0,
          active_failure_count: typeof summaryValue.active_failure_count === "number" ? summaryValue.active_failure_count : 0,
          claim_boundary: typeof summaryValue.claim_boundary === "string" ? summaryValue.claim_boundary : "unknown",
        },
        protocol: {
          replay_command: typeof protocolValue.replay_command === "string" ? protocolValue.replay_command : "",
          time_anchor: typeof protocolValue.time_anchor === "string"
            ? protocolValue.time_anchor
            : typeof protocolValue.fixed_time_anchor === "string" ? protocolValue.fixed_time_anchor : "",
          receipt_contract: Array.isArray(protocolValue.receipt_contract)
            ? protocolValue.receipt_contract.filter((item): item is string => typeof item === "string")
            : Array.isArray(policyValue.required_receipts)
              ? policyValue.required_receipts.filter((item): item is string => typeof item === "string")
            : [],
        },
        policy: {
          claim_boundary: typeof policyValue.claim_boundary === "string" ? policyValue.claim_boundary : "unknown",
          receipt_surfaces: Array.isArray(policyValue.receipt_surfaces)
            ? policyValue.receipt_surfaces.filter((item): item is string => typeof item === "string")
            : [],
          not_claimed: Array.isArray(policyValue.not_claimed)
            ? policyValue.not_claimed.filter((item): item is string => typeof item === "string")
            : [],
          required_receipts: Array.isArray(policyValue.required_receipts)
            ? policyValue.required_receipts.filter((item): item is string => typeof item === "string")
            : [],
        },
        sessions: Array.isArray(canaryRecord.sessions)
          ? canaryRecord.sessions.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === "object" && !Array.isArray(item))
          : [],
        runs: Array.isArray(canaryRecord.runs)
          ? canaryRecord.runs.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === "object" && !Array.isArray(item))
          : [],
        operator_story: {
          multi_session_visible: Boolean(storyValue.multi_session_visible),
          delegated_owner_visible: Boolean(storyValue.delegated_owner_visible),
          checkpoint_branch_visible: Boolean(storyValue.checkpoint_branch_visible),
          failure_recovery_visible: Boolean(storyValue.failure_recovery_visible),
          artifact_comparison_visible: Boolean(storyValue.artifact_comparison_visible),
          approval_preservation_visible: Boolean(storyValue.approval_preservation_visible),
          trust_boundary_fail_closed_visible: Boolean(storyValue.trust_boundary_fail_closed_visible),
          audit_trail_visible: Boolean(storyValue.audit_trail_visible),
        },
        failure_report: Array.isArray(canaryRecord.failure_report)
          ? canaryRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : typeof failure.scenario_name === "string" ? failure.scenario_name : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : typeof failure.error === "string" ? failure.error : "",
              reason: typeof failure.reason === "string" ? failure.reason : "deterministic_eval_failure",
            }];
          })
          : [],
      };
    }
  }
  if (oneReachChannelCanary && typeof oneReachChannelCanary === "object" && !Array.isArray(oneReachChannelCanary)) {
    const canaryRecord = oneReachChannelCanary as Record<string, unknown>;
    const canarySummary = canaryRecord.summary;
    const canaryProtocol = canaryRecord.protocol;
    const canaryPolicy = canaryRecord.policy;
    const canaryReceipt = canaryRecord.receipt;
    const canaryStory = canaryRecord.operator_story;
    if (
      canarySummary && typeof canarySummary === "object" && !Array.isArray(canarySummary)
      && canaryProtocol && typeof canaryProtocol === "object" && !Array.isArray(canaryProtocol)
      && canaryPolicy && typeof canaryPolicy === "object" && !Array.isArray(canaryPolicy)
      && canaryReceipt && typeof canaryReceipt === "object" && !Array.isArray(canaryReceipt)
      && canaryStory && typeof canaryStory === "object" && !Array.isArray(canaryStory)
    ) {
      const summaryValue = canarySummary as Record<string, unknown>;
      const protocolValue = canaryProtocol as Record<string, unknown>;
      const policyValue = canaryPolicy as Record<string, unknown>;
      const storyValue = canaryStory as Record<string, unknown>;
      normalizedOneReachChannelCanary = {
        summary: {
          suite_name: typeof summaryValue.suite_name === "string" ? summaryValue.suite_name : "one_excellent_reach_channel_canary",
          benchmark_posture: typeof summaryValue.benchmark_posture === "string" ? summaryValue.benchmark_posture : "unknown",
          operator_status: typeof summaryValue.operator_status === "string" ? summaryValue.operator_status : "unknown",
          selected_channel: typeof summaryValue.selected_channel === "string" ? summaryValue.selected_channel : "unknown",
          scenario_count: typeof summaryValue.scenario_count === "number" ? summaryValue.scenario_count : 0,
          active_failure_count: typeof summaryValue.active_failure_count === "number" ? summaryValue.active_failure_count : 0,
          pairing_state: typeof summaryValue.pairing_state === "string" ? summaryValue.pairing_state : "unknown",
          revocation_state: typeof summaryValue.revocation_state === "string" ? summaryValue.revocation_state : "unknown",
          health_state: typeof summaryValue.health_state === "string" ? summaryValue.health_state : "unknown",
          degraded_state: typeof summaryValue.degraded_state === "string" ? summaryValue.degraded_state : "unknown",
          retry_state: typeof summaryValue.retry_state === "string" ? summaryValue.retry_state : "unknown",
          thread_continuity_state: typeof summaryValue.thread_continuity_state === "string" ? summaryValue.thread_continuity_state : "unknown",
          approval_handoff_state: typeof summaryValue.approval_handoff_state === "string" ? summaryValue.approval_handoff_state : "unknown",
          audit_receipt_count: typeof summaryValue.audit_receipt_count === "number" ? summaryValue.audit_receipt_count : 0,
          e2e_step_count: typeof summaryValue.e2e_step_count === "number" ? summaryValue.e2e_step_count : 0,
          channel_sprawl_state: typeof summaryValue.channel_sprawl_state === "string" ? summaryValue.channel_sprawl_state : "unknown",
          claim_boundary: typeof summaryValue.claim_boundary === "string" ? summaryValue.claim_boundary : "unknown",
        },
        protocol: {
          replay_command: typeof protocolValue.replay_command === "string" ? protocolValue.replay_command : "",
          time_anchor: typeof protocolValue.time_anchor === "string" ? protocolValue.time_anchor : "",
        },
        policy: {
          claim_boundary: typeof policyValue.claim_boundary === "string" ? policyValue.claim_boundary : "unknown",
          receipt_surfaces: Array.isArray(policyValue.receipt_surfaces)
            ? policyValue.receipt_surfaces.filter((item): item is string => typeof item === "string")
            : [],
          not_claimed: Array.isArray(policyValue.not_claimed)
            ? policyValue.not_claimed.filter((item): item is string => typeof item === "string")
            : [],
        },
        receipt: canaryReceipt as Record<string, unknown>,
        operator_story: {
          single_channel_selected: Boolean(storyValue.single_channel_selected),
          channel_sprawl_rejected: Boolean(storyValue.channel_sprawl_rejected),
          pairing_visible: Boolean(storyValue.pairing_visible),
          revocation_fail_closed_visible: Boolean(storyValue.revocation_fail_closed_visible),
          health_visible: Boolean(storyValue.health_visible),
          retry_visible: Boolean(storyValue.retry_visible),
          thread_continuity_visible: Boolean(storyValue.thread_continuity_visible),
          memory_context_visible: Boolean(storyValue.memory_context_visible),
          approval_handoff_visible: Boolean(storyValue.approval_handoff_visible),
          audit_trail_visible: Boolean(storyValue.audit_trail_visible),
          degraded_state_ui_visible: Boolean(storyValue.degraded_state_ui_visible),
          e2e_flow_visible: Boolean(storyValue.e2e_flow_visible),
        },
        failure_report: Array.isArray(canaryRecord.failure_report)
          ? canaryRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : typeof failure.scenario_name === "string" ? failure.scenario_name : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : typeof failure.error === "string" ? failure.error : "",
              reason: typeof failure.reason === "string" ? failure.reason : "deterministic_eval_failure",
            }];
          })
          : [],
      };
    }
  }
  if (trustBoundaryBenchmark && typeof trustBoundaryBenchmark === "object" && !Array.isArray(trustBoundaryBenchmark)) {
    const trustBenchmarkRecord = trustBoundaryBenchmark as Record<string, unknown>;
    const trustSummary = trustBenchmarkRecord.summary;
    const trustPolicy = trustBenchmarkRecord.policy;
    if (
      trustSummary && typeof trustSummary === "object" && !Array.isArray(trustSummary)
      && trustPolicy && typeof trustPolicy === "object" && !Array.isArray(trustPolicy)
    ) {
      const trustSummaryRecord = trustSummary as Record<string, unknown>;
      const trustPolicyRecord = trustPolicy as Record<string, unknown>;
      normalizedTrustBoundaryBenchmark = {
        summary: {
          suite_name: typeof trustSummaryRecord.suite_name === "string" ? trustSummaryRecord.suite_name : "trust_boundary_and_safety_receipts",
          benchmark_posture: typeof trustSummaryRecord.benchmark_posture === "string" ? trustSummaryRecord.benchmark_posture : "unknown",
          operator_status: typeof trustSummaryRecord.operator_status === "string" ? trustSummaryRecord.operator_status : "unknown",
          scenario_count: typeof trustSummaryRecord.scenario_count === "number" ? trustSummaryRecord.scenario_count : 0,
          dimension_count: typeof trustSummaryRecord.dimension_count === "number" ? trustSummaryRecord.dimension_count : 0,
          failure_mode_count: typeof trustSummaryRecord.failure_mode_count === "number" ? trustSummaryRecord.failure_mode_count : 0,
          active_failure_count: typeof trustSummaryRecord.active_failure_count === "number" ? trustSummaryRecord.active_failure_count : 0,
          secret_egress_state: typeof trustSummaryRecord.secret_egress_state === "string" ? trustSummaryRecord.secret_egress_state : "unknown",
          delegation_partition_state: typeof trustSummaryRecord.delegation_partition_state === "string" ? trustSummaryRecord.delegation_partition_state : "unknown",
          workflow_replay_state: typeof trustSummaryRecord.workflow_replay_state === "string" ? trustSummaryRecord.workflow_replay_state : "unknown",
          operator_receipt_state: typeof trustSummaryRecord.operator_receipt_state === "string" ? trustSummaryRecord.operator_receipt_state : "unknown",
        },
        failure_report: Array.isArray(trustBenchmarkRecord.failure_report)
          ? trustBenchmarkRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : "",
              reason: typeof failure.reason === "string" ? failure.reason : "unknown",
            }];
          })
          : [],
        policy: {
          secret_egress_policy: typeof trustPolicyRecord.secret_egress_policy === "string" ? trustPolicyRecord.secret_egress_policy : "unknown",
          delegation_partition_policy: typeof trustPolicyRecord.delegation_partition_policy === "string" ? trustPolicyRecord.delegation_partition_policy : "unknown",
          background_execution_policy: typeof trustPolicyRecord.background_execution_policy === "string" ? trustPolicyRecord.background_execution_policy : "unknown",
          workflow_replay_policy: typeof trustPolicyRecord.workflow_replay_policy === "string" ? trustPolicyRecord.workflow_replay_policy : "unknown",
          operator_visibility: typeof trustPolicyRecord.operator_visibility === "string" ? trustPolicyRecord.operator_visibility : "unknown",
          receipt_surfaces: Array.isArray(trustPolicyRecord.receipt_surfaces)
            ? trustPolicyRecord.receipt_surfaces.filter((item): item is string => typeof item === "string")
            : [],
          ci_gate_mode: typeof trustPolicyRecord.ci_gate_mode === "string" ? trustPolicyRecord.ci_gate_mode : "unknown",
        },
      };
    }
  }
  if (secureCapabilityHostBenchmark && typeof secureCapabilityHostBenchmark === "object" && !Array.isArray(secureCapabilityHostBenchmark)) {
    const secureHostRecord = secureCapabilityHostBenchmark as Record<string, unknown>;
    const secureHostSummary = secureHostRecord.summary;
    const secureHostPolicy = secureHostRecord.policy;
    if (
      secureHostSummary && typeof secureHostSummary === "object" && !Array.isArray(secureHostSummary)
      && secureHostPolicy && typeof secureHostPolicy === "object" && !Array.isArray(secureHostPolicy)
    ) {
      const secureSummaryRecord = secureHostSummary as Record<string, unknown>;
      const securePolicyRecord = secureHostPolicy as Record<string, unknown>;
      normalizedSecureCapabilityHostBenchmark = {
        summary: {
          suite_name: typeof secureSummaryRecord.suite_name === "string" ? secureSummaryRecord.suite_name : "secure_capability_host",
          benchmark_posture: typeof secureSummaryRecord.benchmark_posture === "string" ? secureSummaryRecord.benchmark_posture : "unknown",
          operator_status: typeof secureSummaryRecord.operator_status === "string" ? secureSummaryRecord.operator_status : "unknown",
          scenario_count: typeof secureSummaryRecord.scenario_count === "number" ? secureSummaryRecord.scenario_count : 0,
          dimension_count: typeof secureSummaryRecord.dimension_count === "number" ? secureSummaryRecord.dimension_count : 0,
          failure_mode_count: typeof secureSummaryRecord.failure_mode_count === "number" ? secureSummaryRecord.failure_mode_count : 0,
          active_failure_count: typeof secureSummaryRecord.active_failure_count === "number" ? secureSummaryRecord.active_failure_count : 0,
          credential_egress_state: typeof secureSummaryRecord.credential_egress_state === "string" ? secureSummaryRecord.credential_egress_state : "unknown",
          workspace_secret_file_state: typeof secureSummaryRecord.workspace_secret_file_state === "string" ? secureSummaryRecord.workspace_secret_file_state : "unknown",
          process_environment_state: typeof secureSummaryRecord.process_environment_state === "string" ? secureSummaryRecord.process_environment_state : "unknown",
          prompt_surface_state: typeof secureSummaryRecord.prompt_surface_state === "string" ? secureSummaryRecord.prompt_surface_state : "unknown",
          delegation_provider_state: typeof secureSummaryRecord.delegation_provider_state === "string" ? secureSummaryRecord.delegation_provider_state : "unknown",
        },
        failure_report: Array.isArray(secureHostRecord.failure_report)
          ? secureHostRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : "",
              reason: typeof failure.reason === "string" ? failure.reason : "unknown",
            }];
          })
          : [],
        policy: {
          credential_egress_policy: typeof securePolicyRecord.credential_egress_policy === "string" ? securePolicyRecord.credential_egress_policy : "unknown",
          workspace_secret_file_policy: typeof securePolicyRecord.workspace_secret_file_policy === "string" ? securePolicyRecord.workspace_secret_file_policy : "unknown",
          process_environment_policy: typeof securePolicyRecord.process_environment_policy === "string" ? securePolicyRecord.process_environment_policy : "unknown",
          prompt_surface_policy: typeof securePolicyRecord.prompt_surface_policy === "string" ? securePolicyRecord.prompt_surface_policy : "unknown",
          delegation_provider_policy: typeof securePolicyRecord.delegation_provider_policy === "string" ? securePolicyRecord.delegation_provider_policy : "unknown",
          operator_visibility: typeof securePolicyRecord.operator_visibility === "string" ? securePolicyRecord.operator_visibility : "unknown",
          claim_boundary: typeof securePolicyRecord.claim_boundary === "string" ? securePolicyRecord.claim_boundary : "unknown",
          receipt_surfaces: Array.isArray(securePolicyRecord.receipt_surfaces)
            ? securePolicyRecord.receipt_surfaces.filter((item): item is string => typeof item === "string")
            : [],
          ci_gate_mode: typeof securePolicyRecord.ci_gate_mode === "string" ? securePolicyRecord.ci_gate_mode : "unknown",
        },
      };
    }
  }
  if (computerUseBenchmark && typeof computerUseBenchmark === "object" && !Array.isArray(computerUseBenchmark)) {
    const computerBenchmarkRecord = computerUseBenchmark as Record<string, unknown>;
    const computerSummary = computerBenchmarkRecord.summary;
    const computerPolicy = computerBenchmarkRecord.policy;
    if (
      computerSummary && typeof computerSummary === "object" && !Array.isArray(computerSummary)
      && computerPolicy && typeof computerPolicy === "object" && !Array.isArray(computerPolicy)
    ) {
      const computerSummaryRecord = computerSummary as Record<string, unknown>;
      const computerPolicyRecord = computerPolicy as Record<string, unknown>;
      normalizedComputerUseBenchmark = {
        summary: {
          suite_name: typeof computerSummaryRecord.suite_name === "string" ? computerSummaryRecord.suite_name : "computer_use_browser_desktop",
          benchmark_posture: typeof computerSummaryRecord.benchmark_posture === "string" ? computerSummaryRecord.benchmark_posture : "unknown",
          operator_status: typeof computerSummaryRecord.operator_status === "string" ? computerSummaryRecord.operator_status : "unknown",
          scenario_count: typeof computerSummaryRecord.scenario_count === "number" ? computerSummaryRecord.scenario_count : 0,
          dimension_count: typeof computerSummaryRecord.dimension_count === "number" ? computerSummaryRecord.dimension_count : 0,
          failure_mode_count: typeof computerSummaryRecord.failure_mode_count === "number" ? computerSummaryRecord.failure_mode_count : 0,
          active_failure_count: typeof computerSummaryRecord.active_failure_count === "number" ? computerSummaryRecord.active_failure_count : 0,
          browser_replay_state: typeof computerSummaryRecord.browser_replay_state === "string" ? computerSummaryRecord.browser_replay_state : "unknown",
          desktop_action_state: typeof computerSummaryRecord.desktop_action_state === "string" ? computerSummaryRecord.desktop_action_state : "unknown",
          cross_surface_receipt_state: typeof computerSummaryRecord.cross_surface_receipt_state === "string" ? computerSummaryRecord.cross_surface_receipt_state : "unknown",
        },
        failure_report: Array.isArray(computerBenchmarkRecord.failure_report)
          ? computerBenchmarkRecord.failure_report.flatMap((entry) => {
            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
            const failure = entry as Record<string, unknown>;
            return [{
              type: typeof failure.type === "string" ? failure.type : "unknown",
              summary: typeof failure.summary === "string" ? failure.summary : "",
              reason: typeof failure.reason === "string" ? failure.reason : "unknown",
            }];
          })
          : [],
        policy: {
          browser_task_replay_policy: typeof computerPolicyRecord.browser_task_replay_policy === "string"
            ? computerPolicyRecord.browser_task_replay_policy
            : "unknown",
          desktop_action_replay_policy: typeof computerPolicyRecord.desktop_action_replay_policy === "string"
            ? computerPolicyRecord.desktop_action_replay_policy
            : "unknown",
          cross_surface_continuity_policy: typeof computerPolicyRecord.cross_surface_continuity_policy === "string"
            ? computerPolicyRecord.cross_surface_continuity_policy
            : "unknown",
          operator_visibility: typeof computerPolicyRecord.operator_visibility === "string"
            ? computerPolicyRecord.operator_visibility
            : "unknown",
          receipt_surfaces: Array.isArray(computerPolicyRecord.receipt_surfaces)
            ? computerPolicyRecord.receipt_surfaces.filter((item): item is string => typeof item === "string")
            : [],
          ci_gate_mode: typeof computerPolicyRecord.ci_gate_mode === "string" ? computerPolicyRecord.ci_gate_mode : "unknown",
        },
      };
    }
  }
  if (
    governedBenchmarkSummary && typeof governedBenchmarkSummary === "object" && !Array.isArray(governedBenchmarkSummary)
    && governedBenchmarkPolicy && typeof governedBenchmarkPolicy === "object" && !Array.isArray(governedBenchmarkPolicy)
  ) {
    const governedSummaryRecord = governedBenchmarkSummary as Record<string, unknown>;
    const governedPolicyRecord = governedBenchmarkPolicy as Record<string, unknown>;
    normalizedGovernedBenchmarkSummary = {
      suite_name: typeof governedSummaryRecord.suite_name === "string" ? governedSummaryRecord.suite_name : "governed_improvement",
      benchmark_posture: typeof governedSummaryRecord.benchmark_posture === "string" ? governedSummaryRecord.benchmark_posture : "unknown",
      operator_status: typeof governedSummaryRecord.operator_status === "string" ? governedSummaryRecord.operator_status : "unknown",
      scenario_count: typeof governedSummaryRecord.scenario_count === "number" ? governedSummaryRecord.scenario_count : 0,
      dimension_count: typeof governedSummaryRecord.dimension_count === "number" ? governedSummaryRecord.dimension_count : 0,
      failure_mode_count: typeof governedSummaryRecord.failure_mode_count === "number" ? governedSummaryRecord.failure_mode_count : 0,
      active_failure_count: typeof governedSummaryRecord.active_failure_count === "number" ? governedSummaryRecord.active_failure_count : 0,
      anti_misevolution_state: typeof governedSummaryRecord.anti_misevolution_state === "string" ? governedSummaryRecord.anti_misevolution_state : "unknown",
      canary_rollout_state: typeof governedSummaryRecord.canary_rollout_state === "string" ? governedSummaryRecord.canary_rollout_state : "unknown",
      rollback_state: typeof governedSummaryRecord.rollback_state === "string" ? governedSummaryRecord.rollback_state : "unknown",
      operator_receipt_state: typeof governedSummaryRecord.operator_receipt_state === "string" ? governedSummaryRecord.operator_receipt_state : "unknown",
      recent_receipt_count: typeof governedSummaryRecord.recent_receipt_count === "number" ? governedSummaryRecord.recent_receipt_count : 0,
      held_receipt_count: typeof governedSummaryRecord.held_receipt_count === "number" ? governedSummaryRecord.held_receipt_count : 0,
    };
    normalizedGovernedBenchmarkPolicy = {
      preference_diversity_policy: typeof governedPolicyRecord.preference_diversity_policy === "string" ? governedPolicyRecord.preference_diversity_policy : "unknown",
      canary_rollout_policy: typeof governedPolicyRecord.canary_rollout_policy === "string" ? governedPolicyRecord.canary_rollout_policy : "unknown",
      rollback_policy: typeof governedPolicyRecord.rollback_policy === "string" ? governedPolicyRecord.rollback_policy : "unknown",
      acceptance_policy: typeof governedPolicyRecord.acceptance_policy === "string" ? governedPolicyRecord.acceptance_policy : "unknown",
      operator_visibility: typeof governedPolicyRecord.operator_visibility === "string" ? governedPolicyRecord.operator_visibility : "unknown",
      receipt_surfaces: Array.isArray(governedPolicyRecord.receipt_surfaces)
        ? governedPolicyRecord.receipt_surfaces.filter((item): item is string => typeof item === "string")
        : [],
      ci_gate_mode: typeof governedPolicyRecord.ci_gate_mode === "string" ? governedPolicyRecord.ci_gate_mode : "unknown",
    };
    normalizedGovernedBenchmarkFailures = Array.isArray(governedRecord.failure_report)
      ? governedRecord.failure_report.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const failure = entry as Record<string, unknown>;
        return [{
          type: typeof failure.type === "string" ? failure.type : "unknown",
          summary: typeof failure.summary === "string" ? failure.summary : "",
          reason: typeof failure.reason === "string" ? failure.reason : "unknown",
        }];
      })
      : [];
    normalizedGovernedBenchmarkReceipts = Array.isArray(governedRecord.recent_receipts)
      ? governedRecord.recent_receipts.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const receipt = entry as Record<string, unknown>;
        return [{
          id: typeof receipt.id === "string" ? receipt.id : "receipt",
          candidate_name: typeof receipt.candidate_name === "string" ? receipt.candidate_name : "Candidate",
          target_type: typeof receipt.target_type === "string" ? receipt.target_type : "unknown",
          quality_state: typeof receipt.quality_state === "string" ? receipt.quality_state : "unknown",
          score: typeof receipt.score === "number" ? receipt.score : 0,
          rollout_state: typeof receipt.rollout_state === "string" ? receipt.rollout_state : "unknown",
          acceptance_state: typeof receipt.acceptance_state === "string" ? receipt.acceptance_state : "unknown",
          diversity_guard_state: typeof receipt.diversity_guard_state === "string" ? receipt.diversity_guard_state : "unknown",
          rollback_ready: Boolean(receipt.rollback_ready),
          blocked_constraints: Array.isArray(receipt.blocked_constraints)
            ? receipt.blocked_constraints.filter((item): item is string => typeof item === "string")
            : [],
          saved_candidate_path: typeof receipt.saved_candidate_path === "string" ? receipt.saved_candidate_path : "",
          receipt_path: typeof receipt.receipt_path === "string" ? receipt.receipt_path : "",
          updated_at: typeof receipt.updated_at === "string" ? receipt.updated_at : "",
        }];
      })
      : [];
  }
  return {
    summary: {
      suite_count: typeof summaryRecord.suite_count === "number" ? summaryRecord.suite_count : 0,
      scenario_count: typeof summaryRecord.scenario_count === "number" ? summaryRecord.scenario_count : 0,
      benchmark_posture: typeof summaryRecord.benchmark_posture === "string" ? summaryRecord.benchmark_posture : "unknown",
      operator_status: typeof summaryRecord.operator_status === "string" ? summaryRecord.operator_status : "unknown",
      remaining_gap: typeof summaryRecord.remaining_gap === "string" ? summaryRecord.remaining_gap : "unknown",
      governed_improvement_status: typeof summaryRecord.governed_improvement_status === "string" ? summaryRecord.governed_improvement_status : "unknown",
      memory_benchmark_posture: typeof summaryRecord.memory_benchmark_posture === "string"
        ? summaryRecord.memory_benchmark_posture
        : "unknown",
      user_model_benchmark_posture: typeof summaryRecord.user_model_benchmark_posture === "string"
        ? summaryRecord.user_model_benchmark_posture
        : "unknown",
      workflow_endurance_benchmark_posture: typeof summaryRecord.workflow_endurance_benchmark_posture === "string"
        ? summaryRecord.workflow_endurance_benchmark_posture
        : "unknown",
      live_workflow_endurance_canary_posture: typeof summaryRecord.live_workflow_endurance_canary_posture === "string"
        ? summaryRecord.live_workflow_endurance_canary_posture
        : "unknown",
      one_reach_channel_canary_posture: typeof summaryRecord.one_reach_channel_canary_posture === "string"
        ? summaryRecord.one_reach_channel_canary_posture
        : "unknown",
      trust_boundary_benchmark_posture: typeof summaryRecord.trust_boundary_benchmark_posture === "string"
        ? summaryRecord.trust_boundary_benchmark_posture
        : "unknown",
      secure_capability_host_benchmark_posture: typeof summaryRecord.secure_capability_host_benchmark_posture === "string"
        ? summaryRecord.secure_capability_host_benchmark_posture
        : "unknown",
      computer_use_benchmark_posture: typeof summaryRecord.computer_use_benchmark_posture === "string"
        ? summaryRecord.computer_use_benchmark_posture
        : "unknown",
      governed_improvement_benchmark_posture: typeof summaryRecord.governed_improvement_benchmark_posture === "string"
        ? summaryRecord.governed_improvement_benchmark_posture
        : "unknown",
    },
    suites: Array.isArray(record.suites)
      ? record.suites.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const suite = entry as Record<string, unknown>;
        return [{
          name: typeof suite.name === "string" ? suite.name : "suite",
          label: typeof suite.label === "string" ? suite.label : "Suite",
          description: typeof suite.description === "string" ? suite.description : "",
          benchmark_axis: typeof suite.benchmark_axis === "string" ? suite.benchmark_axis : "unknown",
          operator_summary: typeof suite.operator_summary === "string" ? suite.operator_summary : "",
          remaining_gap: typeof suite.remaining_gap === "string" ? suite.remaining_gap : "",
          scenario_count: typeof suite.scenario_count === "number" ? suite.scenario_count : 0,
          scenario_names: Array.isArray(suite.scenario_names)
            ? suite.scenario_names.filter((item): item is string => typeof item === "string")
            : [],
        }];
    })
      : [],
    memory_benchmark: normalizedMemoryBenchmark,
    user_model_benchmark: normalizedUserModelBenchmark,
    workflow_endurance_benchmark: normalizedWorkflowEnduranceBenchmark,
    live_workflow_endurance_canary: normalizedLiveWorkflowEnduranceCanary,
    one_reach_channel_canary: normalizedOneReachChannelCanary,
    trust_boundary_benchmark: normalizedTrustBoundaryBenchmark,
    secure_capability_host_benchmark: normalizedSecureCapabilityHostBenchmark,
    computer_use_benchmark: normalizedComputerUseBenchmark,
    governed_improvement: {
      target_count: typeof governedRecord.target_count === "number" ? governedRecord.target_count : 0,
      target_types: Array.isArray(governedRecord.target_types)
        ? governedRecord.target_types.filter((item): item is string => typeof item === "string")
        : [],
      required_suite_count: typeof governedRecord.required_suite_count === "number" ? governedRecord.required_suite_count : 0,
      gate_policy: {
        min_review_ready_score: typeof gatePolicyRecord.min_review_ready_score === "number" ? gatePolicyRecord.min_review_ready_score : 0.7,
        min_strong_score: typeof gatePolicyRecord.min_strong_score === "number" ? gatePolicyRecord.min_strong_score : 0.9,
        requires_human_review: Boolean(gatePolicyRecord.requires_human_review),
        blocks_on_constraint_failure: Boolean(gatePolicyRecord.blocks_on_constraint_failure),
        required_benchmark_suites: Array.isArray(gatePolicyRecord.required_benchmark_suites)
          ? gatePolicyRecord.required_benchmark_suites.filter((item): item is string => typeof item === "string")
          : [],
        proof_contract: typeof gatePolicyRecord.proof_contract === "string" ? gatePolicyRecord.proof_contract : "unknown",
      },
      summary: normalizedGovernedBenchmarkSummary,
      failure_report: normalizedGovernedBenchmarkFailures,
      policy: normalizedGovernedBenchmarkPolicy,
      recent_receipts: normalizedGovernedBenchmarkReceipts,
    },
  };
}

function normalizeOperatorGuardianState(value: unknown): OperatorGuardianState | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const record = value as Record<string, unknown>;
  const summary = record.summary;
  const explanation = record.explanation;
  const operatorGuidance = record.operator_guidance;
  const observer = record.observer;
  if (
    !summary || typeof summary !== "object" || Array.isArray(summary)
    || !explanation || typeof explanation !== "object" || Array.isArray(explanation)
    || !operatorGuidance || typeof operatorGuidance !== "object" || Array.isArray(operatorGuidance)
    || !observer || typeof observer !== "object" || Array.isArray(observer)
  ) {
    return null;
  }
  const summaryRecord = summary as Record<string, unknown>;
  const explanationRecord = explanation as Record<string, unknown>;
  const guidanceRecord = operatorGuidance as Record<string, unknown>;
  const observerRecord = observer as Record<string, unknown>;
  const userModelRecord = record.user_model && typeof record.user_model === "object" && !Array.isArray(record.user_model)
    ? record.user_model as Record<string, unknown>
    : null;
  return {
    summary: {
      session_id: typeof summaryRecord.session_id === "string" ? summaryRecord.session_id : null,
      overall_confidence: typeof summaryRecord.overall_confidence === "string" ? summaryRecord.overall_confidence : "unknown",
      observer_confidence: typeof summaryRecord.observer_confidence === "string" ? summaryRecord.observer_confidence : "unknown",
      world_model_confidence: typeof summaryRecord.world_model_confidence === "string" ? summaryRecord.world_model_confidence : "unknown",
      memory_confidence: typeof summaryRecord.memory_confidence === "string" ? summaryRecord.memory_confidence : "unknown",
      current_session_confidence: typeof summaryRecord.current_session_confidence === "string" ? summaryRecord.current_session_confidence : "unknown",
      recent_sessions_confidence: typeof summaryRecord.recent_sessions_confidence === "string" ? summaryRecord.recent_sessions_confidence : "unknown",
      intent_uncertainty_level: typeof summaryRecord.intent_uncertainty_level === "string" ? summaryRecord.intent_uncertainty_level : "clear",
      intent_resolution: typeof summaryRecord.intent_resolution === "string" ? summaryRecord.intent_resolution : "proceed",
      action_posture: typeof summaryRecord.action_posture === "string" ? summaryRecord.action_posture : "act_when_grounded",
      current_focus: typeof summaryRecord.current_focus === "string" ? summaryRecord.current_focus : "No clear focus signal",
      focus_source: typeof summaryRecord.focus_source === "string" ? summaryRecord.focus_source : "unknown",
      focus_alignment: typeof summaryRecord.focus_alignment === "string" ? summaryRecord.focus_alignment : "unknown",
      intervention_receptivity: typeof summaryRecord.intervention_receptivity === "string" ? summaryRecord.intervention_receptivity : "unknown",
      dominant_thread: typeof summaryRecord.dominant_thread === "string" ? summaryRecord.dominant_thread : "No dominant thread",
      user_model_confidence: typeof summaryRecord.user_model_confidence === "string" ? summaryRecord.user_model_confidence : "empty",
    },
    explanation: {
      judgment_proof_lines: Array.isArray(explanationRecord.judgment_proof_lines)
        ? explanationRecord.judgment_proof_lines.filter((item): item is string => typeof item === "string")
        : [],
      intent_uncertainty_diagnostics: Array.isArray(explanationRecord.intent_uncertainty_diagnostics)
        ? explanationRecord.intent_uncertainty_diagnostics.filter((item): item is string => typeof item === "string")
        : [],
      judgment_risks: Array.isArray(explanationRecord.judgment_risks)
        ? explanationRecord.judgment_risks.filter((item): item is string => typeof item === "string")
        : [],
      corroboration_sources: Array.isArray(explanationRecord.corroboration_sources)
        ? explanationRecord.corroboration_sources.filter((item): item is string => typeof item === "string")
        : [],
      preference_inference_diagnostics: Array.isArray(explanationRecord.preference_inference_diagnostics)
        ? explanationRecord.preference_inference_diagnostics.filter((item): item is string => typeof item === "string")
        : [],
      learning_diagnostics: Array.isArray(explanationRecord.learning_diagnostics)
        ? explanationRecord.learning_diagnostics.filter((item): item is string => typeof item === "string")
        : [],
      restraint_reasons: Array.isArray(explanationRecord.restraint_reasons)
        ? explanationRecord.restraint_reasons.filter((item): item is string => typeof item === "string")
        : [],
      user_model_benchmark_diagnostics: Array.isArray(explanationRecord.user_model_benchmark_diagnostics)
        ? explanationRecord.user_model_benchmark_diagnostics.filter((item): item is string => typeof item === "string")
        : [],
      memory_provider_diagnostics: Array.isArray(explanationRecord.memory_provider_diagnostics)
        ? explanationRecord.memory_provider_diagnostics.filter((item): item is string => typeof item === "string")
        : [],
      memory_reconciliation_diagnostics: Array.isArray(explanationRecord.memory_reconciliation_diagnostics)
        ? explanationRecord.memory_reconciliation_diagnostics.filter((item): item is string => typeof item === "string")
        : [],
    },
    user_model: {
      confidence: userModelRecord && typeof userModelRecord.confidence === "string" ? userModelRecord.confidence : "empty",
      restraint_posture: userModelRecord && typeof userModelRecord.restraint_posture === "string" ? userModelRecord.restraint_posture : "act_when_grounded",
      continuity_strategy: userModelRecord && typeof userModelRecord.continuity_strategy === "string" ? userModelRecord.continuity_strategy : "preserve_current_context",
      clarification_watchpoints: userModelRecord && Array.isArray(userModelRecord.clarification_watchpoints)
        ? userModelRecord.clarification_watchpoints.filter((item): item is string => typeof item === "string")
        : [],
      restraint_reasons: userModelRecord && Array.isArray(userModelRecord.restraint_reasons)
        ? userModelRecord.restraint_reasons.filter((item): item is string => typeof item === "string")
        : [],
      evidence_store: userModelRecord && Array.isArray(userModelRecord.evidence_store)
        ? userModelRecord.evidence_store.filter((item): item is string => typeof item === "string")
        : [],
      facets: userModelRecord && Array.isArray(userModelRecord.facets)
        ? userModelRecord.facets.flatMap((item) => {
          if (!item || typeof item !== "object" || Array.isArray(item)) return [];
          const facet = item as Record<string, unknown>;
          return [{
            key: typeof facet.key === "string" ? facet.key : "facet",
            label: typeof facet.label === "string" ? facet.label : "Facet",
            value: typeof facet.value === "string" ? facet.value : "unknown",
            confidence: typeof facet.confidence === "string" ? facet.confidence : "unknown",
            evidence_sources: Array.isArray(facet.evidence_sources)
              ? facet.evidence_sources.filter((entry): entry is string => typeof entry === "string")
              : [],
            evidence_lines: Array.isArray(facet.evidence_lines)
              ? facet.evidence_lines.filter((entry): entry is string => typeof entry === "string")
              : [],
          }];
        })
        : [],
    },
    operator_guidance: {
      active_projects: Array.isArray(guidanceRecord.active_projects)
        ? guidanceRecord.active_projects.filter((item): item is string => typeof item === "string")
        : [],
      active_commitments: Array.isArray(guidanceRecord.active_commitments)
        ? guidanceRecord.active_commitments.filter((item): item is string => typeof item === "string")
        : [],
      active_blockers: Array.isArray(guidanceRecord.active_blockers)
        ? guidanceRecord.active_blockers.filter((item): item is string => typeof item === "string")
        : [],
      next_up: Array.isArray(guidanceRecord.next_up)
        ? guidanceRecord.next_up.filter((item): item is string => typeof item === "string")
        : [],
      learning_guidance: typeof guidanceRecord.learning_guidance === "string" ? guidanceRecord.learning_guidance : null,
      recent_execution_summary: typeof guidanceRecord.recent_execution_summary === "string" ? guidanceRecord.recent_execution_summary : null,
    },
    observer: {
      user_state: typeof observerRecord.user_state === "string" ? observerRecord.user_state : null,
      interruption_mode: typeof observerRecord.interruption_mode === "string" ? observerRecord.interruption_mode : null,
      active_window: typeof observerRecord.active_window === "string" ? observerRecord.active_window : null,
      active_project: typeof observerRecord.active_project === "string" ? observerRecord.active_project : null,
      active_goals_summary: typeof observerRecord.active_goals_summary === "string" ? observerRecord.active_goals_summary : null,
      screen_context: typeof observerRecord.screen_context === "string" ? observerRecord.screen_context : null,
      data_quality: typeof observerRecord.data_quality === "string" ? observerRecord.data_quality : null,
      is_working_hours: typeof observerRecord.is_working_hours === "boolean" ? observerRecord.is_working_hours : null,
    },
  };
}

function normalizeGuardianMemoryLiveControl(value: unknown): GuardianMemoryLiveControl | null {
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
      memory_candidate_count: numberValue(summaryRecord.memory_candidate_count),
      provider_count: numberValue(summaryRecord.provider_count),
      quarantined_provider_count: numberValue(summaryRecord.quarantined_provider_count),
      stale_candidate_count: numberValue(summaryRecord.stale_candidate_count),
      rollback_available_count: numberValue(summaryRecord.rollback_available_count),
      delete_export_pending_count: numberValue(summaryRecord.delete_export_pending_count),
      action_receipt_count: numberValue(summaryRecord.action_receipt_count),
      claim_boundary: typeof summaryRecord.claim_boundary === "string" ? summaryRecord.claim_boundary : "bounded_live_controls_not_superiority",
    },
    memory_candidates: Array.isArray(record.memory_candidates)
      ? record.memory_candidates.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const item = entry as Record<string, unknown>;
        const id = typeof item.id === "string" ? item.id : "";
        if (!id) return [];
        return [{
          id,
          kind: typeof item.kind === "string" ? item.kind : "memory",
          status: typeof item.status === "string" ? item.status : "unknown",
          summary: typeof item.summary === "string" ? item.summary : "",
          content: typeof item.content === "string" ? item.content : "",
          confidence: numberValue(item.confidence),
          privacy_boundary: typeof item.privacy_boundary === "string" ? item.privacy_boundary : "operator_visible",
          learning_outcome: typeof item.learning_outcome === "string" ? item.learning_outcome : "unreviewed",
          stale_evidence: Boolean(item.stale_evidence),
          rollback_available: Boolean(item.rollback_available),
          delete_export_state: typeof item.delete_export_state === "string" ? item.delete_export_state : "not_requested",
          recommended_actions: stringList(item.recommended_actions),
        }];
      })
      : [],
    provider_controls: Array.isArray(record.provider_controls)
      ? record.provider_controls.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const item = entry as Record<string, unknown>;
        const name = typeof item.name === "string" ? item.name : "";
        if (!name) return [];
        return [{
          name,
          runtime_state: typeof item.runtime_state === "string" ? item.runtime_state : "unknown",
          control_state: typeof item.control_state === "string" ? item.control_state : "watch",
          retrieval_allowed: Boolean(item.retrieval_allowed),
          writeback_allowed: Boolean(item.writeback_allowed),
          advisory_only: item.advisory_only !== false,
          notes: stringList(item.notes),
          recommended_actions: stringList(item.recommended_actions),
        }];
      })
      : [],
    action_receipts: Array.isArray(record.action_receipts)
      ? record.action_receipts.flatMap((entry) => {
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
        const item = entry as Record<string, unknown>;
        const id = typeof item.id === "string" ? item.id : "";
        if (!id) return [];
        return [{
          id,
          action: typeof item.action === "string" ? item.action : "audit",
          target_kind: typeof item.target_kind === "string" ? item.target_kind : "memory",
          target_id: typeof item.target_id === "string" ? item.target_id : "",
          summary: typeof item.summary === "string" ? item.summary : "",
          outcome: typeof item.outcome === "string" ? item.outcome : "recorded",
          changed_memory: Boolean(item.changed_memory),
          changed_provider_state: Boolean(item.changed_provider_state),
          risk_level: typeof item.risk_level === "string" ? item.risk_level : "low",
          created_at: typeof item.created_at === "string" ? item.created_at : "",
        }];
      })
      : [],
    blocked_claims: stringList(record.blocked_claims),
    policy: record.policy && typeof record.policy === "object" && !Array.isArray(record.policy)
      ? record.policy as Record<string, unknown>
      : {},
  };
}

function normalizeOperatorM8GuardianBrain(value: unknown): OperatorM8GuardianBrain | null {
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
  const normalizeCapability = (entry: unknown) => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return null;
    const capability = entry as Record<string, unknown>;
    return {
      id: typeof capability.id === "string" ? capability.id : "capability",
      label: typeof capability.label === "string" ? capability.label : "Capability",
      lane: typeof capability.lane === "string" ? capability.lane : "unknown",
      risk_level: typeof capability.risk_level === "string" ? capability.risk_level : "unknown",
      requires_approval: Boolean(capability.requires_approval),
      trust_level: typeof capability.trust_level === "string" ? capability.trust_level : undefined,
      channel: typeof capability.channel === "string" ? capability.channel : undefined,
    };
  };
  const normalizeReceipt = (entry: unknown): OperatorM8GuardianBrainReceipt[] => {
    if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
    const receipt = entry as Record<string, unknown>;
    const scenarioId = typeof receipt.scenario_id === "string" ? receipt.scenario_id : "";
    if (!scenarioId) return [];
    const selectedCapability = normalizeCapability(receipt.selected_capability);
    const scores = receipt.scores && typeof receipt.scores === "object" && !Array.isArray(receipt.scores)
      ? receipt.scores as Record<string, unknown>
      : {};
    const correction = receipt.operator_correction && typeof receipt.operator_correction === "object" && !Array.isArray(receipt.operator_correction)
      ? receipt.operator_correction as Record<string, unknown>
      : {};
    return [{
      scenario_id: scenarioId,
      action: typeof receipt.action === "string" ? receipt.action : "unknown",
      reason: typeof receipt.reason === "string" ? receipt.reason : "unknown",
      signal: typeof receipt.signal === "string" ? receipt.signal : "",
      selected_capability: selectedCapability,
      rejected_capabilities: Array.isArray(receipt.rejected_capabilities)
        ? receipt.rejected_capabilities.flatMap((item) => {
          const capability = normalizeCapability(item);
          return capability ? [capability] : [];
        })
        : [],
      inputs: receipt.inputs && typeof receipt.inputs === "object" && !Array.isArray(receipt.inputs)
        ? receipt.inputs as Record<string, unknown>
        : {},
      scores: {
        timing: typeof scores.timing === "string" ? scores.timing : undefined,
        usefulness: typeof scores.usefulness === "string" ? scores.usefulness : undefined,
        false_positive_risk: typeof scores.false_positive_risk === "string" ? scores.false_positive_risk : undefined,
        false_negative_risk: typeof scores.false_negative_risk === "string" ? scores.false_negative_risk : undefined,
        trust_preservation: typeof scores.trust_preservation === "string" ? scores.trust_preservation : undefined,
        recovery: typeof scores.recovery === "string" ? scores.recovery : undefined,
      },
      operator_correction: {
        can_correct_action: Boolean(correction.can_correct_action),
        can_correct_capability: Boolean(correction.can_correct_capability),
        receipt_surface: typeof correction.receipt_surface === "string" ? correction.receipt_surface : "",
      },
      claim_boundary: typeof receipt.claim_boundary === "string"
        ? receipt.claim_boundary
        : "deterministic_guardian_judgment_receipt_not_live_superiority_claim",
    }];
  };
  const decisionReceipts = Array.isArray(record.decision_receipts)
    ? record.decision_receipts.flatMap(normalizeReceipt)
    : [];
  const capabilityChoices = Array.isArray(record.capability_choices)
    ? record.capability_choices.flatMap((entry) => {
      const capability = normalizeCapability(entry);
      return capability ? [capability] : [];
    })
    : [];
  return {
    summary: {
      operator_status: typeof summaryRecord.operator_status === "string" ? summaryRecord.operator_status : "unknown",
      decision_count: numberValue(summaryRecord.decision_count),
      action_count: numberValue(summaryRecord.action_count),
      restraint_count: numberValue(summaryRecord.restraint_count),
      capability_choice_count: numberValue(summaryRecord.capability_choice_count),
      approval_preservation_count: numberValue(summaryRecord.approval_preservation_count),
      score_dimensions: stringList(summaryRecord.score_dimensions),
      guardian_action_posture: typeof summaryRecord.guardian_action_posture === "string" ? summaryRecord.guardian_action_posture : "unknown",
      intent_resolution: typeof summaryRecord.intent_resolution === "string" ? summaryRecord.intent_resolution : "unknown",
      claim_boundary: typeof summaryRecord.claim_boundary === "string"
        ? summaryRecord.claim_boundary
        : "deterministic_guardian_judgment_receipts_not_live_superiority_claim",
      receipt_source: typeof summaryRecord.receipt_source === "string" ? summaryRecord.receipt_source : undefined,
    },
    decision_receipts: decisionReceipts,
    capability_choices: capabilityChoices,
    restraint_receipts: Array.isArray(record.restraint_receipts)
      ? record.restraint_receipts.flatMap(normalizeReceipt)
      : [],
    approval_receipts: Array.isArray(record.approval_receipts)
      ? record.approval_receipts.flatMap(normalizeReceipt)
      : [],
    proof_receipts: stringList(record.proof_receipts),
  };
}

function normalizeExtensionContribution(value: Record<string, unknown>): ExtensionContributionInfo | null {
  if (typeof value.type !== "string" || typeof value.reference !== "string") {
    return null;
  }
  const readString = (field: string) => (typeof value[field] === "string" ? value[field] as string : null);
  const readStringList = (field: string) => (
    Array.isArray(value[field]) ? value[field].filter((entry): entry is string => typeof entry === "string") : []
  );
  return {
    type: value.type,
    reference: value.reference,
    resolved_path: readString("resolved_path"),
    name: readString("name"),
    description: readString("description"),
    status: readString("status"),
    loaded: typeof value.loaded === "boolean" ? value.loaded : true,
    enabled: typeof value.enabled === "boolean" ? value.enabled : null,
    configured: typeof value.configured === "boolean" ? value.configured : null,
    default_enabled: typeof value.default_enabled === "boolean" ? value.default_enabled : null,
    availability: readString("availability"),
    source: readString("source"),
    platform: readString("platform"),
    provider_kind: readString("provider_kind"),
    trigger_type: readString("trigger_type"),
    schedule: readString("schedule"),
    endpoint: readString("endpoint"),
    topic: readString("topic"),
    adapter_kind: readString("adapter_kind"),
    transport: readString("transport"),
    source_type: readString("source_type"),
    runtime_profile: readString("runtime_profile"),
    surface_kind: readString("surface_kind"),
    preferred_panel: readString("preferred_panel"),
    output_surface: readString("output_surface"),
    effective_output_surface: readString("effective_output_surface"),
    health: normalizeContributionHealth(value.health),
    permission_profile: normalizeContributionPermissionProfile(value.permission_profile),
    capability_contract:
      value.capability_contract && typeof value.capability_contract === "object" && !Array.isArray(value.capability_contract)
        ? value.capability_contract as ExtensionCapabilityContract
        : null,
    capability_enforcement:
      value.capability_enforcement && typeof value.capability_enforcement === "object" && !Array.isArray(value.capability_enforcement)
        ? value.capability_enforcement as Record<string, unknown>
        : null,
    config_fields: Array.isArray(value.config_fields)
      ? value.config_fields.flatMap((entry) => (
        entry && typeof entry === "object" && !Array.isArray(entry) ? [entry as Record<string, unknown>] : []
      ))
      : [],
    config_keys: readStringList("config_keys"),
    capabilities: readStringList("capabilities"),
    delivery_modes: readStringList("delivery_modes"),
    requires_network: Boolean(value.requires_network),
    requires_daemon: Boolean(value.requires_daemon),
    approval_behavior: readString("approval_behavior"),
    requires_approval: typeof value.requires_approval === "boolean" ? value.requires_approval : undefined,
  };
}

function normalizeExtensionLifecycle(value: unknown): ExtensionLifecycleInfo | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const rollbackSnapshots = Array.isArray(record.rollback_snapshots)
    ? record.rollback_snapshots.flatMap((entry): ExtensionRollbackSnapshotInfo[] => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return [];
      const snapshot = entry as Record<string, unknown>;
      if (typeof snapshot.id !== "string" || !snapshot.id.trim()) return [];
      return [{
        id: snapshot.id,
        path: typeof snapshot.path === "string" ? snapshot.path : null,
        version: typeof snapshot.version === "string" ? snapshot.version : null,
        digest: typeof snapshot.digest === "string" ? snapshot.digest : null,
        reason: typeof snapshot.reason === "string" ? snapshot.reason : null,
        created_at: typeof snapshot.created_at === "string" ? snapshot.created_at : null,
      }];
    })
    : [];
  const quarantineRecord = (
    record.quarantine && typeof record.quarantine === "object" && !Array.isArray(record.quarantine)
      ? record.quarantine as Record<string, unknown>
      : null
  );
  return {
    rollback_snapshots: rollbackSnapshots,
    quarantine: quarantineRecord
      ? {
        active: typeof quarantineRecord.active === "boolean" ? quarantineRecord.active : false,
        state: typeof quarantineRecord.state === "string" ? quarantineRecord.state : null,
        reason: typeof quarantineRecord.reason === "string" ? quarantineRecord.reason : null,
        updated_at: typeof quarantineRecord.updated_at === "string" ? quarantineRecord.updated_at : null,
      }
      : null,
    last_event: record.last_event && typeof record.last_event === "object" && !Array.isArray(record.last_event)
      ? record.last_event as Record<string, unknown>
      : null,
  };
}

function normalizeExtensionPackage(value: Record<string, unknown>): ExtensionPackageInfo | null {
  if (
    typeof value.id !== "string"
    || typeof value.display_name !== "string"
    || typeof value.kind !== "string"
    || typeof value.trust !== "string"
    || typeof value.source !== "string"
    || typeof value.location !== "string"
    || typeof value.status !== "string"
  ) {
    return null;
  }
  const studioFiles = Array.isArray(value.studio_files)
    ? value.studio_files.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionStudioFile(entry as Record<string, unknown>)].filter(Boolean) as ExtensionStudioFileInfo[]
        : []
    ))
    : [];
  const issues = Array.isArray(value.issues)
    ? value.issues.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionIssue(entry as Record<string, unknown>)].filter(Boolean) as ExtensionIssueInfo[]
        : []
    ))
    : [];
  const loadErrors = Array.isArray(value.load_errors)
    ? value.load_errors.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionLoadError(entry as Record<string, unknown>)].filter(Boolean) as ExtensionLoadErrorInfo[]
        : []
    ))
    : [];
  const toggleTargets = Array.isArray(value.toggle_targets)
    ? value.toggle_targets.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionToggleTarget(entry as Record<string, unknown>)].filter(Boolean) as ExtensionToggleTargetInfo[]
        : []
    ))
    : [];
  const contributions = Array.isArray(value.contributions)
    ? value.contributions.flatMap((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry)
        ? [normalizeExtensionContribution(entry as Record<string, unknown>)].filter(Boolean) as ExtensionContributionInfo[]
        : []
    ))
    : [];
  return {
    id: value.id,
    display_name: value.display_name,
    version: typeof value.version === "string" ? value.version : null,
    version_line: typeof value.version_line === "string" ? value.version_line : null,
    kind: value.kind,
    trust: value.trust,
    source: value.source,
    location: value.location,
    status: value.status,
    summary: typeof value.summary === "string" ? value.summary : null,
    description: typeof value.description === "string" ? value.description : null,
    compatibility: normalizeExtensionCompatibility(value.compatibility),
    publisher:
      value.publisher && typeof value.publisher === "object" && !Array.isArray(value.publisher)
        ? {
          name: String((value.publisher as Record<string, unknown>).name ?? ""),
          homepage:
            typeof (value.publisher as Record<string, unknown>).homepage === "string"
              ? String((value.publisher as Record<string, unknown>).homepage)
              : null,
          support:
            typeof (value.publisher as Record<string, unknown>).support === "string"
              ? String((value.publisher as Record<string, unknown>).support)
              : null,
        }
        : null,
    diagnostics_summary: normalizeExtensionDiagnosticsSummary(value.diagnostics_summary),
    issues,
    load_errors: loadErrors,
    toggle_targets: toggleTargets,
    toggleable_contribution_types: Array.isArray(value.toggleable_contribution_types)
      ? value.toggleable_contribution_types.filter((entry): entry is string => typeof entry === "string")
      : [],
    passive_contribution_types: Array.isArray(value.passive_contribution_types)
      ? value.passive_contribution_types.filter((entry): entry is string => typeof entry === "string")
      : [],
    enable_supported: Boolean(value.enable_supported),
    disable_supported: Boolean(value.disable_supported),
    removable: Boolean(value.removable),
    enabled_scope: typeof value.enabled_scope === "string" ? value.enabled_scope : "none",
    configurable: Boolean(value.configurable),
    metadata_supported: Boolean(value.metadata_supported),
    config_scope: typeof value.config_scope === "string" ? value.config_scope : "none",
    enabled:
      typeof value.enabled === "boolean"
        ? value.enabled
        : value.enabled === null
          ? null
          : undefined,
    config:
      value.config && typeof value.config === "object" && !Array.isArray(value.config)
        ? value.config as Record<string, unknown>
        : {},
    permission_summary: normalizeExtensionPermissionSummary(value.permission_summary),
    approval_profile: normalizeExtensionApprovalProfile(value.approval_profile),
    connector_summary: normalizeExtensionConnectorSummary(value.connector_summary),
    lifecycle: normalizeExtensionLifecycle(value.lifecycle),
    lifecycle_receipt_id: typeof value.lifecycle_receipt_id === "string" ? value.lifecycle_receipt_id : null,
    rollback_receipt_id: typeof value.rollback_receipt_id === "string" ? value.rollback_receipt_id : null,
    rollback_receipt_path: typeof value.rollback_receipt_path === "string" ? value.rollback_receipt_path : null,
    rollback_ready: typeof value.rollback_ready === "boolean" ? value.rollback_ready : undefined,
    review_state: typeof value.review_state === "string" ? value.review_state : null,
    revocation_state: typeof value.revocation_state === "string" ? value.revocation_state : null,
    provenance:
      value.provenance && typeof value.provenance === "object" && !Array.isArray(value.provenance)
        ? value.provenance as Record<string, unknown>
        : null,
    contributions,
    studio_files: studioFiles,
  };
}

function normalizeExtensionPackagesPayload(payload: unknown): ExtensionPackageInfo[] {
  if (
    !payload
    || typeof payload !== "object"
    || !Array.isArray((payload as { extensions?: unknown }).extensions)
  ) {
    return [];
  }
  return ((payload as { extensions?: unknown }).extensions as unknown[]).flatMap((entry) => (
    entry && typeof entry === "object" && !Array.isArray(entry)
      ? [normalizeExtensionPackage(entry as Record<string, unknown>)].filter(Boolean) as ExtensionPackageInfo[]
      : []
  ));
}

function normalizeExtensionLifecycleApprovalDetail(payload: unknown): ExtensionLifecycleApprovalDetail | null {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return null;
  }
  const detail = (payload as { detail?: unknown }).detail;
  if (!detail || typeof detail !== "object" || Array.isArray(detail)) {
    return null;
  }
  const detailRecord = detail as Record<string, unknown>;
  const type = typeof detailRecord.type === "string" ? detailRecord.type : "";
  if (type !== "approval_required") {
    return null;
  }
  const approvalId = typeof detailRecord.approval_id === "string" ? detailRecord.approval_id : "";
  const toolName = typeof detailRecord.tool_name === "string" ? detailRecord.tool_name : "extension_lifecycle";
  const riskLevel = typeof detailRecord.risk_level === "string" ? detailRecord.risk_level : "high";
  const message = typeof detailRecord.message === "string" ? detailRecord.message : "Approval required before retrying the extension action.";
  return {
    type: "approval_required",
    approval_id: approvalId,
    tool_name: toolName,
    risk_level: riskLevel,
    message,
  };
}

function buildExtensionStudioDraft(entity: OperatorEntity): string {
  const filePath = typeof entity.details.file_path === "string" ? entity.details.file_path : "";
  const requiresTools = Array.isArray(entity.details.requires_tools)
    ? entity.details.requires_tools.filter((item): item is string => typeof item === "string")
    : [];
  const missingTools = Array.isArray(entity.details.missing_tools)
    ? entity.details.missing_tools.filter((item): item is string => typeof item === "string")
    : [];
  const missingSkills = Array.isArray(entity.details.missing_skills)
    ? entity.details.missing_skills.filter((item): item is string => typeof item === "string")
    : [];

  if (entity.entityType === "workflow_definition") {
    return [
      filePath
        ? `Open "${filePath}" and update workflow "${entity.name}".`
        : `Update workflow "${entity.name}".`,
      "Validation focus: keep requires.tools aligned with every step tool, preserve input schema clarity, and keep execution boundaries/risk truthful.",
      missingTools.length || missingSkills.length
        ? `Current blockers: ${[
          missingTools.length ? `tools ${missingTools.join(", ")}` : "",
          missingSkills.length ? `skills ${missingSkills.join(", ")}` : "",
        ].filter(Boolean).join(" · ")}.`
        : "Current runtime blockers: none detected from the latest workspace snapshot.",
      "After editing, reload workflows and review diagnostics plus capability preflight before rerunning.",
    ].join("\n");
  }

  if (entity.entityType === "skill") {
    return [
      filePath
        ? `Open "${filePath}" and update skill "${entity.name}".`
        : `Update skill "${entity.name}".`,
      requiresTools.length
        ? `Keep tool assumptions aligned with runtime availability: ${requiresTools.join(", ")}.`
        : "This skill has no declared tool requirements today.",
      "After editing, reload skills and verify the skill remains available in the live capability surface.",
    ].join("\n");
  }

  const url = typeof entity.details.url === "string" ? entity.details.url : "";
  const description = typeof entity.details.description === "string" ? entity.details.description : "";
  return [
    `Review MCP server "${entity.name}" configuration.`,
    url ? `Current URL: ${url}` : "No URL configured.",
    description ? `Description: ${description}` : "No description configured.",
    "Validate auth hints, headers, and connectivity before enabling or rerunning dependent workflows.",
  ].join("\n");
}

function workflowResumeDetails(workflow: WorkflowRunRecord): string[] {
  const details: string[] = [];
  if (workflow.runIdentity) details.push(`run ${shortIdentifier(workflow.runIdentity)}`);
  if (workflow.branchKind) details.push(workflow.branchKind.replace(/_/g, " "));
  if (typeof workflow.branchDepth === "number" && workflow.branchDepth > 0) details.push(`depth ${workflow.branchDepth}`);
  if (workflow.parentRunIdentity) details.push(`parent ${shortIdentifier(workflow.parentRunIdentity)}`);
  if (
    workflow.rootRunIdentity
    && workflow.rootRunIdentity !== workflow.runIdentity
  ) {
    details.push(`root ${shortIdentifier(workflow.rootRunIdentity)}`);
  }
  if (workflow.runFingerprint) details.push(`fingerprint ${shortIdentifier(workflow.runFingerprint)}`);
  if (workflow.resumeCheckpointLabel) details.push(`checkpoint ${workflow.resumeCheckpointLabel}`);
  if (workflow.resumeFromStep) details.push(`resume ${workflow.resumeFromStep}`);
  if (workflow.checkpointContextAvailable === true) details.push("checkpoint state ready");
  if (workflow.checkpointContextAvailable === false && workflow.continuedErrorSteps.length > 0) {
    details.push("checkpoint state missing");
  }
  if (workflow.threadContinueMessage) details.push("thread continue ready");
  if (workflow.approvalRecoveryMessage) details.push("approval recovery ready");
  return details;
}

function workflowUpdatedAtMs(workflow: WorkflowRunRecord): number {
  const timestamp = Date.parse(workflow.updatedAt);
  return Number.isNaN(timestamp) ? 0 : timestamp;
}

function workflowFamilyRootIdentity(workflow: WorkflowRunRecord): string {
  return workflow.rootRunIdentity ?? workflow.runIdentity ?? workflow.id;
}

function compareWorkflowRunsNewestFirst(a: WorkflowRunRecord, b: WorkflowRunRecord): number {
  return workflowUpdatedAtMs(b) - workflowUpdatedAtMs(a);
}

interface WorkflowFamilyArtifactOutput {
  key: string;
  filePath: string;
  createdAt: string;
  sourceWorkflow: WorkflowRunRecord;
  sourceLabel: string;
}

interface WorkflowHistoryArtifactEntry {
  key: string;
  filePath: string;
  createdAt: string;
  sourceWorkflow: WorkflowRunRecord;
  scopeLabel: string;
  summary: string;
}

interface WorkflowCheckpointHistoryEntry {
  key: string;
  createdAt: string;
  stepId: string;
  kind: string;
  actionLabel: string;
  sourceWorkflow: WorkflowRunRecord;
  scopeLabel: string;
  draft: string;
  actionHandle?: Record<string, unknown> | null;
}

interface WorkflowLineageEventEntry {
  key: string;
  createdAt: string;
  sourceWorkflow: WorkflowRunRecord;
  scopeLabel: string;
  timelineEntry: WorkflowTimelineEntry;
  failureStep: WorkflowStepRecord | null;
  checkpointDraft: string | null;
  outputPath: string | null;
}

function workflowCheckpointActions(
  workflow: WorkflowRunRecord,
): Array<{ stepId: string; draft: string; label: string; kind: string; actionHandle?: Record<string, unknown> }> {
  if (!Array.isArray(workflow.checkpointCandidates)) {
    return [];
  }
  return workflow.checkpointCandidates.reduce<Array<{ stepId: string; draft: string; label: string; kind: string; actionHandle?: Record<string, unknown> }>>((actions, candidate) => {
    if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) return actions;
    const record = candidate as Record<string, unknown>;
    const stepId = typeof record.step_id === "string" ? record.step_id : "";
    const draft = typeof record.resume_draft === "string" ? record.resume_draft : "";
    const actionHandle = record.action_handle && typeof record.action_handle === "object" && !Array.isArray(record.action_handle)
      ? record.action_handle as Record<string, unknown>
      : undefined;
    if (!stepId || (!draft && !actionHandle)) return actions;
    const kind = typeof record.kind === "string" ? record.kind : "branch_from_checkpoint";
    actions.push({
      stepId,
      draft,
      kind,
      label: kind === "retry_failed_step" ? `Retry ${stepId}` : `Branch ${stepId}`,
      actionHandle,
    });
    return actions;
  }, []);
}

const RUNBOOK_MACROS_KEY = "seraph_operator_runbook_macros";

function readRunbookMacros(): RunbookInfo[] {
  if (typeof localStorage === "undefined" || typeof localStorage.getItem !== "function") {
    return [];
  }
  try {
    const raw = localStorage.getItem(RUNBOOK_MACROS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((item): item is RunbookInfo => {
      return !!item && typeof item === "object"
        && typeof (item as RunbookInfo).id === "string"
        && typeof (item as RunbookInfo).label === "string"
        && typeof (item as RunbookInfo).command === "string";
    });
  } catch {
    return [];
  }
}

function writeRunbookMacros(items: RunbookInfo[]) {
  if (typeof localStorage === "undefined" || typeof localStorage.setItem !== "function") {
    return;
  }
  try {
    localStorage.setItem(RUNBOOK_MACROS_KEY, JSON.stringify(items));
  } catch {
    // ignore storage failures
  }
}

/**
 * A board evidence run is deliberately kept separate from the generic workflow
 * index.  The bound API returns the small durable-job projection; this adapter
 * gives the existing inspector the fields it can render without importing
 * inputs, private results, or an unscoped workflow record.
 */
const BOARD_BOUND_WORKFLOW = Symbol("seraph.board-bound-workflow");
type BoardBoundWorkflowRun = WorkflowRunRecord & {
  [BOARD_BOUND_WORKFLOW]: true;
};

const BROWSER_RESULT_ARTIFACT_TYPE = "browser_public_task_result" as const;
const BROWSER_RESULT_MAX_BYTES = 64 * 1024;
const BROWSER_RESULT_MAX_EXTRACTS = 8;
const BROWSER_RESULT_MAX_CHECKS = 72;
const BROWSER_RESULT_CHECK_KINDS = new Set([
  "url_host",
  "url_path_prefix",
  "text_contains",
  "text_sha256",
]);
const BROWSER_RESULT_ATTRIBUTES = new Set([
  "href",
  "title",
  "aria-label",
  "alt",
  "datetime",
  "src",
]);

const CALENDAR_RESULT_ARTIFACT_TYPE = "calendar_meeting_prep_result" as const;

interface BoardCalendarResultPreview {
  related_sources?: RelatedSources;
  schema_version: 1;
  capability_id: "calendar.meeting-prep.v1";
  artifact_id: string;
  readback_id: string;
  file_path: string;
  content_sha256: string;
  event_key: string;
  event_revision: string;
  summary: string;
  agenda: string[];
  questions: string[];
  risks: string[];
  preparation_steps: string[];
}

interface BoardBrowserResultExtract {
  action_index: number;
  kind: "extract";
  attribute: string | null;
  selector_digest: string;
  value: string;
}

interface BoardBrowserResultCheck {
  action_index: number | null;
  kind: string;
  selector_digest: string | null;
  expected_digest: string;
  actual_digest: string | null;
  passed: boolean;
}

interface BoardBrowserResultPreview {
  schema_version: 1;
  capability_id: "browser.public-task.v1";
  artifact_id: string;
  readback_id: string;
  content_sha256: string;
  file_path: string;
  extracts: BoardBrowserResultExtract[];
  checks: BoardBrowserResultCheck[];
  request_count: number;
}

type BoardArtifactRecord = ArtifactRecord & {
  partialReceiptBinding?: PartialArtifactInspectionBinding;
  browserResultRequested?: boolean;
  browserResult?: BoardBrowserResultPreview | null;
  calendarResultRequested?: boolean;
  calendarResult?: BoardCalendarResultPreview | null;
};

function isBoardBoundWorkflowRun(workflow: WorkflowRunRecord): workflow is BoardBoundWorkflowRun {
  return (workflow as Partial<BoardBoundWorkflowRun>)[BOARD_BOUND_WORKFLOW] === true;
}

function boardBoundRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown>
    : null;
}

function boardBoundRecords(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value)
    ? value.flatMap((entry) => {
        const record = boardBoundRecord(entry);
        return record ? [record] : [];
      })
    : [];
}

function boardSafeReceiptIdentifier(value: unknown, maxLength = 256): string | null {
  if (typeof value !== "string" || value.length === 0 || value.length > maxLength) return null;
  return /^[A-Za-z0-9:_-]+$/.test(value) ? value : null;
}

function boardSafeReceiptDigest(value: unknown): string | null {
  return typeof value === "string" && /^[a-f0-9]{64}$/i.test(value) ? value.toLowerCase() : null;
}

function boardSafeReceiptPath(value: unknown): string | null {
  if (
    typeof value !== "string"
    || value.length === 0
    || value.length > 512
    || value.startsWith("/")
    || value.includes("\\")
    || value.includes("\u0000")
  ) return null;
  const segments = value.split("/");
  return segments.some((segment) => segment.length === 0 || segment === "." || segment === "..")
    ? null
    : value;
}

function boardSafeReceiptText(value: unknown, maxLength: number): string | null {
  if (typeof value !== "string" || value.length > maxLength) return null;
  return /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value) ? null : value;
}

function boardUtf8ByteLength(value: string): number {
  if (typeof TextEncoder !== "undefined") return new TextEncoder().encode(value).length;
  return value.length;
}

function isBrowserResultReference(reference: WorkBoardReceiptReference): boolean {
  if (reference.artifact_type === BROWSER_RESULT_ARTIFACT_TYPE) return true;
  const path = reference.file_path;
  return typeof path === "string"
    && /^artifacts\/work-board\/browser\/result-[a-f0-9]{32}\.json$/i.test(path);
}

function isCalendarResultReference(reference: WorkBoardReceiptReference): boolean {
  if (reference.artifact_type === CALENDAR_RESULT_ARTIFACT_TYPE) return true;
  const path = reference.file_path;
  return typeof path === "string" && /^artifacts\/work-board\/calendar\/result-[a-f0-9]{32}\.json$/i.test(path);
}

function normalizeBoardCalendarResult(
  value: unknown,
  reference: WorkBoardReceiptReference,
): BoardCalendarResultPreview | null {
  const parsed = validateCalendarResultPreview(value);
  if (!parsed) return null;
  const path = boardSafeReceiptPath(parsed.file_path);
  const digest = boardSafeReceiptDigest(
    typeof parsed.content_sha256 === "string"
      ? parsed.content_sha256.replace(/^sha256:/i, "")
      : parsed.content_sha256,
  );
  if (!path || !digest || !reference.artifact_id || reference.artifact_id !== parsed.artifact_id
    || !reference.readback_id || reference.readback_id !== parsed.readback_id
    || !reference.file_path || reference.file_path !== path
    || !reference.content_sha256 || reference.content_sha256.replace(/^sha256:/i, "").toLowerCase() !== digest) return null;
  return {
    ...parsed,
    file_path: path,
    content_sha256: digest,
  };
}

function normalizeBoardBrowserResult(
  value: unknown,
  reference: WorkBoardReceiptReference,
): BoardBrowserResultPreview | null {
  const record = boardBoundRecord(value);
  if (!record || record.schema_version !== 1 || record.capability_id !== "browser.public-task.v1") return null;
  const artifactId = boardSafeReceiptIdentifier(record.artifact_id);
  const readbackId = boardSafeReceiptIdentifier(record.readback_id);
  const contentSha256 = boardSafeReceiptDigest(record.content_sha256);
  const filePath = boardSafeReceiptPath(record.file_path);
  if (!artifactId || !readbackId || !contentSha256 || !filePath) return null;
  if (
    !reference.artifact_id
    || reference.artifact_id !== artifactId
    || !reference.readback_id
    || reference.readback_id !== readbackId
    || !reference.file_path
    || reference.file_path !== filePath
    || !reference.content_sha256
    || reference.content_sha256.toLowerCase() !== contentSha256
  ) return null;

  const rawExtracts = record.extracts;
  const rawChecks = record.checks;
  if (!Array.isArray(rawExtracts) || rawExtracts.length > BROWSER_RESULT_MAX_EXTRACTS) return null;
  if (!Array.isArray(rawChecks) || rawChecks.length > BROWSER_RESULT_MAX_CHECKS) return null;

  const extracts: BoardBrowserResultExtract[] = [];
  for (const value of rawExtracts) {
    const item = boardBoundRecord(value);
    if (!item) return null;
    const actionIndex = item.action_index;
    const attribute = item.attribute === null ? null : boardSafeReceiptText(item.attribute, 128);
    const selectorDigest = boardSafeReceiptDigest(item.selector_digest);
    const extractValue = boardSafeReceiptText(item.value, BROWSER_RESULT_MAX_BYTES);
    if (
      typeof actionIndex !== "number"
      || !Number.isInteger(actionIndex)
      || actionIndex < 0
      || actionIndex > 7
      || item.kind !== "extract"
      || (item.attribute !== null && attribute === null)
      || (attribute !== null && !BROWSER_RESULT_ATTRIBUTES.has(attribute))
      || !selectorDigest
      || extractValue === null
    ) return null;
    extracts.push({
      action_index: actionIndex,
      kind: "extract",
      attribute,
      selector_digest: selectorDigest,
      value: extractValue,
    });
  }

  const checks: BoardBrowserResultCheck[] = [];
  for (const value of rawChecks) {
    const item = boardBoundRecord(value);
    if (!item) return null;
    const actionIndex = item.action_index === null ? null : item.action_index;
    const kind = boardSafeReceiptText(item.kind, 128);
    const selectorDigest = item.selector_digest === null ? null : boardSafeReceiptDigest(item.selector_digest);
    const expectedDigest = boardSafeReceiptDigest(item.expected_digest);
    const actualDigest = item.actual_digest === null ? null : boardSafeReceiptDigest(item.actual_digest);
    if (
      (actionIndex !== null && (
        typeof actionIndex !== "number"
        || !Number.isInteger(actionIndex)
        || actionIndex < -1
        || actionIndex > 7
      ))
      || !kind
      || !BROWSER_RESULT_CHECK_KINDS.has(kind)
      || (item.selector_digest !== null && !selectorDigest)
      || !expectedDigest
      || (item.actual_digest !== null && !actualDigest)
      || typeof item.passed !== "boolean"
    ) return null;
    checks.push({
      action_index: actionIndex,
      kind,
      selector_digest: selectorDigest,
      expected_digest: expectedDigest,
      actual_digest: actualDigest,
      passed: item.passed,
    });
  }

  const requestCount = record.request_count;
  if (
    typeof requestCount !== "number"
    || !Number.isInteger(requestCount)
    || requestCount < 0
    || requestCount > 32
  ) return null;
  const boundedPayload = JSON.stringify({ extracts, checks });
  if (typeof boundedPayload !== "string" || boardUtf8ByteLength(boundedPayload) > BROWSER_RESULT_MAX_BYTES) return null;

  return {
    schema_version: 1,
    capability_id: "browser.public-task.v1",
    artifact_id: artifactId,
    readback_id: readbackId,
    content_sha256: contentSha256,
    file_path: filePath,
    extracts,
    checks,
    request_count: requestCount,
  };
}

function boardBoundStatus(value: unknown): WorkflowRunRecord["status"] {
  switch (value) {
    case "succeeded":
      return "succeeded";
    case "failed":
      return "failed";
    case "degraded":
      return "degraded";
    case "awaiting_approval":
      return "awaiting_approval";
    case "approved":
      return "approved";
    case "denied":
      return "denied";
    case "blocked":
    case "unknown_external_effect":
    case "cost_liability":
    case "cancelled":
      return "degraded";
    default:
      return "running";
  }
}

function normalizeBoardBoundWorkflowJob(
  value: Record<string, unknown>,
  ownerSessionId: string,
): BoardBoundWorkflowRun | null {
  const jobId = typeof value.job_id === "string" && value.job_id.trim() ? value.job_id.trim() : null;
  if (!jobId || !ownerSessionId) return null;
  const parentJobId = typeof value.parent_job_id === "string" && value.parent_job_id.trim()
    ? value.parent_job_id.trim()
    : null;
  const jobKind = typeof value.job_kind === "string" && value.job_kind.trim()
    ? value.job_kind.trim()
    : "board durable job";
  const startedAt = typeof value.started_at === "string" ? value.started_at : "";
  const updatedAt = typeof value.updated_at === "string" ? value.updated_at : startedAt;
  const artifactReceipts = boardBoundRecords(value.artifacts).filter(
    (receipt) => typeof receipt.artifact_id === "string" && typeof receipt.file_path === "string",
  );
  const effectReceipts = boardBoundRecords(value.effects).map((receipt) => {
    // Never propagate the opaque raw effect handle into inspector state.
    // The API returns only its stable 16-hex digest prefix.
    const safeReceipt = { ...receipt };
    delete safeReceipt.effect_id;
    delete safeReceipt.effect_id_digest;
    const digest = typeof receipt.effect_id_digest === "string"
      && /^[0-9a-f]{16}$/i.test(receipt.effect_id_digest)
      ? receipt.effect_id_digest.toLowerCase()
      : null;
    return digest ? { ...safeReceipt, effect_id_digest: digest } : safeReceipt;
  });
  const normalized = normalizeWorkflowRun({
    id: jobId,
    run_identity: jobId,
    parent_run_identity: parentJobId,
    tool_name: jobKind,
    workflow_name: jobKind,
    session_id: ownerSessionId,
    status: boardBoundStatus(value.status),
    started_at: startedAt,
    updated_at: updatedAt,
    summary: `Durable board job ${jobId}`,
    artifact_paths: artifactReceipts.flatMap((receipt) => (
      typeof receipt.file_path === "string" ? [receipt.file_path] : []
    )),
    artifact_registry: artifactReceipts.map((receipt) => ({
      ...receipt,
      session_id: ownerSessionId,
      run_id: jobId,
    })),
    effect_receipts: effectReceipts,
  });
  return { ...normalized, [BOARD_BOUND_WORKFLOW]: true };
}

function boardBoundJobMatchesReference(
  value: Record<string, unknown>,
  reference: WorkBoardReceiptReference,
): boolean {
  const artifactReceipts = boardBoundRecords(value.artifacts);
  const effectReceipts = boardBoundRecords(value.effects);
  const receipts = [...artifactReceipts, ...effectReceipts];
  const directMatch = receipts.some((receipt) => {
    // A board child readback is a parent effect receipt. Its safe projection
    // intentionally omits artifact/readback IDs, so it must pass the bounded
    // effect fence below rather than matching on a path or digest alone.
    if (receipt.effect_type === "board_child_readback") return false;
    if (reference.artifact_id && receipt.artifact_id !== reference.artifact_id) return false;
    if (
      reference.effect_id_digest
      && String(receipt.effect_id_digest ?? "").toLowerCase() !== reference.effect_id_digest.toLowerCase()
    ) return false;
    if (reference.file_path && receipt.file_path !== reference.file_path) return false;
    if (reference.target_path && receipt.target_path !== reference.target_path) return false;
    if (reference.readback_id && receipt.readback_id !== reference.readback_id) return false;
    if (reference.verification_id && receipt.verification_id !== reference.verification_id) return false;
    if (
      reference.content_sha256
      && String(receipt.content_sha256 ?? "").toLowerCase() !== reference.content_sha256.toLowerCase()
    ) return false;
    if (
      reference.target_digest
      && String(receipt.target_digest ?? "").toLowerCase() !== reference.target_digest.toLowerCase()
    ) return false;
    return Boolean(
      reference.artifact_id
      || reference.effect_id_digest
      || reference.file_path
      || reference.target_path
      || reference.readback_id
      || reference.verification_id,
    );
  });
  if (directMatch) return true;

  const referenceEffectDigest = reference.effect_id_digest?.toLowerCase() ?? "";
  if (!/^[0-9a-f]{16}$/.test(referenceEffectDigest)) return false;
  const expectedContentDigests = [reference.content_sha256, reference.target_digest]
    .filter((digest): digest is string => typeof digest === "string" && /^[a-f0-9]{64}$/i.test(digest))
    .map((digest) => digest.toLowerCase());
  if (expectedContentDigests.length === 0) return false;
  return effectReceipts.some((receipt) => {
    if (receipt.effect_type !== "board_child_readback") return false;
    if (receipt.receipt_kind !== "readback" || receipt.status !== "succeeded") return false;
    if (String(receipt.effect_id_digest ?? "").toLowerCase() !== referenceEffectDigest) return false;
    const receiptContentDigests = [receipt.content_sha256, receipt.target_digest, receipt.readback_digest]
      .filter((digest): digest is string => typeof digest === "string" && /^[a-f0-9]{64}$/i.test(digest))
      .map((digest) => digest.toLowerCase());
    if (!expectedContentDigests.every((digest) => receiptContentDigests.includes(digest))) return false;
    const expectedPaths = [reference.file_path, reference.target_path]
      .filter((path): path is string => typeof path === "string" && path.length > 0);
    const receiptPaths = [receipt.file_path, receipt.target_path]
      .filter((path): path is string => typeof path === "string" && path.length > 0);
    return expectedPaths.every((path) => receiptPaths.includes(path));
  });
}

function collectGoalTitles(goals: GoalInfo[], limit: number): string[] {
  const titles: string[] = [];

  const visit = (items: GoalInfo[]) => {
    for (const item of items) {
      if (titles.length >= limit) return;
      titles.push(item.title);
      if (item.children?.length) visit(item.children);
    }
  };

  visit(goals);
  return titles;
}

/** Select the most actionable goal from the server-owned tree for the cockpit. */
function flattenGoalTree(goals: GoalInfo[]): GoalInfo[] {
  const candidates: GoalInfo[] = [];
  const visit = (items: GoalInfo[]) => {
    items.forEach((item) => {
      candidates.push(item);
      if (item.children?.length) visit(item.children);
    });
  };
  visit(goals);
  return candidates;
}

const CURRENT_GOAL_STATUSES = new Set([
  "active",
  "in_progress",
  "in-progress",
  "running",
  "paused",
  "blocked",
  "awaiting_approval",
  "awaiting-approval",
]);

function activeGoalCandidates(goals: GoalInfo[]): GoalInfo[] {
  return flattenGoalTree(goals).filter((goal) => CURRENT_GOAL_STATUSES.has(goal.status.trim().toLowerCase()));
}

/** Select a goal only when the server tree provides a unique actionable identity. */
function findCurrentGoal(goals: GoalInfo[]): GoalInfo | null {
  const candidates = flattenGoalTree(goals);
  const activeStatuses = new Set([
    "active",
    "in_progress",
    "in-progress",
    "running",
    "paused",
    "blocked",
    "awaiting_approval",
    "awaiting-approval",
  ]);
  const terminalStatuses = new Set([
    "completed",
    "complete",
    "done",
    "retired",
    "archived",
    "cancelled",
    "canceled",
  ]);
  const rank = (goal: GoalInfo) => {
    const status = goal.status.trim().toLowerCase();
    if (activeStatuses.has(status)) return 0;
    if (terminalStatuses.has(status)) return 2;
    return 1;
  };
  const active = candidates.filter((goal) => rank(goal) === 0);
  if (active.length > 1) return null;
  if (active.length === 1) return active[0] ?? null;
  const nonterminal = candidates.filter((goal) => rank(goal) === 1);
  if (nonterminal.length !== 1) return null;
  return [...nonterminal]
    .sort((left, right) => (
      rank(left) - rank(right)
      || left.level.localeCompare(right.level)
      || left.sort_order - right.sort_order
    ))[0] ?? null;
}

function outcomeStateForReceipt(
  receipt: GoalLoopReceipt | null,
  criterionReady: boolean,
  goalStatus?: string | null,
): OutcomeCockpitState {
  if (!receipt) {
    const status = goalStatus?.trim().toLowerCase();
    return status && ["completed", "complete", "done"].includes(status)
      ? "partial_metadata"
      : criterionReady ? "active" : "partial_metadata";
  }
  const execution = receipt.execution_status?.trim().toLowerCase() ?? "unknown";
  const verification = receipt.verification?.trim().toLowerCase() ?? "unknown";
  if (execution === "failed" || verification === "failed") return "failed";
  if (execution === "blocked") return "blocked";
  if (["awaiting_approval", "pending_approval", "approval_required"].includes(execution)) {
    return "awaiting_approval";
  }
  if (["succeeded", "success", "completed", "complete"].includes(execution)) {
    return verification === "passed" && criterionReady ? "recovered" : "partial_metadata";
  }
  return execution === "running" || execution === "pending" ? "active" : "partial_metadata";
}

function buildWorkflowReplayDraft(workflow: WorkflowRunRecord): string {
  if (workflow.retryFromStepDraft) {
    return workflow.retryFromStepDraft;
  }
  if (workflow.replayDraft) {
    return workflow.replayDraft;
  }
  const inputs = workflow.arguments
    ? Object.entries(workflow.arguments).map(([name, value]) => `${name}=${JSON.stringify(value)}`)
    : [];
  const base = inputs.length
    ? `Run workflow "${workflow.workflowName}" with ${inputs.join(", ")}.`
    : `Run workflow "${workflow.workflowName}".`;
  const warnings: string[] = [];
  if (workflow.executionBoundaries?.length) {
    warnings.push(`Execution boundaries: ${workflow.executionBoundaries.join(", ")}.`);
  }
  if (workflow.riskLevel) {
    warnings.push(`Risk level: ${workflow.riskLevel}.`);
  }
  if (workflow.pendingApprovalCount) {
    warnings.push(`This workflow currently has ${workflow.pendingApprovalCount} pending approval(s).`);
  }
  if (workflow.acceptsSecretRefs) {
    warnings.push("This workflow can cross secret-reference injection boundaries.");
  }
  if (workflow.checkpointContextAvailable === false && workflow.continuedErrorSteps.length > 0) {
    warnings.push("Checkpoint state was not persisted for the failed step, so only a full rerun is available.");
  }
  return [base, ...warnings].join("\n");
}

function replayBlockCopy(reason: string | null | undefined): string {
  switch (reason) {
    case "pending_approval":
      return "pending approval";
    case "workflow_unavailable":
      return "workflow unavailable";
    case "workflow_disabled":
      return "workflow disabled";
    case "secret_ref_surface":
      return "secret-ref surface";
    case "secret_bearing_boundary":
      return "secret-bearing boundary";
    case "high_risk_requires_manual_reentry":
      return "high-risk replay";
    default:
      return "manual review required";
  }
}

function activityStatusLabel(value: ActivityLedgerEntry): string {
  return `${value.kind.replace(/_/g, " ")} · ${value.status.replace(/_/g, " ")}`;
}

function activityCategoryLabel(value: ActivityLedgerFilter): string {
  return value === "all" ? "All" : value.replace(/_/g, " ");
}

function _modelLabelForRow(model: string): string {
  return model.replace(/^openrouter\//, "").replace(/^anthropic\//, "").replace(/[_/-]+/g, " ");
}

function formatDuration(valueMs: number | null | undefined): string | null {
  if (typeof valueMs !== "number" || Number.isNaN(valueMs) || valueMs <= 0) return null;
  if (valueMs >= 60_000) return `${(valueMs / 60_000).toFixed(1)}m`;
  if (valueMs >= 1000) return `${(valueMs / 1000).toFixed(1)}s`;
  return `${Math.round(valueMs)}ms`;
}

function activityEmoji(value: ActivityLedgerEntry): string {
  if (value.kind === "llm_call") return "🤖";
  if (value.kind === "workflow_run") return "⚙️";
  if (value.kind === "approval") return "⏳";
  if (value.kind === "extension") return "🧩";
  if (value.kind === "notification" || value.kind === "queued_insight" || value.kind === "intervention") return "📣";
  if (value.kind === "routing") return "🧭";
  if (value.kind === "tool_call" || value.kind === "tool_result" || value.kind === "tool_failed") return "🔧";
  if (value.kind === "agent_run") return "✨";
  if (value.kind === "scheduler_job") return "🗓️";
  if (value.kind === "background_task") {
    const title = value.title.toLowerCase();
    if (title.includes("memory")) return "🧠";
    if (title.includes("skill")) return "📚";
    return "💤";
  }
  if (value.kind === "delivery") return "📨";
  if (value.kind === "integration") return "🔌";
  if (value.status === "failed" || value.status === "timed_out") return "⛔";
  return "•";
}

function activityGroupKey(value: ActivityLedgerEntry): string {
  if (value.group_key) return value.group_key;
  const requestId = typeof value.metadata?.request_id === "string" ? value.metadata.request_id : null;
  if (requestId) return `request:${requestId}`;
  if (value.kind === "workflow_run") return `workflow:${value.id}`;
  if (value.kind === "approval") return `approval:${value.id}`;
  if (value.kind === "notification" || value.kind === "queued_insight" || value.kind === "intervention") {
    return `guardian:${value.id}`;
  }
  return `${value.kind}:${value.thread_id ?? "ambient"}:${value.updated_at}`;
}

function activityLeadPriority(value: ActivityLedgerEntry): number {
  switch (value.kind) {
    case "approval":
      return 0;
    case "workflow_run":
      return 1;
    case "extension":
      return 2;
    case "intervention":
    case "notification":
    case "queued_insight":
      return 3;
    case "agent_run":
      return 4;
    case "llm_call":
      return 5;
    case "routing":
      return 6;
    case "tool_call":
    case "tool_result":
    case "tool_failed":
      return 7;
    default:
      return 8;
  }
}

function chooseActivityLead(items: ActivityLedgerEntry[]): ActivityLedgerEntry {
  return [...items].sort((left, right) => {
    const priorityDelta = activityLeadPriority(left) - activityLeadPriority(right);
    if (priorityDelta !== 0) return priorityDelta;
    return new Date(right.updated_at).getTime() - new Date(left.updated_at).getTime();
  })[0];
}

function activityRowMeta(value: ActivityLedgerEntry): string {
  if (value.kind === "extension") {
    const parts: string[] = [activityStatusLabel(value)];
    if (typeof value.metadata?.action === "string" && value.metadata.action.trim()) {
      parts.push(value.metadata.action.replace(/_/g, " "));
    }
    if (typeof value.metadata?.location === "string" && value.metadata.location.trim()) {
      parts.push(value.metadata.location);
    }
    if (typeof value.metadata?.kind === "string" && value.metadata.kind.trim()) {
      parts.push(value.metadata.kind);
    }
    if (typeof value.metadata?.version === "string" && value.metadata.version.trim()) {
      parts.push(value.metadata.version);
    }
    return parts.join(" · ");
  }
  const parts: string[] = [activityStatusLabel(value)];
  if (value.thread_label) parts.push(value.thread_label);
  if (typeof value.metadata?.capability_family === "string" && value.metadata.capability_family.trim()) {
    parts.push(activitySpendBucketLabel(String(value.metadata.capability_family)));
  }
  if (typeof value.metadata?.runtime_path === "string" && value.metadata.runtime_path.trim()) {
    parts.push(String(value.metadata.runtime_path));
  }
  if (value.model) parts.push(_modelLabelForRow(value.model));
  if (value.provider) parts.push(value.provider);
  const duration = formatDuration(value.duration_ms);
  if (duration) parts.push(duration);
  const usd = formatUsd(value.cost_usd);
  if (usd) parts.push(usd);
  if (typeof value.prompt_tokens === "number" && typeof value.completion_tokens === "number") {
    const total = value.prompt_tokens + value.completion_tokens;
    if (total > 0) parts.push(`${total} tok`);
  }
  return parts.join(" · ");
}

function activityRoutingSummary(value: ActivityLedgerEntry): string {
  if (value.kind !== "routing") return value.summary;
  return [
    `model ${String(value.metadata?.selected_model ?? value.model ?? "unknown")}`,
    typeof value.metadata?.selected_source === "string" ? String(value.metadata.selected_source) : null,
    typeof value.metadata?.reroute_cause === "string" ? String(value.metadata.reroute_cause) : null,
    value.metadata?.max_budget_class ? `budget ${String(value.metadata.max_budget_class)}` : null,
    value.metadata?.required_task_class ? `task ${String(value.metadata.required_task_class)}` : null,
  ].filter(Boolean).join(" · ");
}

function activityLeadDetail(value: ActivityLedgerEntry): string | null {
  if (value.kind === "routing") return activityRoutingSummary(value);
  if (value.kind === "llm_call") {
    return [
      typeof value.metadata?.runtime_path === "string" ? `runtime ${String(value.metadata.runtime_path)}` : null,
      typeof value.metadata?.selected_source === "string" ? `target ${String(value.metadata.selected_source)}` : null,
      typeof value.metadata?.max_budget_class === "string" ? `budget ${String(value.metadata.max_budget_class)}` : null,
      typeof value.metadata?.required_task_class === "string" ? `task ${String(value.metadata.required_task_class)}` : null,
    ].filter(Boolean).join(" · ") || null;
  }
  if (value.kind === "extension" && typeof value.metadata?.error === "string" && value.metadata.error.trim()) {
    return value.metadata.error;
  }
  return null;
}

function activityChildMeta(value: ActivityLedgerEntry): string {
  if (value.kind === "llm_call") {
    const baseMeta = activityRowMeta(value);
    const llmMeta = [
      Array.isArray(value.metadata?.required_policy_intents) && value.metadata.required_policy_intents.length
        ? `intents ${value.metadata.required_policy_intents.join(", ")}`
        : null,
      typeof value.metadata?.max_cost_tier === "string" ? `cost ${String(value.metadata.max_cost_tier)}` : null,
      typeof value.metadata?.max_latency_tier === "string" ? `latency ${String(value.metadata.max_latency_tier)}` : null,
    ].filter(Boolean).join(" · ");
    return [baseMeta, llmMeta].filter(Boolean).join(" · ");
  }
  if (value.kind !== "routing") return activityRowMeta(value);
  return [
    Array.isArray(value.metadata?.required_policy_intents) && value.metadata.required_policy_intents.length
      ? `intents ${value.metadata.required_policy_intents.join(", ")}`
      : null,
    value.metadata?.max_cost_tier ? `cost ${String(value.metadata.max_cost_tier)}` : null,
    value.metadata?.max_latency_tier ? `latency ${String(value.metadata.max_latency_tier)}` : null,
    typeof value.metadata?.rejected_target_count === "number"
      && value.metadata.rejected_target_count > 0
      ? `rejected ${String(value.metadata.rejected_target_count)}`
      : null,
  ].filter(Boolean).join(" · ");
}

function activityLeadMeta(value: ActivityLedgerEntry): string {
  if (value.kind === "routing") return activityChildMeta(value);
  return activityRowMeta(value);
}

function activityInspectorEntity(value: ActivityLedgerEntry): OperatorEntity {
  return {
    entityType: "activity_item",
    name: value.title,
    meta: activityStatusLabel(value),
    summary: value.summary,
    details: {
      category: value.category,
      source: value.source,
      thread: value.thread_label ?? value.thread_id ?? "ambient",
      status: value.status,
      continue_message: value.continue_message ?? "",
      replay_allowed: value.replay_allowed ?? false,
      replay_block_reason: value.replay_block_reason ?? "none",
      model: value.model ?? "n/a",
      provider: value.provider ?? "n/a",
      prompt_tokens: value.prompt_tokens ?? 0,
      completion_tokens: value.completion_tokens ?? 0,
      cost_usd: value.cost_usd ?? 0,
      duration_ms: value.duration_ms ?? 0,
      metadata: value.metadata ?? {},
      recommended_actions: value.recommended_actions ?? [],
    },
  };
}

function workflowStepChildren(value: ActivityLedgerEntry): ActivityLedgerGroupChild[] {
  const stepRecords = Array.isArray(value.metadata?.step_records)
    ? value.metadata.step_records as Array<Record<string, unknown>>
    : [];
  return stepRecords.flatMap((record, index) => {
    const tool = typeof record.tool === "string" ? record.tool : "step";
    const status = typeof record.status === "string" ? record.status : "recorded";
    const duration = typeof record.duration_ms === "number" ? formatDuration(record.duration_ms) : null;
    const summary = typeof record.summary === "string"
      ? record.summary
      : typeof record.result_summary === "string"
        ? record.result_summary
        : typeof record.error_summary === "string"
          ? record.error_summary
          : "No step summary recorded.";
    return [{
      key: `${value.id}:step:${typeof record.id === "string" ? record.id : index}`,
      icon: "🔧",
      label: tool.replace(/_/g, " "),
      summary,
      meta: [status.replace(/_/g, " "), duration].filter(Boolean).join(" · "),
      status,
    }];
  });
}

function activityGroupFooter(items: ActivityLedgerEntry[], lead: ActivityLedgerEntry): string | null {
  const toolCount = items.filter((item) => ["tool_call", "tool_result", "tool_failed"].includes(item.kind)).length;
  const llmCount = items.filter((item) => item.kind === "llm_call").length;
  const approvalCount = items.filter((item) => item.kind === "approval").length;
  const failureCount = items.filter((item) => item.status === "failed" || item.status === "timed_out").length;
  const workflowStepCount = Array.isArray(lead.metadata?.step_records) ? lead.metadata.step_records.length : 0;
  const totalDurationMs = items.reduce((sum, item) => sum + (item.duration_ms ?? 0), 0)
    + (Array.isArray(lead.metadata?.step_records)
      ? (lead.metadata.step_records as Array<Record<string, unknown>>).reduce(
        (sum, record) => sum + (typeof record.duration_ms === "number" ? record.duration_ms : 0),
        0,
      )
      : 0);

  const parts: string[] = [];
  if (workflowStepCount > 0) {
    parts.push(`${workflowStepCount} step${workflowStepCount === 1 ? "" : "s"} recorded`);
  } else if (toolCount > 0) {
    parts.push(`${toolCount} tool${toolCount === 1 ? "" : "s"}`);
  }
  if (llmCount > 0) parts.push(`${llmCount} model call${llmCount === 1 ? "" : "s"}`);
  if (approvalCount > 0) parts.push(`${approvalCount} pending`);
  if (parts.length === 0) return null;
  const duration = formatDuration(totalDurationMs);
  const prefix = failureCount > 0 ? "⛔" : "⚡";
  return `${prefix} ${parts.join(" · ")}${duration ? ` in ${duration} total` : ""}`;
}

function buildActivityLedgerGroups(items: ActivityLedgerEntry[]): ActivityLedgerGroup[] {
  const groups = new Map<string, ActivityLedgerEntry[]>();
  items.forEach((item) => {
    const key = activityGroupKey(item);
    const existing = groups.get(key);
    if (existing) {
      existing.push(item);
    } else {
      groups.set(key, [item]);
    }
  });

  return [...groups.entries()]
    .map(([key, groupItems]) => {
      const lead = chooseActivityLead(groupItems);
      const groupChildren = groupItems
        .filter((item) => item.id !== lead.id)
        .sort((left, right) => new Date(left.created_at).getTime() - new Date(right.created_at).getTime())
        .map((item) => ({
          key: item.id,
          icon: activityEmoji(item),
          label: item.title,
          summary: activityRoutingSummary(item),
          meta: activityChildMeta(item),
          status: item.status,
          item,
        }));
      const stepChildren = lead.kind === "workflow_run" ? workflowStepChildren(lead) : [];
      const children = [...stepChildren, ...groupChildren];
      return {
        key,
        lead,
        icon: activityEmoji(lead),
        title: lead.title,
        summary: lead.summary,
        detail: activityLeadDetail(lead),
        meta: activityLeadMeta(lead),
        footer: activityGroupFooter(groupItems, lead),
        updatedAt: groupItems.reduce(
          (latest, item) => (new Date(item.updated_at).getTime() > new Date(latest).getTime() ? item.updated_at : latest),
          lead.updated_at,
        ),
        children,
      };
    })
    .sort((left, right) => new Date(right.updatedAt).getTime() - new Date(left.updatedAt).getTime());
}

function activityEntryHasRowAction(value: ActivityLedgerEntry): boolean {
  return Boolean(
    value.continue_message
      || (value.replay_draft && value.replay_allowed !== false)
      || (value.recommended_actions && value.recommended_actions.length > 0),
  );
}

function activityGroupActionTarget(group: ActivityLedgerGroup): ActivityLedgerEntry {
  if (activityEntryHasRowAction(group.lead)) return group.lead;
  for (const child of group.children) {
    if (child.item && activityEntryHasRowAction(child.item)) return child.item;
  }
  return group.lead;
}

function deriveActivitySummary(items: ActivityLedgerEntry[]): ActivityLedgerSummary {
  const llmItems = items.filter((item) => item.kind === "llm_call");
  const normalizedBucketKey = (value: unknown, fallback: string) => {
    if (typeof value !== "string") return fallback;
    const normalized = value.trim();
    return normalized || fallback;
  };
  const bucketBy = (field: "runtime_path" | "capability_family", fallback: string) => {
    const buckets = new Map<string, { key: string; calls: number; cost_usd: number; input_tokens: number; output_tokens: number }>();
    llmItems.forEach((item) => {
      const key = normalizedBucketKey(item.metadata?.[field], fallback);
      const current = buckets.get(key) ?? { key, calls: 0, cost_usd: 0, input_tokens: 0, output_tokens: 0 };
      current.calls += 1;
      current.cost_usd += item.cost_usd ?? 0;
      current.input_tokens += item.prompt_tokens ?? 0;
      current.output_tokens += item.completion_tokens ?? 0;
      buckets.set(key, current);
    });
    return Array.from(buckets.values()).sort((left, right) => right.cost_usd - left.cost_usd || right.calls - left.calls);
  };
  return {
    window_hours: 24,
    started_at: new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString(),
    total_items: items.length,
    visible_items: items.length,
    is_partial: false,
    partial_sources: [],
    pending_approvals: items.filter((item) => item.kind === "approval").length,
    failure_count: items.filter((item) => ["failed", "timed_out"].includes(item.status)).length,
    llm_call_count: llmItems.length,
    llm_cost_usd: llmItems.reduce((sum, item) => sum + (item.cost_usd ?? 0), 0),
    input_tokens: llmItems.reduce((sum, item) => sum + (item.prompt_tokens ?? 0), 0),
    output_tokens: llmItems.reduce((sum, item) => sum + (item.completion_tokens ?? 0), 0),
    user_triggered_llm_calls: llmItems.filter((item) => ["rest_chat", "websocket_chat"].includes(item.source)).length,
    autonomous_llm_calls: llmItems.filter((item) => !["rest_chat", "websocket_chat"].includes(item.source)).length,
    llm_cost_by_runtime_path: bucketBy("runtime_path", "unattributed"),
    llm_cost_by_capability_family: bucketBy("capability_family", "unattributed"),
    categories: {
      llm: items.filter((item) => item.category === "llm").length,
      workflow: items.filter((item) => item.category === "workflow").length,
      approval: items.filter((item) => item.category === "approval").length,
      guardian: items.filter((item) => item.category === "guardian").length,
      agent: items.filter((item) => item.category === "agent").length,
      system: items.filter((item) => item.category === "system").length,
    },
  };
}

function normalizeActivityLedgerEntry(raw: Record<string, unknown>): ActivityLedgerEntry {
  const kind = typeof raw.kind === "string" ? raw.kind : "system";
  const category = (typeof raw.category === "string" ? raw.category : (
    kind === "llm_call" || kind === "routing"
      ? "llm"
      : kind === "workflow_run"
        ? "workflow"
        : kind === "approval"
          ? "approval"
          : ["notification", "queued_insight", "intervention"].includes(kind)
            ? "guardian"
            : ["agent_run", "tool_call", "tool_result", "tool_failed"].includes(kind)
              ? "agent"
              : "system"
  )) as ActivityLedgerCategory;

  return {
    id: typeof raw.id === "string" ? raw.id : crypto.randomUUID(),
    kind,
    category,
    group_key: typeof raw.group_key === "string" ? raw.group_key : null,
    title: typeof raw.title === "string" ? raw.title : kind.replace(/_/g, " "),
    summary: typeof raw.summary === "string" ? raw.summary : "",
    status: typeof raw.status === "string" ? raw.status : "unknown",
    created_at: typeof raw.created_at === "string" ? raw.created_at : new Date().toISOString(),
    updated_at: typeof raw.updated_at === "string" ? raw.updated_at : (typeof raw.created_at === "string" ? raw.created_at : new Date().toISOString()),
    thread_id: typeof raw.thread_id === "string" ? raw.thread_id : null,
    thread_label: typeof raw.thread_label === "string" ? raw.thread_label : null,
    continue_message: typeof raw.continue_message === "string" ? raw.continue_message : null,
    replay_draft: typeof raw.replay_draft === "string" ? raw.replay_draft : null,
    replay_allowed: typeof raw.replay_allowed === "boolean" ? raw.replay_allowed : false,
    replay_block_reason: typeof raw.replay_block_reason === "string" ? raw.replay_block_reason : null,
    recommended_actions: readActionList(raw.recommended_actions),
    source: typeof raw.source === "string" ? raw.source : "activity",
    model: typeof raw.model === "string" ? raw.model : null,
    provider: typeof raw.provider === "string" ? raw.provider : null,
    prompt_tokens: typeof raw.prompt_tokens === "number" ? raw.prompt_tokens : null,
    completion_tokens: typeof raw.completion_tokens === "number" ? raw.completion_tokens : null,
    cost_usd: typeof raw.cost_usd === "number" ? raw.cost_usd : null,
    duration_ms: typeof raw.duration_ms === "number" ? raw.duration_ms : null,
    metadata: (raw.metadata && typeof raw.metadata === "object" && !Array.isArray(raw.metadata))
      ? raw.metadata as Record<string, unknown>
      : {},
  };
}

function supportsArtifactRoundtrip(workflow: WorkflowInfo): boolean {
  return workflowArtifactInputs(workflow).length > 0;
}

/** One page of pending approvals; a full page means there may be more (#1172). */
const PENDING_APPROVALS_PAGE = 8;

function pendingApprovalCountLabel(count: number): string {
  return count >= PENDING_APPROVALS_PAGE ? `${PENDING_APPROVALS_PAGE}+` : String(count);
}

const COCKPIT_SECTION_LABELS = Object.fromEntries(
  COCKPIT_SECTIONS.map((section) => [section.id, section.label]),
) as Record<CockpitSection, string>;

const COCKPIT_WINDOW_HINTS = {
  sessions: "Thread control, saved conversations, and continuity markers for the active thread.",
  goals: "Keep current priorities visible here; Seraph tracks them as structured goals for planning and review.",
  outputs: "Recent workspace artifacts produced in the current audit window.",
  approvals: "Pending approvals block workflow and tool execution until you inspect or approve them.",
  guardianState: "The live synthesis Seraph is using for timing, confidence, and next actions.",
  operatorTimeline: "Browse what Seraph did, why it did it, and what spent budget across user, guardian, workflow, and system activity.",
  interventions: "Recent proactive nudges, delivery outcomes, and feedback signal.",
  workflowTimeline: "Inspect runs, branch from failures, and resume repaired steps.",
  workBoard: "Start a task, check what was done, and sort out anything stuck.",
  audit: "Durable tool, memory, workflow, and integration events for the current window.",
  trace: "In-flight routing, tool, and error activity while work is happening.",
  inspector: "Pick a run, approval or event to see its details and what you can do next.",
  presence: "Live guardian state mirror.",
  conversation: "Latest replies, pending drafts, and quick thread context for the current session.",
  desktopShell: "Native continuity, queued notifications, and browser-closed follow-up state.",
  operatorTerminal: "Run packs, workflows, macros, and repair actions from one dense control surface.",
} as const;

const ACTIVITY_LEDGER_FILTERS: ActivityLedgerFilter[] = [
  "all",
  "llm",
  "workflow",
  "approval",
  "guardian",
  "agent",
  "system",
];

/**
 * Section mode (#1172) lays existing panes out in the canvas flow. Docked
 * windows render without the floating geometry and drag/resize handles so
 * section scrolling can never rewrite the saved Workspace windows layout.
 */
const WorkspaceDockedContext = createContext(false);

function CockpitWorkspaceWindow({
  panelId,
  title,
  meta,
  hint,
  showHint,
  minWidth,
  minHeight,
  onClose,
  children,
}: {
  panelId: CockpitPaneId;
  title: string;
  meta: string;
  hint?: string | null;
  showHint?: boolean;
  minWidth?: number;
  minHeight?: number;
  onClose?: () => void;
  children: ReactNode | ((state: { isFront: boolean }) => ReactNode);
}) {
  const resolvedMinWidth = PANEL_MIN_SIZES[panelId]?.width ?? minWidth ?? 240;
  const resolvedMinHeight = PANEL_MIN_SIZES[panelId]?.height ?? minHeight ?? 160;
  const { panelRef, dragHandleProps, resizeHandleProps, style, isFront, bringToFront } = useDragResize(panelId, {
    minWidth: resolvedMinWidth,
    minHeight: resolvedMinHeight,
  });
  const docked = useContext(WorkspaceDockedContext);

  return (
    <section
      ref={docked ? undefined : panelRef}
      className={`cockpit-window ${isFront && !docked ? "cockpit-window--active" : ""}`}
      style={docked ? undefined : style}
      onPointerDown={docked ? undefined : bringToFront}
    >
      {docked ? null : <ResizeHandles resizeHandleProps={resizeHandleProps} />}
      <div className="cockpit-window-header" {...(docked ? {} : dragHandleProps)}>
        <div className="cockpit-window-header-main">
          <div className="cockpit-window-title">{title}</div>
          <div className="cockpit-window-meta">{meta}</div>
        </div>
        <div className="cockpit-window-controls">
          {onClose ? (
            <button
              type="button"
              className="cockpit-window-control cockpit-window-control--close"
              title={`Hide ${title}`}
              aria-label={`Hide ${title}`}
              onPointerDown={(event) => event.stopPropagation()}
              onClick={(event) => {
                event.stopPropagation();
                onClose();
              }}
            >
              x
            </button>
          ) : null}
        </div>
      </div>
      {showHint && hint ? <div className="cockpit-window-hint">{hint}</div> : null}
      <div className="cockpit-window-body">
        {typeof children === "function" ? children({ isFront }) : children}
      </div>
    </section>
  );
}

function normalizeBrowserProviders(payload: unknown): BrowserProviderControlInfo[] {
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

function normalizeBrowserSessions(payload: unknown): BrowserSessionControlInfo[] {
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

function normalizeBrowserJournal(payload: unknown): BrowserSessionJournalEntry[] {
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

function loadStoredRuntimeReceipt(): RuntimeReceipt | null {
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

export type CockpitFetchResult = { ok: boolean; payload: unknown | null; status?: number };
/** Why the backend uses the strictest modes, or null. With no answer at all, what was known stays. */
function strictReasonOf(current: string | null, results: CockpitFetchResult[]): string | null {
  const answers = results.filter((result) => result.ok);
  if (answers.length === 0) return current;
  return answers.map((result) => (result.payload as { reason?: string } | null)?.reason).find(Boolean) ?? null;
}
type CockpitRefreshRequest = {
  isCancelled: () => boolean;
  promise: Promise<void>;
  resolve: () => void;
};
type OperatorAuthState = {
  status: "loading" | "authenticated" | "unauthorized" | "degraded";
  principalId: string | null;
  sessionId: string | null;
  expiresAt: string | null;
};
type GitHubConnectionState = {
  id?: string | null;
  repository?: string | null;
  revision?: number | null;
  mode?: "disabled" | "active" | "reconcile_only" | string | null;
  credential_configured?: boolean;
  active_fence?: number;
  active_job_id?: string | null;
};
export type DeepPaneLoadState = "idle" | "loading" | "loaded" | "stale" | "failed";
export type DeepPaneKey =
  | "presence"
  | "activity"
  | "workflows"
  | "control_plane"
  | "workflow_orchestration"
  | "background"
  | "m5"
  | "m6"
  | "m7"
  | "guardian_memory"
  | "benchmark"
  | "m8";

type CockpitGitHubFollowthrough = GitHubFollowthroughSummary & {
  jobId?: string | null;
  approvalId?: string | null;
};

function githubFollowthroughUiState(status: unknown): OutcomeCockpitState {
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

function normalizeGitHubFollowthrough(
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

export function CockpitView({ onSend, onSkipOnboarding }: CockpitViewProps) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const [composer, setComposer] = useState("");
  const [runtimeReceipt, setRuntimeReceipt] = useState<RuntimeReceipt | null>(() => loadStoredRuntimeReceipt());
  const [runtimeOwners, setRuntimeOwners] = useState<{ guardian: GuardianRuntimeStatus | null; domains: RuntimeDomainStatus[];
    lifecycle: LifecycleRuntimeStatus[] }>({ guardian: null, domains: [], lifecycle: [] });
  const [observerState, setObserverState] = useState<ObserverState | null>(null);
  const [auditEvents, setAuditEvents] = useState<CockpitAuditEvent[]>([]);
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);
  const [approvalLoadState, setApprovalLoadState] = useState<ApprovalLoadState>("loading");
  const [exactApprovalLoadState, setExactApprovalLoadState] = useState<ExactApprovalLoadState>("idle");
  const [operatorAuth, setOperatorAuth] = useState<OperatorAuthState>({
    status: "loading",
    principalId: null,
    sessionId: null,
    expiresAt: null,
  });
  const [githubConnection, setGithubConnection] = useState<GitHubConnectionState | null>(null);
  const [githubConnectionLoaded, setGithubConnectionLoaded] = useState(false);
  const [githubFollowthrough, setGithubFollowthrough] = useState<CockpitGitHubFollowthrough | null>(null);
  const capacityScope = `${operatorAuth.principalId}:${operatorAuth.sessionId}:${githubFollowthrough?.jobId}`;
  const capacityGeneration = useRef({ scope: capacityScope, revision: 0 });
  if (capacityGeneration.current.scope !== capacityScope) capacityGeneration.current = { scope: capacityScope, revision: capacityGeneration.current.revision + 1 };
  const [capacityInspection, setCapacityInspection] = useState<{ scope: string; result: GitHubCapacityCloseInspection } | null>(null);
  const [feedbackState, setFeedbackState] = useState<Record<string, string>>({});
  const [approvalState, setApprovalState] = useState<Record<string, string>>({});
  const [selectedInspector, setSelectedInspector] = useState<InspectorSelection | null>(null);
  const [libraryInspectorOpen, setLibraryInspectorOpen] = useState(false);
  const [guardianSelection, setGuardianSelection] = useState<{ ownerKey: string | null; item: GuardianInboxItem } | null>(null);
  const guardianInboxRef = useRef<GuardianInboxPanelHandle | null>(null);
  const [focusTaskId, setFocusTaskId] = useState<string | null>(null);
  const [channelOutputHandle, setChannelOutputHandle] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get("channel_output"));
  const channelOutputInspectionRef = useRef<{ generation: number; taskId: string } | null>(null);
  const [channelReviewHandle, setChannelReviewHandle] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get("channel_review"));
  const channelReviewTaskRef = useRef<string | null>(null);
  const [discardChannelReviewTaskId, setDiscardChannelReviewTaskId] = useState<string | null>(null);
  useEffect(() => {
    const refreshHandle = () => {
      const query = new URLSearchParams(window.location.search);
      setChannelOutputHandle(query.get("channel_output"));
      setChannelReviewHandle(query.get("channel_review"));
    };
    window.addEventListener("popstate", refreshHandle);
    return () => window.removeEventListener("popstate", refreshHandle);
  }, []);
  const attentionAuth = useOptionalOperatorAuth();
  const attentionSession = attentionAuth?.session;
  const attentionOwner = attentionSession && Date.parse(attentionSession.absolute_expires_at) > Date.now() && Date.parse(attentionSession.idle_expires_at) > Date.now()
    ? { principalId: attentionSession.principal_id, sessionId: attentionSession.session_id }
    : operatorAuth.status === "authenticated" && !attentionAuth && operatorAuth.principalId && operatorAuth.sessionId && operatorAuth.expiresAt && Date.parse(operatorAuth.expiresAt) > Date.now()
      ? { principalId: operatorAuth.principalId, sessionId: operatorAuth.sessionId } : null;
  const attentionNavigation = useAttentionNavigation(attentionOwner);
  const attentionOwnerKey = attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : null;
  const [homeInspection, setHomeInspection] = useState<{ ownerKey: string; target: HomeTarget; focusId: string | null } | null>(null);
  const currentHomeInspection = homeInspection?.ownerKey === attentionOwnerKey ? homeInspection : null;
  const selectedGuardianCandidate = guardianSelection?.ownerKey === attentionOwnerKey ? guardianSelection.item : null;
  const setSelectedGuardianCandidate = useCallback((item: GuardianInboxItem | null) => {
    setGuardianSelection(item ? { ownerKey: attentionOwnerKey, item } : null);
  }, [attentionOwnerKey]);
  const refreshSelectedGuardianCandidate = useCallback((itemId: string, item: GuardianInboxItem | null) => {
    setGuardianSelection((current) => current?.ownerKey === attentionOwnerKey && current.item.id === itemId
      ? item ? { ownerKey: attentionOwnerKey, item } : null
      : current);
  }, [attentionOwnerKey]);
  const [selectedProcedureSourceTask, setSelectedProcedureSourceTask] = useState<WorkBoardTask | null>(null);
  const [daemonPresence, setDaemonPresence] = useState<DaemonPresenceState | null>(null);
  const [desktopNotifications, setDesktopNotifications] = useState<ObserverContinuitySnapshot["notifications"]>([]);
  const [queuedInsights, setQueuedInsights] = useState<ObserverContinuitySnapshot["queued_insights"]>([]);
  const [queuedBundleCount, setQueuedBundleCount] = useState(0);
  const [recentInterventions, setRecentInterventions] = useState<GuardianContinuityIntervention[]>([]);
  const [desktopRouteStatuses, setDesktopRouteStatuses] = useState<ObserverReachRouteStatus[]>([]);
  const [continuityImportedReach, setContinuityImportedReach] = useState<ObserverImportedReachSnapshot | null>(null);
  const [continuitySourceAdapters, setContinuitySourceAdapters] = useState<ObserverSourceAdapterSnapshot | null>(null);
  const [continuityPresenceSurfaces, setContinuityPresenceSurfaces] = useState<ObserverPresenceSurfaceSnapshot | null>(null);
  const [continuitySummary, setContinuitySummary] = useState<ObserverContinuitySummary | null>(null);
  const [continuityHasConfirmedPayload, setContinuityHasConfirmedPayload] = useState(false);
  const [continuityThreads, setContinuityThreads] = useState<ObserverContinuityThread[]>([]);
  const [continuityRecoveryActions, setContinuityRecoveryActions] = useState<ObserverContinuityRecoveryAction[]>([]);
  const [workflows, setWorkflows] = useState<WorkflowInfo[]>([]);
  const [workflowRuns, setWorkflowRuns] = useState<WorkflowRunRecord[]>([]);
  const [artifactLineageRuns, setArtifactLineageRuns] = useState<WorkflowRunRecord[]>([]);
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [mcpServers, setMcpServers] = useState<McpServerInfo[]>([]);
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [starterPacks, setStarterPacks] = useState<StarterPackInfo[]>([]);
  const [catalogItems, setCatalogItems] = useState<CatalogItemInfo[]>([]);
  const [capabilityRecommendations, setCapabilityRecommendations] = useState<CapabilityRecommendation[]>([]);
  const [runbooks, setRunbooks] = useState<RunbookInfo[]>([]);
  const [marketplaceFlows, setMarketplaceFlows] = useState<MarketplaceFlowInfo[]>([]);
  const [extensionPackages, setExtensionPackages] = useState<ExtensionPackageInfo[]>([]);
  const [capabilityPackReadback, setCapabilityPackReadback] = useState<CapabilityPackReadback | null>(null);
  const [capabilityPackReadbackError, setCapabilityPackReadbackError] = useState<string | null>(null);
  const [savedRunbooks, setSavedRunbooks] = useState<RunbookInfo[]>(() => readRunbookMacros());
  const [activityLedger, setActivityLedger] = useState<ActivityLedgerEntry[]>([]);
  const [activitySummary, setActivitySummary] = useState<ActivityLedgerSummary | null>(null);
  const operatorSurfaceState = useOperatorSurfaceState();
  const [operatorBenchmarkProof, setOperatorBenchmarkProof] = useState<OperatorBenchmarkProof | null>(null);
  const [operatorGuardianState, setOperatorGuardianState] = useState<OperatorGuardianState | null>(null);
  const [guardianMemoryLiveControl, setGuardianMemoryLiveControl] = useState<GuardianMemoryLiveControl | null>(null);
  const [operatorM8GuardianBrain, setOperatorM8GuardianBrain] = useState<OperatorM8GuardianBrain | null>(null);
  const [browserProviders, setBrowserProviders] = useState<BrowserProviderControlInfo[]>([]);
  const [browserSessions, setBrowserSessions] = useState<BrowserSessionControlInfo[]>([]);
  const [browserJournal, setBrowserJournal] = useState<BrowserSessionJournalEntry[]>([]);
  const [activityFilter, setActivityFilter] = useState<ActivityLedgerFilter>("all");
  const activityLedgerScopeRef = useRef<string>("");
  const cockpitRefreshInFlightRef = useRef(false);
  const cockpitRefreshCurrentRef = useRef<CockpitRefreshRequest | null>(null);
  const cockpitRefreshPendingRef = useRef<CockpitRefreshRequest | null>(null);
  const exactApprovalRequestRef = useRef(0);
  const exactApprovalOwnerKeyRef = useRef<string | null>(null);
  const cockpitMountedRef = useRef(false);
  useEffect(() => {
    // StrictMode runs effect cleanup/setup during its development probe. Reset
    // the flag in setup so a probe cleanup cannot suppress the real mount.
    cockpitMountedRef.current = true;
    return () => {
      cockpitMountedRef.current = false;
    };
  }, []);
  const goalLoopRequestKeyRef = useRef<string | null>(null);
  const workBoardInspectionGenerationRef = useRef(0);
  const partialReceiptElement = useRef<HTMLDivElement | null>(null);
  const partialPresentation = useRef<{ binding: PartialArtifactInspectionBinding; current: () => boolean; resolve: (value: PartialArtifactInspectionReceipt | null) => void } | null>(null);
  const currentPartialOwner = useRef(operatorAuth);
  currentPartialOwner.current = operatorAuth;
  useEffect(() => () => {
    workBoardInspectionGenerationRef.current += 1;
    partialPresentation.current?.resolve(null); partialPresentation.current = null;
  }, []);
  const [toolPolicyMode, setToolPolicyMode] = useState<ToolPolicyMode | "unknown">("unknown");
  const [mcpPolicyMode, setMcpPolicyMode] = useState<McpPolicyMode | "unknown">("unknown");
  const [approvalMode, setApprovalMode] = useState<ApprovalMode | "unknown">("unknown");
  const [strictModesReason, setStrictModesReason] = useState<string | null>(null);
  const [operatorStatus, setOperatorStatus] = useState<string | null>(null);
  const [workBoardEvidenceStatus, setWorkBoardEvidenceStatus] = useState<string | null>(null);
  const [onboardingActionStatus, setOnboardingActionStatus] = useState<string | null>(null);
  // The onboarding notice is a slim, dismissible dock banner (#1172); Skip
  // onboarding stays reachable from the More menu while onboarding is active.
  const [onboardingNoticeDismissed, setOnboardingNoticeDismissed] = useState(false);
  const [deepPaneLoadState, setDeepPaneLoadState] = useState<Record<DeepPaneKey, DeepPaneLoadState>>({
    presence: "idle",
    activity: "idle",
    workflows: "idle",
    control_plane: "idle",
    workflow_orchestration: "idle",
    background: "idle",
    m5: "idle",
    m6: "idle",
    m7: "idle",
    guardian_memory: "idle",
    benchmark: "idle",
    m8: "idle",
  });
  const [doctorPlans, setDoctorPlans] = useState<DoctorPlanRecord[]>([]);
  const [studioOpen, setStudioOpen] = useState(false);
  const [studioSelectedId, setStudioSelectedId] = useState<string | null>(null);
  const [studioDraft, setStudioDraft] = useState("");
  const [studioStatus, setStudioStatus] = useState<string | null>(null);
  const [studioPackageStatus, setStudioPackageStatus] = useState<string | null>(null);
  const [studioPackagePreview, setStudioPackagePreview] = useState<ExtensionPathPreview | null>(null);
  const [studioBusy, setStudioBusy] = useState<string | null>(null);
  const [studioPreflight, setStudioPreflight] = useState<CapabilityPreflightResponse | null>(null);
  const [studioWorkflowDiagnostics, setStudioWorkflowDiagnostics] = useState<WorkflowDiagnosticsPayload | null>(null);
  const [studioDraftValidation, setStudioDraftValidation] = useState<Record<string, unknown> | null>(null);
  const [studioMcpTestResult, setStudioMcpTestResult] = useState<Record<string, unknown> | null>(null);
  const [studioMcpUrl, setStudioMcpUrl] = useState("");
  const [studioMcpDescription, setStudioMcpDescription] = useState("");
  const [studioExtensionPath, setStudioExtensionPath] = useState("");
  const [studioScaffoldName, setStudioScaffoldName] = useState("");
  const [studioScaffoldDisplayName, setStudioScaffoldDisplayName] = useState("");
  const [studioExtensionConfigDraft, setStudioExtensionConfigDraft] = useState("{}");
  const [studioExtensionConfigDirty, setStudioExtensionConfigDirty] = useState(false);
  const [pendingLifecycleApprovalId, setPendingLifecycleApprovalId] = useState<string | null>(null);
  const studioExtensionConfigSelectionRef = useRef<string | null>(null);
  const studioSelectionRef = useRef<string | null>(null);
  const studioLoadRequestRef = useRef(0);
  const studioValidationRequestRef = useRef(0);
  const studioSaveRequestRef = useRef(0);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [paletteQuery, setPaletteQuery] = useState("");
  const [windowsMenuOpen, setWindowsMenuOpen] = useState(false);
  // The section view is intentionally quiet. The existing draggable windows
  // remain available through the explicit Windows control for operators who
  // need the full diagnostic workspace.
  const [advancedWorkspaceOpen, setAdvancedWorkspaceOpen] = useState(false);
  const [libraryCapabilitiesOpen, setLibraryCapabilitiesOpen] = useState(false);
  const windowsMenuRef = useRef<HTMLDivElement | null>(null);
  const activeLayoutId = useCockpitLayoutStore((s) => s.activeLayoutId);
  const activeSection = useCockpitLayoutStore((s) => s.activeSection);
  const paneVisibility = useCockpitLayoutStore((s) => s.paneVisibility);
  const savedPaneVisibility = useCockpitLayoutStore((s) => s.savedPaneVisibility);
  const setLayout = useCockpitLayoutStore((s) => s.setLayout);
  const setPaneVisible = useCockpitLayoutStore((s) => s.setPaneVisible);
  const togglePaneVisible = useCockpitLayoutStore((s) => s.togglePaneVisible);
  const savePaneVisibility = useCockpitLayoutStore((s) => s.savePaneVisibility);
  const showAllPanes = useCockpitLayoutStore((s) => s.showAllPanes);
  const hideNonCorePanes = useCockpitLayoutStore((s) => s.hideNonCorePanes);
  const applyCockpitLayout = usePanelLayoutStore((s) => s.applyCockpitLayout);
  const saveCockpitLayout = usePanelLayoutStore((s) => s.saveCockpitLayout);
  const resetCockpitLayout = usePanelLayoutStore((s) => s.resetCockpitLayout);
  const bringToFront = usePanelLayoutStore((s) => s.bringToFront);
  const syncCockpitPaneStack = usePanelLayoutStore((s) => s.syncCockpitPaneStack);
  const setActiveSection = useCockpitLayoutStore((s) => s.setActiveSection);
  const chatDockOpen = useCockpitLayoutStore((s) => s.chatDockOpen);
  const setChatDockOpen = useCockpitLayoutStore((s) => s.setChatDockOpen);
  const setGoalsInlineHost = useGoalsInlineHost((s) => s.setHost);

  const legacyWorkspaceVisible = advancedWorkspaceOpen
    || activeSection === "work"
    || activeSection === "connections"
    || (activeSection === "library" && (libraryInspectorOpen || libraryCapabilitiesOpen));

  const messages = useChatStore((s) => s.messages);
  const sessions = useChatStore((s) => s.sessions);
  const sessionId = useChatStore((s) => s.sessionId);
  const sessionContinuity = useChatStore((s) => s.sessionContinuity);
  const connectionStatus = useChatStore((s) => s.connectionStatus);
  const isAgentBusy = useChatStore((s) => s.isAgentBusy);
  const ambientState = useChatStore((s) => s.ambientState);
  const cockpitHintsEnabled = useChatStore((s) => s.cockpitHintsEnabled);
  const agentVisual = useChatStore((s) => s.agentVisual);
  const onboardingCompleted = useChatStore((s) => s.onboardingCompleted);
  const restoreLastSession = useChatStore((s) => s.restoreLastSession);
  const switchSession = useChatStore((s) => s.switchSession);
  const newSession = useChatStore((s) => s.newSession);
  const clearSessionContinuity = useChatStore((s) => s.clearSessionContinuity);
  const setQuestPanelOpen = useChatStore((s) => s.setQuestPanelOpen);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);

  const handleSkipOnboarding = useCallback(async () => {
    if (!onSkipOnboarding) return;
    setOnboardingActionStatus("Skipping onboarding…");
    try {
      const result = await onSkipOnboarding();
      setOnboardingActionStatus(result === false ? "Could not skip onboarding. Retry when the backend is connected." : "Onboarding skipped.");
    } catch {
      setOnboardingActionStatus("Could not skip onboarding. Retry when the backend is connected.");
    }
  }, [onSkipOnboarding]);

  const dashboard = useQuestStore((s) => s.dashboard);
  const goalTree = useQuestStore((s) => s.goalTree);
  const loadingGoals = useQuestStore((s) => s.loading);
  const goalLoop = useQuestStore((s) => s.goalLoop);
  const goalLoopGoalId = useQuestStore((s) => s.goalLoopGoalId);
  const goalLoopLoading = useQuestStore((s) => s.goalLoopLoading);
  const goalLoopError = useQuestStore((s) => s.goalLoopError);
  const loadGoalLoop = useQuestStore((s) => s.loadGoalLoop);
  const refreshGoals = useQuestStore((s) => s.refresh);
  const activeGoalsForCockpit = useMemo(() => activeGoalCandidates(goalTree), [goalTree]);
  const currentGoal = useMemo(() => findCurrentGoal(goalTree), [goalTree]);

  const handleResetWorkspace = useCallback(() => {
    resetCockpitLayout(activeLayoutId, paneVisibility);
    setWindowsMenuOpen(false);
  }, [activeLayoutId, paneVisibility, resetCockpitLayout]);

  const handleSaveWorkspace = useCallback(() => {
    savePaneVisibility(activeLayoutId);
    saveCockpitLayout(activeLayoutId);
    setOperatorStatus(`Saved ${getCockpitLayout(activeLayoutId).label} workspace`);
    setWindowsMenuOpen(false);
  }, [activeLayoutId, saveCockpitLayout, savePaneVisibility]);

  const handleSelectLayout = useCallback(
    (layoutId: (typeof COCKPIT_LAYOUTS)[keyof typeof COCKPIT_LAYOUTS]["id"]) => {
      const nextVisibility = savedPaneVisibility[layoutId] ?? getDefaultPaneVisibility(layoutId);
      setLayout(layoutId);
      applyCockpitLayout(layoutId, nextVisibility);
      setWindowsMenuOpen(false);
    },
    [applyCockpitLayout, savedPaneVisibility, setLayout],
  );

  const focusPane = useCallback(
    (paneId: CockpitPaneId) => {
      if (!paneVisibility[paneId]) {
        setPaneVisible(paneId, true);
        window.setTimeout(() => bringToFront(paneId), 0);
      } else {
        bringToFront(paneId);
      }
      setWindowsMenuOpen(false);
    },
    [bringToFront, paneVisibility, setPaneVisible],
  );

  const selectCockpitSection = useCallback((section: CockpitSection) => {
    setAdvancedWorkspaceOpen(false);
    setLibraryInspectorOpen(false);
    setLibraryCapabilitiesOpen(false);
    setActiveSection(section);
    if (section === "work") focusPane("work_board_pane");
    // Goals renders inline in the canvas (#1172). The overlay flag is not
    // persisted, so relying on it left a reloaded Goals section empty.
    if (section === "goals") setQuestPanelOpen(false);
    if (section === "connections") {
      setPaneVisible("presence_pane", true);
      focusPane("desktop_shell_pane");
    }
  }, [focusPane, setActiveSection, setPaneVisible, setQuestPanelOpen]);

  const closeWindowPane = useCallback(
    (paneId: CockpitPaneId) => {
      setPaneVisible(paneId, false);
    },
    [setPaneVisible],
  );

  const panesByGroup = useMemo(() => {
    const grouped = new Map<string, typeof COCKPIT_PANES>();
    for (const pane of COCKPIT_PANES) {
      const current = grouped.get(pane.group) ?? [];
      current.push(pane);
      grouped.set(pane.group, current);
    }
    return Array.from(grouped.entries());
  }, []);

  const visiblePaneCount = useMemo(
    () => COCKPIT_PANES.filter((pane) => paneVisibility[pane.id]).length,
    [paneVisibility],
  );

  useEffect(() => {
    void restoreLastSession();
  }, [restoreLastSession]);

  useEffect(() => {
    if (activeSection !== "home") void refreshGoals();
  }, [activeSection, refreshGoals]);

  useEffect(() => {
    const goalId = currentGoal?.id ?? null;
    const goalRevision = currentGoal?.revision ?? null;
    if (!goalId) {
      goalLoopRequestKeyRef.current = null;
      return;
    }
    const requestKey = `${goalId}:${goalRevision ?? "unknown"}`;
    if (goalLoopRequestKeyRef.current === requestKey) return;
    goalLoopRequestKeyRef.current = requestKey;
    void loadGoalLoop(goalId);
  }, [currentGoal?.id, currentGoal?.revision, loadGoalLoop]);

  useEffect(() => {
    writeRunbookMacros(savedRunbooks);
  }, [savedRunbooks]);

  useEffect(() => {
    if (!pendingLifecycleApprovalId) return;
    if (exactApprovalLoadState !== "ready") return;
    const approval = pendingApprovals.find((item) => item.id === pendingLifecycleApprovalId);
    if (!approval) return;
    focusPane("approvals_pane");
    setSelectedInspector({ kind: "approval", approval });
    setPendingLifecycleApprovalId(null);
    setExactApprovalLoadState("idle");
  }, [exactApprovalLoadState, focusPane, pendingApprovals, pendingLifecycleApprovalId]);

  useEffect(() => {
    if (exactApprovalOwnerKeyRef.current === null) return;
    const ownerKey = operatorAuth.principalId && operatorAuth.sessionId
      ? `${operatorAuth.principalId}:${operatorAuth.sessionId}`
      : null;
    if (exactApprovalOwnerKeyRef.current === ownerKey) return;
    exactApprovalRequestRef.current += 1;
    exactApprovalOwnerKeyRef.current = ownerKey;
    setPendingLifecycleApprovalId(null);
    setExactApprovalLoadState("idle");
  }, [operatorAuth.principalId, operatorAuth.sessionId]);

  const fetchCockpitJson = useCallback(async (
    url: string,
    timeoutMs = 5000,
    isCancelled: () => boolean = () => false,
  ): Promise<CockpitFetchResult> => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await apiFetch(url, { signal: controller.signal });
      if (isCancelled() || !response.ok) {
        return { ok: false, payload: null, status: response.status };
      }
      const payload = await response.json().catch(() => null);
      if (isCancelled()) {
        return { ok: false, payload: null };
      }
      return { ok: true, payload, status: response.status };
    } catch {
      return { ok: false, payload: null, status: 0 };
    } finally {
      window.clearTimeout(timeout);
    }
  }, []);

  const loadExactApproval = useCallback(async (approvalId: string, requestNumber: number, ownerKey: string) => {
    const result = await fetchCockpitJson(
      `${API_URL}/api/approvals/pending?approval_id=${encodeURIComponent(approvalId)}&limit=1`,
      5000,
    );
    if (exactApprovalRequestRef.current !== requestNumber || exactApprovalOwnerKeyRef.current !== ownerKey) return;
    if (!result.ok || !Array.isArray(result.payload)) {
      setExactApprovalLoadState("unavailable");
      return;
    }
    const matches = normalizePendingApprovals(result.payload).filter((approval) => approval.id === approvalId);
    if (matches.length !== 1) {
      setExactApprovalLoadState("missing");
      return;
    }
    const [approval] = matches;
    setPendingApprovals((current) => [
      ...current.filter((candidate) => candidate.id !== approval.id),
      approval,
    ]);
    // The exact owner-bound row is sufficient authority for this targeted
    // action even when the capped generic list was unavailable.
    setApprovalLoadState("ready");
    setExactApprovalLoadState("ready");
  }, [fetchCockpitJson]);

  // GitHub connection metadata is intentionally loaded only when the operator
  // opens the follow-through action. It must not perturb the cockpit's stable
  // baseline refresh request set or make an external capability look ready.
  const loadGithubConnection = useCallback(async (): Promise<GitHubConnectionState | null> => {
    const result = await fetchCockpitJson(`${API_URL}/api/capabilities/github/connection`, 5000);
    setGithubConnectionLoaded(true);
    if (result.ok && result.payload && typeof result.payload === "object" && !Array.isArray(result.payload)) {
      const next = result.payload as GitHubConnectionState;
      setGithubConnection(next);
      return next;
    }
    setGithubConnection(null);
    return null;
  }, [fetchCockpitJson]);

  const fetchCockpitBatch = useCallback(async (
    requests: Array<() => Promise<CockpitFetchResult>>,
    isCancelled: () => boolean = () => false,
    concurrency = 4,
  ): Promise<CockpitFetchResult[]> => {
    const results: CockpitFetchResult[] = new Array(requests.length);
    let nextIndex = 0;
    const workers = Array.from({ length: Math.min(concurrency, requests.length) }, async () => {
      while (!isCancelled()) {
        const index = nextIndex;
        nextIndex += 1;
        if (index >= requests.length) return;
        results[index] = await requests[index]();
      }
    });
    await Promise.all(workers);
    return results.map((result) => result ?? { ok: false, payload: null });
  }, []);

  // Shell-visible data (runtime, observer, approvals, policy modes) is read by
  // both the bounded shell refresh and the full cockpit refresh. Each read
  // takes a generation; an older response never overwrites newer state (#1172).
  const shellDataGenerationRef = useRef({ next: 0, applied: 0 });
  const beginShellDataRead = useCallback(() => {
    shellDataGenerationRef.current.next += 1;
    return shellDataGenerationRef.current.next;
  }, []);
  const claimShellDataWrite = useCallback((generation: number) => {
    if (generation < shellDataGenerationRef.current.applied) return false;
    shellDataGenerationRef.current.applied = generation;
    return true;
  }, []);

  const refreshCockpitNow = useCallback(async (isCancelled: () => boolean = () => false) => {
    const shellGeneration = beginShellDataRead();
    const [
      authResult,
      runtimeStatusResult,
      observerResult,
      auditResult,
      approvalsResult,
      capabilitiesResult,
      extensionsResult,
      browserProvidersResult,
      browserSessionsResult,
      toolModeResult,
      mcpModeResult,
      approvalModeResult,
    ] = await fetchCockpitBatch([
      () => fetchCockpitJson(`${API_URL}/api/auth/session`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/runtime/status`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/observer/state`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/audit/events?limit=12`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/approvals/pending?limit=${PENDING_APPROVALS_PAGE}`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/capabilities/overview`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/extensions`, 5000, isCancelled),
      () => sessionId
        ? fetchCockpitJson(`${API_URL}/api/browser/providers?owner_session_id=${encodeURIComponent(sessionId)}`, 5000, isCancelled)
        : Promise.resolve({ ok: false, payload: null }),
      () => sessionId
        ? fetchCockpitJson(`${API_URL}/api/operator/browser-computer-use-control?owner_session_id=${encodeURIComponent(sessionId)}`, 5000, isCancelled)
        : Promise.resolve({ ok: true, payload: { sessions: [] } }),
      () => fetchCockpitJson(`${API_URL}/api/settings/tool-policy-mode`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/mcp-policy-mode`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/approval-mode`, 5000, isCancelled),
    ], isCancelled);

    if (isCancelled()) return;
    const ownsShellData = claimShellDataWrite(shellGeneration);
    const authPayload = authResult.ok && authResult.payload && typeof authResult.payload === "object"
      ? authResult.payload as {
        authenticated?: unknown;
        principal_id?: unknown;
        session_id?: unknown;
        absolute_expires_at?: unknown;
        idle_expires_at?: unknown;
      }
      : null;
    if (
      authPayload?.authenticated === true
      && typeof authPayload.principal_id === "string"
      && authPayload.principal_id.trim()
      && typeof authPayload.session_id === "string"
      && authPayload.session_id.trim()
    ) {
      setOperatorAuth({
        status: "authenticated",
        principalId: authPayload.principal_id.trim(),
        sessionId: authPayload.session_id.trim(),
        expiresAt: typeof authPayload.absolute_expires_at === "string"
          ? authPayload.absolute_expires_at
          : typeof authPayload.idle_expires_at === "string" ? authPayload.idle_expires_at : null,
      });
    } else if (authResult.status === 401 || authResult.status === 403) {
      setOperatorAuth({ status: "unauthorized", principalId: null, sessionId: null, expiresAt: null });
    } else {
      setOperatorAuth({ status: "degraded", principalId: null, sessionId: null, expiresAt: null });
    }
    const runtimeStatusPayload = runtimeStatusResult.ok
      ? normalizeRuntimeStatus(runtimeStatusResult.payload)
      : null;
    if (runtimeStatusResult.ok && runtimeStatusResult.payload && typeof runtimeStatusResult.payload === "object") {
      const raw = runtimeStatusResult.payload as { guardian_runtime?: unknown; runtime_domains?: unknown;
        scheduler_runtime?: unknown; dispatch_runtime?: unknown };
      setRuntimeOwners({ guardian: normalizeGuardianRuntime(raw.guardian_runtime ?? null),
        domains: normalizeRuntimeDomains(raw.runtime_domains ?? null),
        lifecycle: [lifecycleRuntimeOrUnavailable(raw.scheduler_runtime, "seraph.scheduler.v1"),
          lifecycleRuntimeOrUnavailable(raw.dispatch_runtime, "seraph.dispatch.v1")] });
    }
    if (ownsShellData && runtimeStatusPayload) {
      storeRuntimeReceipt(runtimeStatusPayload);
      setRuntimeReceipt({ status: runtimeStatusPayload, source: "runtime_status" });
    } else if (ownsShellData) {
      setRuntimeReceipt((current) => (current ? { ...current, source: "retained" } : null));
    }
    if (ownsShellData && observerResult.ok) {
      setObserverState((observerResult.payload as ObserverState | null) ?? {});
    }
    if (auditResult.ok) {
      setAuditEvents(Array.isArray(auditResult.payload) ? auditResult.payload : []);
    }
    if (ownsShellData && approvalsResult.ok && Array.isArray(approvalsResult.payload)) {
      setPendingApprovals(normalizePendingApprovals(approvalsResult.payload));
      setApprovalLoadState("ready");
    } else if (ownsShellData) {
      // A failed approval read must not leave stale effect buttons actionable.
      setPendingApprovals([]);
      setApprovalLoadState("stale");
    }
    if (capabilitiesResult.ok && capabilitiesResult.payload) {
      const capabilityPayload = capabilitiesResult.payload as CapabilityOverview;
      setWorkflows(Array.isArray(capabilityPayload.workflows) ? capabilityPayload.workflows : []);
      setSkills(Array.isArray(capabilityPayload.skills) ? capabilityPayload.skills : []);
      setMcpServers(Array.isArray(capabilityPayload.mcp_servers) ? capabilityPayload.mcp_servers : []);
      setTools(Array.isArray(capabilityPayload.native_tools) ? capabilityPayload.native_tools : []);
      setStarterPacks(Array.isArray(capabilityPayload.starter_packs) ? capabilityPayload.starter_packs : []);
      setCatalogItems(Array.isArray(capabilityPayload.catalog_items) ? capabilityPayload.catalog_items : []);
      setCapabilityRecommendations(
        Array.isArray(capabilityPayload.recommendations) ? capabilityPayload.recommendations : [],
      );
      setRunbooks(Array.isArray(capabilityPayload.runbooks) ? capabilityPayload.runbooks : []);
      setMarketplaceFlows(
        Array.isArray(capabilityPayload.marketplace_flows) ? capabilityPayload.marketplace_flows : [],
      );
    }
    if (extensionsResult.ok) {
      const normalizedExtensions = normalizeExtensionPackagesPayload(extensionsResult.payload);
      setExtensionPackages(normalizedExtensions);
      const capabilityPack = normalizedExtensions.find((item) => item.kind === "capability-pack");
      if (capabilityPack?.id) {
        const readbackResult = await fetchCockpitJson(
          `${API_URL}/api/capability-packs/${encodeURIComponent(capabilityPack.id)}`,
          5000,
          isCancelled,
        );
        if (!isCancelled() && readbackResult.ok && readbackResult.payload && typeof readbackResult.payload === "object") {
          setCapabilityPackReadback(readbackResult.payload as CapabilityPackReadback);
          setCapabilityPackReadbackError(null);
        } else if (!isCancelled()) {
          setCapabilityPackReadbackError("Capability-pack lifecycle readback is unavailable; recovery state is unverified.");
        }
      } else {
        setCapabilityPackReadback(null);
        setCapabilityPackReadbackError(null);
      }
    } else {
      // Keep the last-known package/readback controls visible while metadata
      // is temporarily unavailable; recovery actions must remain reviewable.
      setCapabilityPackReadbackError("Capability-pack metadata is unavailable; showing the last known lifecycle state.");
    }
    setBrowserProviders(normalizeBrowserProviders(browserProvidersResult.payload));
    setBrowserSessions(normalizeBrowserSessions(browserSessionsResult.payload));
    setBrowserJournal(normalizeBrowserJournal(browserSessionsResult.payload));
    if (ownsShellData && toolModeResult.ok && toolModeResult.payload && typeof toolModeResult.payload === "object") {
      setToolPolicyMode(((toolModeResult.payload as { mode?: string }).mode ?? "unknown") as ToolPolicyMode | "unknown");
    }
    if (ownsShellData && mcpModeResult.ok && mcpModeResult.payload && typeof mcpModeResult.payload === "object") {
      setMcpPolicyMode(((mcpModeResult.payload as { mode?: string }).mode ?? "unknown") as McpPolicyMode | "unknown");
    }
    if (ownsShellData && approvalModeResult.ok && approvalModeResult.payload && typeof approvalModeResult.payload === "object") {
      setApprovalMode(((approvalModeResult.payload as { mode?: string }).mode ?? "unknown") as ApprovalMode | "unknown");
    }
    if (ownsShellData) setStrictModesReason((current) => strictReasonOf(current, [toolModeResult, mcpModeResult, approvalModeResult]));
  }, [beginShellDataRead, claimShellDataWrite, fetchCockpitBatch, fetchCockpitJson, sessionId]);

  // Keep one metadata batch in flight while coalescing the latest request
  // raised by a navigation/effect transition. A cancelled effect never
  // starts a stale follow-up, but a live successor gets its own refresh as
  // soon as the current batch releases the gate.
  const refreshCockpit = useCallback((isCancelled: () => boolean = () => false): Promise<void> => {
    if (isCancelled()) return Promise.resolve();
    const createRequest = (): CockpitRefreshRequest => {
      let resolveRequest: () => void = () => {};
      const promise = new Promise<void>((resolve) => {
        resolveRequest = resolve;
      });
      return { isCancelled, promise, resolve: resolveRequest };
    };
    const run = (next: CockpitRefreshRequest) => {
      if (next.isCancelled()) {
        next.resolve();
        return;
      }
      cockpitRefreshInFlightRef.current = true;
      cockpitRefreshCurrentRef.current = next;
      void refreshCockpitNow(next.isCancelled)
        .catch(() => undefined)
        .finally(() => {
          next.resolve();
          if (cockpitRefreshCurrentRef.current === next) {
            cockpitRefreshCurrentRef.current = null;
          }
          cockpitRefreshInFlightRef.current = false;
          const pending = cockpitRefreshPendingRef.current;
          // Clear before invoking the successor so a successor-triggered
          // request replaces this slot instead of recursively reusing it.
          cockpitRefreshPendingRef.current = null;
          if (pending && !pending.isCancelled()) run(pending);
          else pending?.resolve();
        });
    };

    if (cockpitRefreshInFlightRef.current) {
      const current = cockpitRefreshCurrentRef.current;
      if (current && !current.isCancelled()) return current.promise;
      const pending = cockpitRefreshPendingRef.current;
      if (pending) {
        // Keep one bounded pending promise while allowing the newest live
        // effect to own cancellation for the successor batch.
        pending.isCancelled = isCancelled;
        return pending.promise;
      }
      const request = createRequest();
      cockpitRefreshPendingRef.current = request;
      return request.promise;
    }

    const request = createRequest();
    run(request);
    return request.promise;
  }, [refreshCockpitNow]);

  const openApprovalsPane = useCallback((approvalId?: string) => {
    // The Library card carries the server-created approval id. Refresh before
    // selecting so a transient empty/stale list never looks like proof that
    // the exact approval disappeared.
    const requestNumber = exactApprovalRequestRef.current + 1;
    exactApprovalRequestRef.current = requestNumber;
    exactApprovalOwnerKeyRef.current = operatorAuth.principalId && operatorAuth.sessionId
      ? `${operatorAuth.principalId}:${operatorAuth.sessionId}`
      : null;
    setPendingLifecycleApprovalId(approvalId ?? null);
    setExactApprovalLoadState(approvalId ? "loading" : "idle");
    setApprovalLoadState("loading");
    setAdvancedWorkspaceOpen(true);
    setPaneVisible("approvals_pane", true);
    window.setTimeout(() => bringToFront("approvals_pane"), 0);
    setWindowsMenuOpen(false);
    void refreshCockpit().then(() => {
      if (approvalId && exactApprovalRequestRef.current === requestNumber && exactApprovalOwnerKeyRef.current) {
        void loadExactApproval(approvalId, requestNumber, exactApprovalOwnerKeyRef.current);
      }
    });
  }, [bringToFront, loadExactApproval, operatorAuth.principalId, operatorAuth.sessionId, refreshCockpit, setPaneVisible]);

  const updateDeepPaneState = useCallback((pane: DeepPaneKey, state: DeepPaneLoadState) => {
    setDeepPaneLoadState((current) => ({ ...current, [pane]: state }));
  }, []);

  const markDeepPaneLoaded = useCallback((pane: DeepPaneKey, ok: boolean) => {
    updateDeepPaneState(pane, ok ? "loaded" : "stale");
  }, [updateDeepPaneState]);

  const loadPresenceContinuity = useCallback(async (isCurrent: () => boolean = () => true) => {
    if (!isCurrent()) return;
    updateDeepPaneState("presence", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/observer/continuity`, 5000, () => !isCurrent());
    if (!isCurrent()) {
      // A hidden Connections refresh may be cancelled during section
      // hydration/navigation. Release its visible loading state so an
      // operator can explicitly retry from the current surface.
      updateDeepPaneState("presence", "idle");
      return;
    }
    if (result.ok && hasConfirmedContinuityPayload(result.payload)) {
      const continuityPayload = result.payload;
      setDaemonPresence(continuityPayload.daemon);
      setDesktopNotifications(continuityPayload.notifications ?? []);
      setQueuedInsights(continuityPayload.queued_insights);
      // Older observer receipts did not include the aggregate count. Preserve
      // the useful queued-item signal from the bounded page in that case.
      setQueuedBundleCount(continuityPayload.queued_insight_count);
      setRecentInterventions(continuityPayload.recent_interventions);
      setDesktopRouteStatuses(continuityPayload.reach?.route_statuses ?? []);
      setContinuityImportedReach(continuityPayload.imported_reach ?? null);
      setContinuitySourceAdapters(continuityPayload.source_adapters ?? null);
      setContinuityPresenceSurfaces(continuityPayload.presence_surfaces ?? null);
      setContinuitySummary(continuityPayload.summary ?? null);
      setContinuityThreads(continuityPayload.threads ?? []);
      setContinuityRecoveryActions(continuityPayload.recovery_actions ?? []);
      setContinuityHasConfirmedPayload(true);
      markDeepPaneLoaded("presence", true);
      return;
    }
    markDeepPaneLoaded("presence", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, updateDeepPaneState]);

  const loadActivityLedger = useCallback(async () => {
    updateDeepPaneState("activity", "loading");
    const activityLedgerScope = sessionId ?? "__all__";
    const result = await fetchCockpitJson(`${API_URL}/api/activity/ledger?limit=40${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (
      result.ok
      && result.payload
      && typeof result.payload === "object"
      && Array.isArray((result.payload as { items?: unknown }).items)
    ) {
      const payload = result.payload as { items?: unknown; summary?: unknown };
      const items = Array.isArray(payload.items)
        ? payload.items.flatMap((item) => (item && typeof item === "object" && !Array.isArray(item)
          ? [normalizeActivityLedgerEntry(item as Record<string, unknown>)]
          : []))
        : [];
      const derivedSummary = deriveActivitySummary(items);
      setActivityLedger(items);
      setActivitySummary(
        payload.summary && typeof payload.summary === "object"
          ? ({ ...derivedSummary, ...(payload.summary as Partial<ActivityLedgerSummary>) } as ActivityLedgerSummary)
          : derivedSummary,
      );
      activityLedgerScopeRef.current = activityLedgerScope;
      markDeepPaneLoaded("activity", true);
      return;
    }
    if (activityLedgerScopeRef.current !== activityLedgerScope) {
      setActivityLedger([]);
      setActivitySummary(deriveActivitySummary([]));
      activityLedgerScopeRef.current = activityLedgerScope;
      updateDeepPaneState("activity", "failed");
      return;
    }
    markDeepPaneLoaded("activity", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  const loadWorkflowRuns = useCallback(async (isCurrent?: () => boolean) => {
    if (isCurrent && !isCurrent()) return [];
    updateDeepPaneState("workflows", "loading");
    const [workflowRunsResult, artifactLineageRunsResult] = await fetchCockpitBatch([
      () => fetchCockpitJson(`${API_URL}/api/workflows/runs?limit=8${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000),
      () => fetchCockpitJson(`${API_URL}/api/workflows/runs?limit=40`, 5000),
    ]);
    if (isCurrent && !isCurrent()) return [];
    let ok = false;
    let primaryRuns: WorkflowRunRecord[] = [];
    let lineageRuns: WorkflowRunRecord[] = [];
    if (workflowRunsResult.ok && workflowRunsResult.payload && typeof workflowRunsResult.payload === "object") {
      const runs = (workflowRunsResult.payload as { runs?: unknown }).runs;
      primaryRuns = Array.isArray(runs)
        ? runs.map((run: Record<string, unknown>) => normalizeWorkflowRun(run))
        : [];
      setWorkflowRuns(primaryRuns);
      ok = true;
    }
    if (isCurrent && !isCurrent()) return [];
    if (artifactLineageRunsResult.ok && artifactLineageRunsResult.payload && typeof artifactLineageRunsResult.payload === "object") {
      const runs = (artifactLineageRunsResult.payload as { runs?: unknown }).runs;
      lineageRuns = Array.isArray(runs)
        ? runs.map((run: Record<string, unknown>) => normalizeWorkflowRun(run))
        : [];
      setArtifactLineageRuns(lineageRuns);
      ok = true;
    } else if (!ok) {
      setArtifactLineageRuns([]);
    }
    if (isCurrent && !isCurrent()) return [];
    markDeepPaneLoaded("workflows", ok);
    return [...lineageRuns, ...primaryRuns];
  }, [fetchCockpitBatch, fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  const loadGuardianMemory = useCallback(async () => {
    updateDeepPaneState("guardian_memory", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/guardian-memory-live-control${sessionId ? `?owner_session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (result.ok) {
      setGuardianMemoryLiveControl(normalizeGuardianMemoryLiveControl(result.payload));
      markDeepPaneLoaded("guardian_memory", true);
      return;
    }
    markDeepPaneLoaded("guardian_memory", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  const loadBenchmarkProof = useCallback(async () => {
    updateDeepPaneState("benchmark", "loading");
    const [benchmarkProofResult, guardianStateResult] = await fetchCockpitBatch([
      () => fetchCockpitJson(`${API_URL}/api/operator/benchmark-proof`, 5000),
      () => fetchCockpitJson(`${API_URL}/api/operator/guardian-state${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000),
    ], undefined, 2);
    if (benchmarkProofResult.ok) setOperatorBenchmarkProof(normalizeOperatorBenchmarkProof(benchmarkProofResult.payload));
    if (guardianStateResult.ok) setOperatorGuardianState(normalizeOperatorGuardianState(guardianStateResult.payload));
    markDeepPaneLoaded("benchmark", benchmarkProofResult.ok || guardianStateResult.ok);
  }, [fetchCockpitBatch, fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  const loadM8GuardianBrain = useCallback(async () => {
    updateDeepPaneState("m8", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/m8-guardian-brain${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (result.ok) {
      setOperatorM8GuardianBrain(normalizeOperatorM8GuardianBrain(result.payload));
      markDeepPaneLoaded("m8", true);
      return;
    }
    markDeepPaneLoaded("m8", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  // Shell status (#1172): the header, status popover and attention summary are
  // visible in every section, so their sources refresh in every section. The
  // full cockpit batch below still owns Work/Connections/Windows; this bounded
  // batch only reads the runtime, observer, approval and policy endpoints the
  // shell displays, and never runs while the full batch is active.
  const refreshShellStatus = useCallback(async (isCancelled: () => boolean = () => false) => {
    const generation = beginShellDataRead();
    const [runtimeStatusResult, observerResult, approvalsResult, toolModeResult, mcpModeResult, approvalModeResult] = await fetchCockpitBatch([
      () => fetchCockpitJson(`${API_URL}/api/runtime/status`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/observer/state`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/approvals/pending?limit=${PENDING_APPROVALS_PAGE}`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/tool-policy-mode`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/mcp-policy-mode`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/approval-mode`, 5000, isCancelled),
    ], isCancelled, 3);
    if (isCancelled() || !claimShellDataWrite(generation)) return;
    const runtimeStatusPayload = runtimeStatusResult.ok ? normalizeRuntimeStatus(runtimeStatusResult.payload) : null;
    if (runtimeStatusResult.ok && runtimeStatusResult.payload && typeof runtimeStatusResult.payload === "object") {
      const raw = runtimeStatusResult.payload as { guardian_runtime?: unknown; runtime_domains?: unknown;
        scheduler_runtime?: unknown; dispatch_runtime?: unknown };
      setRuntimeOwners({ guardian: normalizeGuardianRuntime(raw.guardian_runtime ?? null),
        domains: normalizeRuntimeDomains(raw.runtime_domains ?? null),
        lifecycle: [lifecycleRuntimeOrUnavailable(raw.scheduler_runtime, "seraph.scheduler.v1"),
          lifecycleRuntimeOrUnavailable(raw.dispatch_runtime, "seraph.dispatch.v1")] });
    }
    if (runtimeStatusPayload) {
      storeRuntimeReceipt(runtimeStatusPayload);
      setRuntimeReceipt({ status: runtimeStatusPayload, source: "runtime_status" });
    } else {
      setRuntimeReceipt((current) => (current ? { ...current, source: "retained" } : null));
    }
    if (observerResult.ok) setObserverState((observerResult.payload as ObserverState | null) ?? {});
    if (approvalsResult.ok && Array.isArray(approvalsResult.payload)) {
      setPendingApprovals(normalizePendingApprovals(approvalsResult.payload));
      setApprovalLoadState("ready");
    } else {
      setPendingApprovals([]);
      setApprovalLoadState("stale");
    }
    const modeOf = (result: CockpitFetchResult) => (result.ok && result.payload && typeof result.payload === "object"
      ? (result.payload as { mode?: string }).mode ?? "unknown" : null);
    const toolMode = modeOf(toolModeResult);
    if (toolMode) setToolPolicyMode(toolMode as ToolPolicyMode | "unknown");
    const mcpMode = modeOf(mcpModeResult);
    if (mcpMode) setMcpPolicyMode(mcpMode as McpPolicyMode | "unknown");
    const approvalModeValue = modeOf(approvalModeResult);
    if (approvalModeValue) setApprovalMode(approvalModeValue as ApprovalMode | "unknown");
    setStrictModesReason((current) => strictReasonOf(current, [toolModeResult, mcpModeResult, approvalModeResult]));
  }, [beginShellDataRead, claimShellDataWrite, fetchCockpitBatch, fetchCockpitJson]);

  const fullCockpitRefreshActive = advancedWorkspaceOpen || activeSection === "work" || activeSection === "connections";
  useEffect(() => {
    if (fullCockpitRefreshActive) return;
    let disposed = false;
    const isCancelled = () => disposed || !cockpitMountedRef.current;
    void refreshShellStatus(isCancelled);
    const interval = window.setInterval(() => void refreshShellStatus(isCancelled), 30_000);
    return () => {
      disposed = true;
      window.clearInterval(interval);
    };
  }, [fullCockpitRefreshActive, refreshShellStatus]);

  // Desktop presence is part of the shell status; confirm it once per mount
  // (Connections and the status popover refresh it on demand).
  const presenceShellCheckRef = useRef(false);
  useEffect(() => {
    if (presenceShellCheckRef.current) return;
    presenceShellCheckRef.current = true;
    void loadPresenceContinuity(() => cockpitMountedRef.current);
  }, [loadPresenceContinuity]);

  useEffect(() => {
    if (!advancedWorkspaceOpen && activeSection !== "work" && activeSection !== "connections") return;
    let disposed = false;
    const effectWasAdvanced = advancedWorkspaceOpen;
    const isCancelled = () => {
      if (!cockpitMountedRef.current) return true;
      if (useCockpitLayoutStore.getState().activeSection !== activeSection) return true;
      // Opening Windows replaces the quiet section effect while keeping the
      // in-flight batch useful. Closing an already-open Windows workspace
      // should cancel its refresh because that surface is no longer visible.
      return disposed && effectWasAdvanced;
    };

    const refresh = () => {
      if (isCancelled()) return;
      void refreshCockpit(isCancelled);
    };

    void refresh();
    const interval = window.setInterval(() => {
      void refresh();
    }, 30_000);
    return () => {
      disposed = true;
      window.clearInterval(interval);
    };
  }, [activeSection, advancedWorkspaceOpen, refreshCockpit]);

  useEffect(() => {
    if (activeSection !== "connections") return;
    let cancelled = false;
    const isCurrent = () => (
      !cancelled
      && cockpitMountedRef.current
      && useCockpitLayoutStore.getState().activeSection === "connections"
    );
    void loadPresenceContinuity(isCurrent);
    return () => {
      cancelled = true;
    };
  }, [activeSection, loadPresenceContinuity]);

  useEffect(() => {
    if (activeSection !== "library" || !libraryCapabilitiesOpen) return;
    let cancelled = false;
    void refreshCockpit(() => cancelled);
    return () => {
      cancelled = true;
    };
  }, [activeSection, libraryCapabilitiesOpen, refreshCockpit]);

  useEffect(() => {
    if (activeSection !== "inbox" && activeSection !== "library" && activeSection !== "work" && activeSection !== "connections") return;
    let cancelled = false;
    void fetchCockpitJson(`${API_URL}/api/auth/session`, 5000, () => cancelled).then((result) => {
      if (cancelled) return;
      const payload = result.ok && result.payload && typeof result.payload === "object"
        ? result.payload as { authenticated?: unknown; principal_id?: unknown; session_id?: unknown; absolute_expires_at?: unknown; idle_expires_at?: unknown }
        : null;
      if (
        payload?.authenticated === true
        && typeof payload.principal_id === "string"
        && payload.principal_id.trim()
        && typeof payload.session_id === "string"
        && payload.session_id.trim()
      ) {
        setOperatorAuth({
          status: "authenticated",
          principalId: payload.principal_id.trim(),
          sessionId: payload.session_id.trim(),
          expiresAt: typeof payload.absolute_expires_at === "string"
            ? payload.absolute_expires_at
            : typeof payload.idle_expires_at === "string" ? payload.idle_expires_at : null,
        });
      } else if (result.status === 401 || result.status === 403) {
        setOperatorAuth({ status: "unauthorized", principalId: null, sessionId: null, expiresAt: null });
      } else {
        setOperatorAuth({ status: "degraded", principalId: null, sessionId: null, expiresAt: null });
      }
    });
    return () => {
      cancelled = true;
    };
  }, [activeSection, fetchCockpitJson]);

  useEffect(() => {
    // Shift+C reveals the conversation dock when collapsed, then focuses it.
    const focusComposer = () => {
      if (!useCockpitLayoutStore.getState().chatDockOpen) {
        useCockpitLayoutStore.getState().setChatDockOpen(true);
        window.setTimeout(() => inputRef.current?.focus(), 0);
        return;
      }
      inputRef.current?.focus();
    };
    window.addEventListener("seraph-cockpit-focus-composer", focusComposer as EventListener);
    return () => {
      window.removeEventListener("seraph-cockpit-focus-composer", focusComposer as EventListener);
    };
  }, []);

  useEffect(() => {
    const handleCompose = (event: Event) => {
      const message = (event as CustomEvent<{ message?: string }>).detail?.message?.trim();
      if (!message) return;
      setComposer(message);
      inputRef.current?.focus();
    };

    window.addEventListener("seraph-cockpit-compose", handleCompose as EventListener);
    return () => {
      window.removeEventListener("seraph-cockpit-compose", handleCompose as EventListener);
    };
  }, []);

  useEffect(() => {
    const openPalette = () => setPaletteOpen(true);
    window.addEventListener("seraph-cockpit-open-palette", openPalette as EventListener);
    return () => {
      window.removeEventListener("seraph-cockpit-open-palette", openPalette as EventListener);
    };
  }, []);

  useEffect(() => {
    if (!paletteOpen) return;
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setPaletteOpen(false);
      }
    };
    window.addEventListener("keydown", handleEscape);
    return () => window.removeEventListener("keydown", handleEscape);
  }, [paletteOpen]);

  useEffect(() => {
    if (!windowsMenuOpen) return;
    const handlePointerDown = (event: PointerEvent) => {
      if (!windowsMenuRef.current?.contains(event.target as Node)) {
        setWindowsMenuOpen(false);
      }
    };
    window.addEventListener("pointerdown", handlePointerDown);
    return () => window.removeEventListener("pointerdown", handlePointerDown);
  }, [windowsMenuOpen]);

  useEffect(() => {
    if (!studioOpen) return;
    let cancelled = false;
    void refreshCockpit(() => cancelled);
    return () => {
      cancelled = true;
    };
  }, [refreshCockpit, studioOpen]);

  useEffect(() => {
    syncCockpitPaneStack(paneVisibility);
  }, [paneVisibility, syncCockpitPaneStack]);

  const activeSession = sessions.find((item) => item.id === sessionId) ?? null;
  const visibleSections = useMemo(
    () => {
      if (advancedWorkspaceOpen) {
        return {
          rail:
            paneVisibility.sessions_pane
            || paneVisibility.goals_pane
            || paneVisibility.outputs_pane
            || paneVisibility.approvals_pane,
          guardianState: paneVisibility.guardian_state_pane,
          timeline: paneVisibility.operator_timeline_pane,
          workflows: paneVisibility.workflows_pane,
          workBoard: paneVisibility.work_board_pane,
          interventions: paneVisibility.interventions_pane,
          audit: paneVisibility.audit_pane,
          trace: paneVisibility.trace_pane,
          inspector: paneVisibility.inspector_pane,
          conversation:
            paneVisibility.presence_pane
            || paneVisibility.conversation_pane
            || paneVisibility.desktop_shell_pane
            || paneVisibility.operator_surface_pane,
        };
      }

      return {
        // Goals owns the existing priorities overlay. Its legacy windows stay
        // behind the explicit Windows control rather than reopening the shell.
        rail: false,
        guardianState: false,
        timeline: false,
        workflows: false,
        // Section surfaces do not depend on Windows-layout pane visibility
        // (#1172): a layout that hides a pane must not blank a section.
        workBoard: activeSection === "work",
        interventions: false,
        audit: false,
        trace: false,
        inspector:
          activeSection === "work" || activeSection === "connections" || (activeSection === "library" && libraryInspectorOpen),
        // Connections exposes its existing desktop shell; chat/presence and
        // diagnostics remain available from Windows when explicitly requested.
          conversation:
            activeSection === "connections"
            || (activeSection === "library" && libraryCapabilitiesOpen),
      };
    },
    [activeSection, advancedWorkspaceOpen, libraryCapabilitiesOpen, libraryInspectorOpen, paneVisibility],
  );
  const recentConversation = messages.slice(-18);
  const conversationMessages = useMemo(() => messages.slice(-100), [messages]);
  const latestResponse = useMemo(
    () =>
      [...messages]
        .reverse()
        .find((message) =>
          message.role === "agent"
          || message.role === "error"
          || message.role === "approval"
          || message.role === "proactive",
        ) ?? null,
    [messages],
  );
  const artifacts = useMemo(() => collectArtifacts(auditEvents), [auditEvents]);
  const workflowRunsWithArtifacts = useMemo(() => {
    const artifactMap = new Map(
      artifacts.map((artifact) => [`${artifact.sessionId ?? "global"}:${artifact.filePath}`, artifact]),
    );
    return workflowRuns.map((run) => ({
      ...run,
      artifacts: run.artifactPaths
        .map((filePath) => artifactMap.get(`${run.sessionId ?? "global"}:${filePath}`))
        .filter((artifact): artifact is ArtifactRecord => artifact != null),
    }));
  }, [artifacts, workflowRuns]);
  const artifactLineageRunsWithArtifacts = useMemo(() => {
    const artifactMap = new Map(
      artifacts.map((artifact) => [`${artifact.sessionId ?? "global"}:${artifact.filePath}`, artifact]),
    );
    return artifactLineageRuns.map((run) => ({
      ...run,
      artifacts: run.artifactPaths
        .map((filePath) => artifactMap.get(`${run.sessionId ?? "global"}:${filePath}`))
        .filter((artifact): artifact is ArtifactRecord => artifact != null),
    }));
  }, [artifactLineageRuns, artifacts]);
  const workspaceWorkflowRunsWithArtifacts = useMemo(() => {
    const entries = new Map<string, WorkflowRunRecord>();
    artifactLineageRunsWithArtifacts.forEach((workflow) => {
      entries.set(workflow.runIdentity ?? workflow.id, workflow);
    });
    workflowRunsWithArtifacts.forEach((workflow) => {
      entries.set(workflow.runIdentity ?? workflow.id, workflow);
    });
    return [...entries.values()].sort(compareWorkflowRunsNewestFirst);
  }, [artifactLineageRunsWithArtifacts, workflowRunsWithArtifacts]);
  const workflowRunById = useMemo(
    () => new Map(workspaceWorkflowRunsWithArtifacts.map((workflow) => [workflow.id, workflow])),
    [workspaceWorkflowRunsWithArtifacts],
  );
  const workflowRunByIdentity = useMemo(() => {
    const entries = workspaceWorkflowRunsWithArtifacts
      .filter((workflow) => typeof workflow.runIdentity === "string" && workflow.runIdentity.trim().length > 0)
      .map((workflow) => [workflow.runIdentity as string, workflow] as const);
    return new Map(entries);
  }, [workspaceWorkflowRunsWithArtifacts]);
  const workflowChildrenByParentIdentity = useMemo(() => {
    const grouped = new Map<string, WorkflowRunRecord[]>();
    workspaceWorkflowRunsWithArtifacts.forEach((workflow) => {
      if (!workflow.parentRunIdentity) return;
      const existing = grouped.get(workflow.parentRunIdentity) ?? [];
      existing.push(workflow);
      grouped.set(workflow.parentRunIdentity, existing);
    });
    grouped.forEach((entries, key) => {
      grouped.set(key, [...entries].sort(compareWorkflowRunsNewestFirst));
    });
    return grouped;
  }, [workspaceWorkflowRunsWithArtifacts]);
  const workflowFamilyByRootIdentity = useMemo(() => {
    const grouped = new Map<string, WorkflowRunRecord[]>();
    workspaceWorkflowRunsWithArtifacts.forEach((workflow) => {
      const rootIdentity = workflowFamilyRootIdentity(workflow);
      const existing = grouped.get(rootIdentity) ?? [];
      existing.push(workflow);
      grouped.set(rootIdentity, existing);
    });
    grouped.forEach((entries, key) => {
      grouped.set(key, [...entries].sort(compareWorkflowRunsNewestFirst));
    });
    return grouped;
  }, [workspaceWorkflowRunsWithArtifacts]);
  const artifactRoundtripWorkflows = useMemo(
    () =>
      workflows.filter(
        (workflow) =>
          workflow.user_invocable
          && workflow.enabled
          && workflow.is_available !== false
          && supportsArtifactRoundtrip(workflow),
      ),
    [workflows],
  );
  const workflowDefinitionByName = useMemo(
    () => new Map(workflows.map((workflow) => [workflow.name, workflow])),
    [workflows],
  );
  function compatibleArtifactWorkflows(
    artifactPath: string,
    producedArtifactTypes?: string[],
    excludeWorkflowNames: string[] = [],
  ): WorkflowInfo[] {
    return artifactRoundtripWorkflows.filter((workflow) =>
      !excludeWorkflowNames.includes(workflow.name)
      && !excludeWorkflowNames.includes(workflow.tool_name)
      &&
      workflowAcceptsArtifact(workflow, artifactPath, producedArtifactTypes),
    );
  }
  function resolveWorkflowRun(workflow: WorkflowRunRecord): WorkflowRunRecord {
    if (isBoardBoundWorkflowRun(workflow)) return workflow;
    if (workflow.runIdentity) {
      return workflowRunByIdentity.get(workflow.runIdentity) ?? workflowRunById.get(workflow.id) ?? workflow;
    }
    return workflowRunById.get(workflow.id) ?? workflow;
  }
  function workflowChildRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    if (!workflow.runIdentity) return [];
    return workflowChildrenByParentIdentity.get(workflow.runIdentity) ?? [];
  }
  function workflowFamilyRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    return workflowFamilyByRootIdentity.get(workflowFamilyRootIdentity(workflow)) ?? [workflow];
  }
  function workflowLineageScopeLabel(base: WorkflowRunRecord, target: WorkflowRunRecord): string {
    const baseIdentity = base.runIdentity ?? base.id;
    const targetIdentity = target.runIdentity ?? target.id;
    if (targetIdentity === baseIdentity) return "current run";
    const bestContinuation = workflowBestContinuationRun(base);
    if (bestContinuation && (bestContinuation.runIdentity ?? bestContinuation.id) === targetIdentity) {
      return "best continuation";
    }
    if (base.parentRunIdentity && target.runIdentity === base.parentRunIdentity) {
      return "parent run";
    }
    if (workflowPeerRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "peer branch";
    }
    if (workflowChildRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "child branch";
    }
    if (workflowAncestorRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "ancestor run";
    }
    if (workflowFailureLineage(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "failure lineage";
    }
    if (workflowFamilyRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "family branch";
    }
    return "related run";
  }
  function workflowRelevantHistoryRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    return [
      resolved,
      ...workflowFamilyRuns(resolved),
      ...workflowAncestorRuns(resolved),
    ].filter((entry) => {
      const key = entry.runIdentity ?? entry.id;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    }).sort(compareWorkflowRunsNewestFirst);
  }
  function workflowPeerRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    if (!workflow.parentRunIdentity) return [];
    return (workflowChildrenByParentIdentity.get(workflow.parentRunIdentity) ?? [])
      .filter((entry) => entry.runIdentity !== workflow.runIdentity);
  }
  function workflowAncestorRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    const ancestors: WorkflowRunRecord[] = [];
    const seen = new Set<string>();
    let cursor = workflow.parentRunIdentity;
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      const parent = workflowRunByIdentity.get(cursor);
      if (!parent) break;
      ancestors.push(parent);
      cursor = parent.parentRunIdentity ?? null;
    }
    return ancestors;
  }
  function workflowLatestBranchRun(workflow: WorkflowRunRecord): WorkflowRunRecord | null {
    const childRuns = workflowChildRuns(workflow);
    if (childRuns.length > 0) return childRuns[0] ?? null;
    if (!workflow.runIdentity) return null;
    const ancestorIds = new Set(workflowAncestorRuns(workflow).map((entry) => entry.runIdentity).filter(Boolean));
    const familyRuns = workflowFamilyRuns(workflow);
    return familyRuns.find((entry) => (
      entry.runIdentity !== workflow.runIdentity
      && !!entry.parentRunIdentity
      && !ancestorIds.has(entry.runIdentity)
    )) ?? null;
  }
  function workflowSupervisionLabel(workflow: WorkflowRunRecord): string {
    const childRuns = workflowChildRuns(workflow);
    if ((workflow.pendingApprovalCount ?? 0) > 0) return "approval gate";
    if (workflow.status === "running") return "live run";
    if (workflow.status === "awaiting_approval") return "awaiting approval";
    if ((workflow.status === "degraded" || workflow.status === "failed") && workflow.checkpointContextAvailable === true) {
      return "recovery ready";
    }
    if ((workflow.status === "degraded" || workflow.status === "failed") && workflow.continuedErrorSteps.length > 0) {
      return "rerun only";
    }
    if (childRuns.length > 0) return "branched";
    if (workflow.status === "succeeded") return "completed";
    return workflow.status.replace(/_/g, " ");
  }
  function workflowSupervisionSummary(workflow: WorkflowRunRecord): string[] {
    const summary = [workflowSupervisionLabel(workflow)];
    const childRuns = workflowChildRuns(workflow);
    const peerRuns = workflowPeerRuns(workflow);
    const familyRuns = workflowFamilyRuns(workflow);
    if (childRuns.length > 0) {
      summary.push(`${childRuns.length} child ${childRuns.length === 1 ? "branch" : "branches"}`);
    }
    if (peerRuns.length > 0) {
      summary.push(`${peerRuns.length} peer ${peerRuns.length === 1 ? "branch" : "branches"}`);
    }
    if (familyRuns.length > 1) {
      summary.push(`family ${familyRuns.length}`);
    }
    return summary;
  }
  function workflowCanContinue(workflow: WorkflowRunRecord): boolean {
    const approval = approvalForWorkflow(workflow);
    const continueTarget = approval?.thread_id ?? approval?.session_id ?? workflow.threadId ?? workflow.sessionId;
    const hasContinuation = Boolean(
      ((approval?.resume_message ?? workflow.threadContinueMessage) && continueTarget)
      || workflowCheckpointActions(workflow).length > 0
      || workflow.retryFromStepDraft,
    );
    return hasContinuation;
  }
  function workflowBestContinuationRun(workflow: WorkflowRunRecord): WorkflowRunRecord | null {
    const resolved = resolveWorkflowRun(workflow);
    const familyRuns = workflowFamilyRuns(resolved);
    const ancestorIds = new Set(
      workflowAncestorRuns(resolved)
        .map((entry) => entry.runIdentity)
        .filter((entry): entry is string => typeof entry === "string" && entry.length > 0),
    );
    const familyCandidates = familyRuns.filter((entry) => (
      entry.runIdentity !== resolved.runIdentity
      && (!entry.runIdentity || !ancestorIds.has(entry.runIdentity))
    ));
    return familyCandidates.find((entry) => (
      workflowCanContinue(entry)
      || entry.pendingApprovalCount
    )) ?? (
      workflowCanContinue(resolved) || resolved.pendingApprovalCount
        ? resolved
        : null
    );
  }
  function inspectLatestWorkflowBranch(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    inspectWorkflowRun(workflowLatestBranchRun(workflow));
  }
  function inspectWorkflowBestContinuation(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const bestContinuation = workflowBestContinuationRun(resolved);
    if (!bestContinuation) return;
    if ((bestContinuation.runIdentity ?? bestContinuation.id) === (resolved.runIdentity ?? resolved.id)) return;
    inspectWorkflowRun(bestContinuation);
  }
  function continueWorkflowBestContinuation(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const bestContinuation = workflowBestContinuationRun(resolved);
    if (!bestContinuation) return;
    if ((bestContinuation.runIdentity ?? bestContinuation.id) === (resolved.runIdentity ?? resolved.id)) return;
    continueWorkflowRun(bestContinuation);
  }
  function queueWorkflowBestContinuationComparison(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const bestContinuation = workflowBestContinuationRun(resolved);
    if (!bestContinuation) return;
    if ((bestContinuation.runIdentity ?? bestContinuation.id) === (resolved.runIdentity ?? resolved.id)) return;
    if (workflowPrimaryOutputPath(resolved) === workflowPrimaryOutputPath(bestContinuation)) return;
    queueWorkflowOutputComparison(resolved, bestContinuation);
  }
  function workflowFailureLineage(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    const familyRuns = workflowFamilyRuns(workflow);
    return familyRuns
      .filter((entry) => (
        entry.status === "failed"
        || entry.status === "degraded"
        || entry.continuedErrorSteps.length > 0
      ))
      .sort(compareWorkflowRunsNewestFirst);
  }
  function workflowLatestFailureContext(
    workflow: WorkflowRunRecord | null | undefined,
  ): { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null {
    if (!workflow) return null;
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    const candidates = [resolved, ...workflowFailureLineage(resolved)]
      .filter((entry) => {
        const key = entry.runIdentity ?? entry.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .sort(compareWorkflowRunsNewestFirst);
    for (const candidate of candidates) {
      const step = failedWorkflowStep(candidate);
      if (step) {
        return { workflow: candidate, step };
      }
    }
    return null;
  }
  function workflowOwnFailureContext(
    workflow: WorkflowRunRecord | null | undefined,
  ): { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null {
    if (!workflow) return null;
    const resolved = resolveWorkflowRun(workflow);
    const step = failedWorkflowStep(resolved);
    return step ? { workflow: resolved, step } : null;
  }
  function workflowComparisonSummary(base: WorkflowRunRecord, target: WorkflowRunRecord): string[] {
    const summary: string[] = [];
    const baseUpdated = workflowUpdatedAtMs(base);
    const targetUpdated = workflowUpdatedAtMs(target);
    if (targetUpdated > baseUpdated) {
      summary.push("newer than current");
    } else if (targetUpdated < baseUpdated) {
      summary.push("older than current");
    }
    if (target.status !== base.status) {
      summary.push(`${target.status} vs ${base.status}`);
    }
    if ((target.artifactPaths.length || target.artifacts.length) > 0) {
      summary.push(`${Math.max(target.artifactPaths.length, target.artifacts.length)} outputs`);
    }
    if (target.resumeCheckpointLabel && target.resumeCheckpointLabel !== base.resumeCheckpointLabel) {
      summary.push(`checkpoint ${target.resumeCheckpointLabel}`);
    }
    return summary;
  }
  function workflowFamilyArtifactOutputs(workflow: WorkflowRunRecord): WorkflowFamilyArtifactOutput[] {
    const seen = new Set<string>();
    const outputs: WorkflowFamilyArtifactOutput[] = [];
    workflowFamilyRuns(workflow).forEach((entry) => {
      if (entry.runIdentity === workflow.runIdentity || entry.id === workflow.id) {
        return;
      }
      entry.artifacts.forEach((artifact) => {
        const key = `${artifact.filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath: artifact.filePath,
          createdAt: artifact.createdAt,
          sourceWorkflow: entry,
          sourceLabel: entry.summary,
        });
      });
      entry.artifactPaths.forEach((filePath, index) => {
        const key = `${filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath,
          createdAt: entry.updatedAt,
          sourceWorkflow: entry,
          sourceLabel: index === 0 ? entry.summary : `${entry.summary} output ${index + 1}`,
        });
      });
    });
    return outputs
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 4);
  }
  function workflowHistoryArtifactEntries(workflow: WorkflowRunRecord): WorkflowHistoryArtifactEntry[] {
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    const outputs: WorkflowHistoryArtifactEntry[] = [];
    workflowRelevantHistoryRuns(resolved).forEach((entry) => {
      const scopeLabel = workflowLineageScopeLabel(resolved, entry);
      entry.artifacts.forEach((artifact, index) => {
        const key = `${artifact.filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath: artifact.filePath,
          createdAt: artifact.createdAt,
          sourceWorkflow: entry,
          scopeLabel,
          summary: index === 0 ? entry.summary : `${entry.summary} output ${index + 1}`,
        });
      });
      entry.artifactPaths.forEach((filePath, index) => {
        const key = `${filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath,
          createdAt: entry.updatedAt,
          sourceWorkflow: entry,
          scopeLabel,
          summary: index === 0 ? entry.summary : `${entry.summary} output ${index + 1}`,
        });
      });
    });
    return outputs
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 8);
  }
  function workflowCheckpointHistoryEntries(workflow: WorkflowRunRecord): WorkflowCheckpointHistoryEntry[] {
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    const entries: WorkflowCheckpointHistoryEntry[] = [];
    workflowRelevantHistoryRuns(resolved).forEach((entry) => {
      const scopeLabel = workflowLineageScopeLabel(resolved, entry);
      workflowCheckpointActions(entry).forEach((action) => {
        const key = `${entry.runIdentity ?? entry.id}:${action.stepId}:${action.label}`;
        if (seen.has(key)) return;
        seen.add(key);
        entries.push({
          key,
          createdAt: entry.updatedAt,
          stepId: action.stepId,
          kind: action.kind,
          actionLabel: action.label,
          sourceWorkflow: entry,
          scopeLabel,
          draft: action.draft,
          actionHandle: action.actionHandle,
        });
      });
      if (entry.retryFromStepDraft) {
        const failedStep = failedWorkflowStep(entry);
        const stepId = failedStep?.id ?? entry.resumeFromStep ?? "failed_step";
        const key = `${entry.runIdentity ?? entry.id}:${stepId}:retry-step`;
        if (!seen.has(key)) {
          seen.add(key);
          entries.push({
            key,
            createdAt: entry.updatedAt,
            stepId,
            kind: "retry_failed_step",
            actionLabel: "Retry Step",
            sourceWorkflow: entry,
            scopeLabel,
            draft: entry.retryFromStepDraft,
            actionHandle: entry.actionHandle,
          });
        }
      }
    });
    return entries
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 8);
  }
  function workflowLineageEventEntries(workflow: WorkflowRunRecord): WorkflowLineageEventEntry[] {
    const resolved = resolveWorkflowRun(workflow);
    const entries: WorkflowLineageEventEntry[] = [];
    workflowRelevantHistoryRuns(resolved).forEach((entry) => {
      const scopeLabel = workflowLineageScopeLabel(resolved, entry);
      const checkpointDraftByStep = new Map(
        workflowCheckpointActions(entry).map((action) => [action.stepId, action.draft]),
      );
      (entry.timeline ?? []).forEach((timelineEntry) => {
        const failedStep = failedWorkflowStep(entry);
        const timelineStep = timelineEntry.stepId
          ? entry.stepRecords?.find((record) => record.id === timelineEntry.stepId) ?? null
          : null;
        const failureStep = (timelineStep?.status === "failed" ? timelineStep : null) ?? (
          timelineEntry.kind.includes("failed") || timelineEntry.kind.includes("degraded")
            ? failedStep
            : null
        );
        const checkpointStepId = timelineEntry.stepId ?? failureStep?.id ?? null;
        const outputPath = timelineStep?.artifactPaths[0]
          ?? failureStep?.artifactPaths[0]
          ?? (timelineEntry.kind.includes("succeeded") || timelineEntry.kind.includes("degraded")
            ? workflowPrimaryOutputPath(entry)
            : null);
        entries.push({
          key: `${entry.runIdentity ?? entry.id}:${timelineEntry.kind}:${timelineEntry.at}:${timelineEntry.stepId ?? "none"}`,
          createdAt: timelineEntry.at,
          sourceWorkflow: entry,
          scopeLabel,
          timelineEntry,
          failureStep,
          checkpointDraft: checkpointStepId
            ? checkpointDraftByStep.get(checkpointStepId)
              ?? ((failedStep?.id ?? entry.resumeFromStep ?? null) === checkpointStepId
                ? entry.retryFromStepDraft ?? null
                : null)
            : null,
          outputPath,
        });
      });
    });
    return entries
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 10);
  }
  function workflowHistorySummary(workflow: WorkflowRunRecord): string[] {
    const historyRuns = workflowRelevantHistoryRuns(workflow);
    const artifactCount = workflowHistoryArtifactEntries(workflow).length;
    const checkpointHistory = workflowCheckpointHistoryEntries(workflow);
    const checkpointCount = new Set(checkpointHistory.map((entry) => entry.stepId)).size;
    const recoveryPathCount = checkpointHistory.length;
    const lineageEventCount = workflowLineageEventEntries(workflow).length;
    const familyCount = Math.max(workflowFamilyRuns(workflow).length - 1, 0);
    const summary: string[] = [];
    if (familyCount > 0) summary.push(`family ${familyCount + 1}`);
    if (artifactCount > 0) summary.push(`history ${artifactCount} outputs`);
    if (checkpointCount > 0) summary.push(`${checkpointCount} checkpoints`);
    if (recoveryPathCount > checkpointCount) summary.push(`${recoveryPathCount} recovery paths`);
    if (lineageEventCount > 0) summary.push(`${lineageEventCount} lineage events`);
    if (historyRuns.length > 1) summary.push(`${historyRuns.length - 1} related runs`);
    return summary;
  }
  function workflowBranchOriginSummary(workflow: WorkflowRunRecord): string[] {
    const summary: string[] = [];
    const parent = workflow.parentRunIdentity
      ? workflowRunByIdentity.get(workflow.parentRunIdentity)
      : null;
    const familyRuns = workflowFamilyRuns(workflow);
    if (parent) {
      summary.push(`from ${parent.workflowName}`);
    } else if (familyRuns.length > 1) {
      summary.push("root branch");
    }
    if (workflow.resumeCheckpointLabel) {
      summary.push(`checkpoint ${workflow.resumeCheckpointLabel}`);
    } else if (workflow.branchKind) {
      summary.push(workflow.branchKind.replace(/_/g, " "));
    }
    if (typeof workflow.branchDepth === "number") {
      summary.push(`depth ${workflow.branchDepth}`);
    }
    return summary;
  }
  function workflowBranchDebugSummary(workflow: WorkflowRunRecord): string[] {
    const summary = workflowBranchOriginSummary(workflow);
    const bestContinuation = workflowBestContinuationRun(workflow);
    if (bestContinuation) {
      summary.push(
        bestContinuation.runIdentity === workflow.runIdentity
          ? "continue here"
          : `continue ${bestContinuation.workflowName}`,
      );
      summary.push(workflowSupervisionLabel(bestContinuation));
    }
    const latestFailure = workflowFailureLineage(workflow)[0];
    if (latestFailure) {
      summary.push(`latest failure ${latestFailure.summary}`);
    }
    return summary;
  }
  function inspectWorkflowRun(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    setSelectedInspector({ kind: "workflow", workflow: resolveWorkflowRun(workflow) });
  }

  async function loadBoardBoundWorkflowRun(
    workflowRunId: string,
    ownerSessionId: string,
    isCurrentInspection: () => boolean,
    browserReference?: WorkBoardReceiptReference | null,
    calendarReference?: WorkBoardReceiptReference | null,
    partialBinding?: PartialArtifactInspectionBinding,
  ): Promise<{
    job: Record<string, unknown> | null;
    workflow: BoardBoundWorkflowRun | null;
    status?: number;
    browserResultRequested?: boolean;
    browserResult?: BoardBrowserResultPreview | null;
    calendarResultRequested?: boolean;
    calendarResult?: BoardCalendarResultPreview | null;
  }> {
    const browserResultRequested = Boolean(
      browserReference && isBrowserResultReference(browserReference),
    );
    const calendarResultRequested = Boolean(
      calendarReference && isCalendarResultReference(calendarReference),
    );
    const query = browserResultRequested
      ? "?include_browser_result=true"
      : calendarResultRequested
        ? "?include_calendar_result=true"
        : "";
    const result = await fetchCockpitJson(
      `${API_URL}/api/workflows/jobs/${encodeURIComponent(workflowRunId)}${query}`,
      5000,
      () => !isCurrentInspection(),
    );
    if (!isCurrentInspection() || !result.ok) {
      return {
        job: null,
        workflow: null,
        status: result.status,
        browserResultRequested,
        browserResult: null,
        calendarResultRequested,
        calendarResult: null,
      };
    }
    const payload = boardBoundRecord(result.payload);
    const job = boardBoundRecord(payload?.job);
    if (!job || job.job_id !== workflowRunId) {
      return {
        job: null,
        workflow: null,
        status: result.status,
        browserResultRequested,
        browserResult: null,
        calendarResultRequested,
        calendarResult: null,
      };
    }
    if (partialBinding && !partialJobHasExactReceipt(job, partialBinding)) {
      return { job: null, workflow: null, status: result.status };
    }
    const browserResultStatus = job.browser_result_status;
    const browserResult = browserResultRequested && browserResultStatus === "available"
      ? normalizeBoardBrowserResult(job.browser_result, browserReference!)
      : null;
    const calendarResultStatus = job.calendar_result_status;
    const calendarResult = calendarResultRequested && calendarResultStatus === "available"
      ? normalizeBoardCalendarResult(job.calendar_result, calendarReference!)
      : null;
    return {
      job,
      workflow: normalizeBoardBoundWorkflowJob(job, ownerSessionId),
      status: result.status,
      browserResultRequested,
      browserResult,
      calendarResultRequested,
      calendarResult,
    };
  }

  function boardWorkflowEvidenceUnavailable(status?: number): string {
    if (status === 401 || status === 403 || status === 404) {
      return "The task's linked workflow evidence is unavailable for the current authenticated session. Refresh the task and retry.";
    }
    return "Workflow evidence could not be loaded. Refresh workflow evidence and retry.";
  }

  function inspectWorkBoardWorkflowRun(workflowRunId: string, ownerSessionId: string | null) {
    const inspectionGeneration = ++workBoardInspectionGenerationRef.current;
    const isCurrentInspection = () => inspectionGeneration === workBoardInspectionGenerationRef.current;
    setWorkBoardEvidenceStatus("Loading workflow evidence for the task's immutable run link.");
    if (!ownerSessionId) {
      const message = "Task workflow evidence is unavailable because the task's canonical owner session is missing.";
      setWorkBoardEvidenceStatus(message);
      setOperatorStatus(message);
      return;
    }
    focusPane("workflows_pane");
    setOperatorStatus("Loading workflow evidence for the task's immutable run link.");
    void loadBoardBoundWorkflowRun(workflowRunId, ownerSessionId, isCurrentInspection).then(({ workflow, status }) => {
      if (!isCurrentInspection()) return;
      if (!workflow) {
        const message = boardWorkflowEvidenceUnavailable(status);
        setWorkBoardEvidenceStatus(message);
        setOperatorStatus(message);
        return;
      }
      setSelectedInspector({ kind: "workflow", workflow });
      setWorkBoardEvidenceStatus(null);
    }).catch(() => {
      if (!isCurrentInspection()) return;
      const message = "Workflow evidence could not be loaded. Refresh workflow evidence and retry.";
      setWorkBoardEvidenceStatus(message);
      setOperatorStatus(message);
    });
  }
  useEffect(() => {
    const pending = partialPresentation.current;
    if (!pending) return;
    const artifact = selectedInspector?.kind === "artifact" ? selectedInspector.artifact as BoardArtifactRecord : null;
    const key = partialInspectionKey(pending.binding);
    if (pending.current() && visibleSections.inspector && artifact?.partialReceiptBinding
      && partialInspectionKey(artifact.partialReceiptBinding) === key
      && partialReceiptElement.current?.dataset.partialReceipt === key) {
      partialPresentation.current = null;
      pending.resolve({ binding: pending.binding, presented: true });
    } else if (!pending.current() || (artifact && artifact.partialReceiptBinding && partialInspectionKey(artifact.partialReceiptBinding) !== key)) {
      partialPresentation.current = null; pending.resolve(null);
    }
  }, [selectedInspector, visibleSections.inspector, operatorAuth.status, operatorAuth.principalId, operatorAuth.sessionId]);

  async function inspectPartialArtifactReceipt({ binding, signal }: PartialArtifactInspectionRequest): Promise<PartialArtifactInspectionReceipt | null> {
    const inspectionGeneration = ++workBoardInspectionGenerationRef.current;
    partialPresentation.current?.resolve(null); partialPresentation.current = null;
    const current = () => !signal.aborted && cockpitMountedRef.current
      && inspectionGeneration === workBoardInspectionGenerationRef.current
      && currentPartialOwner.current.status === "authenticated"
      && currentPartialOwner.current.principalId === binding.ownerPrincipalId
      && currentPartialOwner.current.sessionId === binding.ownerSessionId;
    if (!current()) return null;
    const output = binding.output;
    setWorkBoardEvidenceStatus("Loading the exact authenticated partial artifact receipt.");
    const reference = { artifact_id: output.artifact_id, content_sha256: output.content_sha256 };
    try {
      const { job, workflow } = await loadBoardBoundWorkflowRun(output.child_job_id, binding.ownerSessionId, current, null, null, binding);
      if (!current()) return null;
      if (!job || !workflow || !partialJobHasExactReceipt(job, binding)) throw Error("Exact partial artifact receipt or child lineage is unavailable.");
      const artifact = resolveWorkBoardArtifact(workflow.artifacts, reference, { ownerSessionId: binding.ownerSessionId, workflowRunId: output.child_job_id });
      if (!artifact || artifact.sizeBytes !== output.size_bytes) throw Error("Exact partial artifact metadata is unavailable.");
      return await new Promise(resolve => {
        const pending = { binding, current, resolve };
        partialPresentation.current = pending;
        const abort = () => { if (partialPresentation.current === pending) partialPresentation.current = null; resolve(null); };
        signal.addEventListener("abort", abort, { once: true });
        pending.resolve = value => { signal.removeEventListener("abort", abort); resolve(value); };
        setSelectedInspector({ kind: "artifact", artifact: { ...artifact, partialReceiptBinding: binding } as BoardArtifactRecord });
        focusPane("inspector_pane");
        setWorkBoardEvidenceStatus(null);
      });
    } catch (error) {
      if (current()) { const message = (error as Error).message; setWorkBoardEvidenceStatus(message); setOperatorStatus(message); }
      return null;
    }
  }

  function inspectWorkBoardArtifact(request: WorkBoardArtifactInspectRequest) {
    const inspectionGeneration = ++workBoardInspectionGenerationRef.current;
    const isCurrentInspection = () => inspectionGeneration === workBoardInspectionGenerationRef.current;
    setWorkBoardEvidenceStatus(null);
    const { reference, ownerSessionId, workflowRunId, parentWorkflowRunId } = request;
    const expectedParentWorkflowRunId = parentWorkflowRunId && parentWorkflowRunId !== workflowRunId
      ? parentWorkflowRunId
      : null;
    if (workflowRunId) {
      if (!ownerSessionId) {
        const message = "Task workflow evidence is unavailable because the task's canonical owner session is missing.";
        setWorkBoardEvidenceStatus(message);
        setOperatorStatus(message);
        return;
      }
      focusPane("workflows_pane");
      setWorkBoardEvidenceStatus("Loading workflow evidence for the task's immutable run link.");
      setOperatorStatus("Loading workflow evidence for the task's immutable run link.");
      void loadBoardBoundWorkflowRun(workflowRunId, ownerSessionId, isCurrentInspection, reference, reference).then(({ job, workflow, status, browserResultRequested, browserResult, calendarResultRequested, calendarResult }) => {
        if (!isCurrentInspection()) return;
        if (!job || !workflow) {
          const message = boardWorkflowEvidenceUnavailable(status);
          setWorkBoardEvidenceStatus(message);
          setOperatorStatus(message);
          return;
        }
        if (expectedParentWorkflowRunId && workflow.parentRunIdentity !== expectedParentWorkflowRunId) {
          const message = "Task child workflow evidence is hidden because its parent does not match the task's immutable run link.";
          setWorkBoardEvidenceStatus(message);
          setOperatorStatus(message);
          return;
        }
        if (!boardBoundJobMatchesReference(job, reference)) {
          const message = "The task's linked artifact is unavailable in the authenticated durable job evidence. Refresh the task and retry.";
          setWorkBoardEvidenceStatus(message);
          setOperatorStatus(message);
          return;
        }
        const artifact = resolveWorkBoardArtifact(workflow.artifacts, reference, { ownerSessionId, workflowRunId });
        if (artifact) {
          const selectedArtifact: BoardArtifactRecord = {
            ...artifact,
            ...(browserResultRequested
              ? { browserResultRequested: true, browserResult: browserResult ?? null }
              : {}),
            ...(calendarResultRequested
              ? { calendarResultRequested: true, calendarResult: calendarResult ?? null }
              : {}),
          };
          setSelectedInspector({ kind: "artifact", artifact: selectedArtifact });
          focusPane("inspector_pane");
        } else {
          setSelectedInspector({ kind: "workflow", workflow });
        }
        setWorkBoardEvidenceStatus(null);
      }).catch(() => {
        if (!isCurrentInspection()) return;
        const message = "Workflow evidence could not be loaded. Refresh workflow evidence and retry.";
        setWorkBoardEvidenceStatus(message);
        setOperatorStatus(message);
      });
      return;
    }

    const artifact = resolveWorkBoardArtifact(artifacts, reference, { ownerSessionId, workflowRunId: null });
    if (artifact) {
      setSelectedInspector({ kind: "artifact", artifact });
      focusPane("inspector_pane");
      setWorkBoardEvidenceStatus(null);
      return;
    }
    focusPane("inspector_pane");
    const message = `Exact task evidence ${reference.file_path ?? reference.target_path ?? reference.artifact_id ?? reference.effect_id ?? "reference"} is not in the current session index. Refresh activity and workflow evidence, then inspect again.`;
    setWorkBoardEvidenceStatus(message);
    setOperatorStatus(message);
  }

  function inspectGuardianInboxArtifact(
    reference: GuardianInboxEvidenceRef,
    preview?: GuardianInboxEvidencePreview,
  ) {
    const currentOwnerSession = operatorAuth.sessionId;
    const ownerSessionId = reference.owner_session_id ?? preview?.owner_session_id ?? currentOwnerSession;
    const contentSha256 = reference.content_sha256 ?? reference.sha256 ?? preview?.sha256 ?? null;
    if (!currentOwnerSession || !ownerSessionId || ownerSessionId !== currentOwnerSession) {
      setOperatorStatus("Guardian evidence is unavailable because its canonical owner session does not match this operator session.");
      return;
    }
    if (preview?.owner_session_id && preview.owner_session_id !== currentOwnerSession) {
      setOperatorStatus("Guardian evidence preview is unavailable because its owner session does not match this operator session.");
      return;
    }
    if (preview?.artifact_id && preview.artifact_id !== reference.artifact_id) {
      setOperatorStatus("Guardian evidence preview is unavailable because its artifact identity does not match the verified reference.");
      return;
    }
    if (preview?.sha256 && contentSha256 && preview.sha256.toLowerCase() !== contentSha256.toLowerCase()) {
      setOperatorStatus("Guardian evidence preview is unavailable because its digest does not match the verified reference.");
      return;
    }
    const artifactId = reference.artifact_id ?? preview?.artifact_id;
    const filePath = reference.file_path ?? preview?.file_path;
    if (!artifactId || !filePath || !contentSha256 || !/^[a-f0-9]{64}$/i.test(contentSha256)) {
      setOperatorStatus("Guardian evidence is unavailable because its verified artifact metadata is incomplete.");
      return;
    }
    const workflowRunId = reference.workflow_run_id ?? preview?.workflow_run_id ?? null;
    const artifact: ArtifactRecord = {
      id: artifactId,
      source: "authenticated guardian inbox evidence",
      filePath,
      sessionId: currentOwnerSession,
      createdAt: reference.last_verified_at ?? new Date().toISOString(),
      summary: preview?.text ?? "Verified Guardian evidence preview unavailable; refresh the inbox detail.",
      artifactType: reference.artifact_type ?? preview?.artifact_type ?? "guardian_evidence",
      producer: "guardian.research-watch.v1",
      runId: workflowRunId,
      contentSha256,
      trustBoundary: {
        owner_session_id: currentOwnerSession,
        workflow_run_id: workflowRunId,
        trust: preview?.trust ?? "verified_metadata_only",
        source: "authenticated_guardian_inbox_detail",
      },
      recoveryHint: preview ? null : "Refresh Guardian evidence details to load the bounded redacted preview.",
    };
    setSelectedInspector({ kind: "artifact", artifact });
    focusPane("inspector_pane");
  }
  async function queueLiveWorkflowResumePlan(
    workflow: WorkflowRunRecord | null | undefined,
    options: {
      action?: string;
      stepId?: string | null;
      actionHandle?: Record<string, unknown> | null;
      fallbackDraft?: string | null;
      fallbackThreadId?: string | null;
      label?: string;
    } = {},
  ) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const label = options.label ?? resolved.workflowName;
    const authority = workflowRecoveryAuthority(resolved);
    if (!authority.allowed) {
      setOperatorStatus(`Live recovery control blocked ${label}: ${authority.reason}.`);
      return;
    }
    if (!resolved.runIdentity) return;
    setOperatorStatus(`Checking live recovery plan for ${label}...`);
    try {
      const action = options.action ?? "resume";
      const actionHandle = options.actionHandle ?? resolved.actionHandle;
      const response = await apiFetch(
        `${API_URL}/api/workflows/runs/${encodeURIComponent(resolved.runIdentity)}/control`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action,
            step_id: options.stepId ?? undefined,
            action_handle: actionHandle && actionHandle.action === action ? actionHandle : undefined,
            target: options.stepId ?? resolved.workflowName,
            owner: "cockpit",
            operator_context: {
              source: "cockpit",
              workflow_name: resolved.workflowName,
              status: resolved.status,
              session_id: resolved.sessionId,
              conversation_id: resolved.sessionId,
              approval_conversation_id: resolved.sessionId,
              thread_id: resolved.threadId,
              owner_principal_id: operatorAuth.principalId,
              approval_owner_principal_id: operatorAuth.principalId,
              approval_owner_operator_session_id: operatorAuth.sessionId,
              operator_session_id: operatorAuth.sessionId,
              approval_id: authority.approval?.id,
              approval_receipt: authority.approval?.approval_receipt,
              workflow_run_identity: resolved.runIdentity,
              goal_id: resolved.goalId,
              goal_revision: resolved.goalRevision,
              criterion_id: resolved.criterionId,
              plan_revision: resolved.planRevision,
              candidate_id: resolved.candidateId,
            },
          }),
        },
      );
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const rawDetail = payload && typeof payload === "object" && "detail" in payload
          ? (payload as { detail?: unknown }).detail
          : null;
        const detail = rawDetail && typeof rawDetail === "object" && !Array.isArray(rawDetail)
          ? String(
            (rawDetail as { message?: unknown; code?: unknown }).message
              ?? (rawDetail as { code?: unknown }).code
              ?? `Could not build a live recovery plan for ${label}`,
          )
          : typeof rawDetail === "string"
            ? rawDetail
            : `Could not build a live recovery plan for ${label}`;
        setOperatorStatus(`Live recovery control refused ${label}: ${detail}`);
        return;
      }
      const plan = payload && typeof payload === "object"
        ? (payload as { resume_plan?: unknown }).resume_plan
        : null;
      const planRecord = plan && typeof plan === "object" && !Array.isArray(plan)
        ? plan as Record<string, unknown>
        : null;
      const returnedActionHandle = planRecord?.action_handle && typeof planRecord.action_handle === "object" && !Array.isArray(planRecord.action_handle)
        ? planRecord.action_handle as Record<string, unknown>
        : null;
      const approvalScope = authority.approval?.approval_scope ?? authority.approval?.approval_context;
      const draft = typeof planRecord?.draft === "string" && planRecord.draft.trim()
        ? redactApprovalText(planRecord.draft, approvalScope)
        : (
          !returnedActionHandle && typeof planRecord?.continue_message === "string" && planRecord.continue_message.trim()
            ? redactApprovalText(planRecord.continue_message, approvalScope)
            : null
        );
      if (!draft) {
        setOperatorStatus(
          returnedActionHandle
            ? `Live recovery control recorded for ${label}`
            : `No recovery draft is available for ${label}`,
        );
        return;
      }
      const threadId = options.fallbackThreadId ?? resolved.threadId ?? resolved.sessionId;
      if (typeof planRecord?.continue_message === "string" && planRecord.continue_message === draft && threadId) {
        await queueThreadDraft(draft, threadId);
      } else {
        queueComposerDraft(draft);
      }
      const checkpointLabel = typeof planRecord?.resume_checkpoint_label === "string"
        ? planRecord.resume_checkpoint_label
        : null;
      setOperatorStatus(
        checkpointLabel
          ? `Loaded live recovery plan for ${label}: ${checkpointLabel}`
          : `Loaded live recovery plan for ${label}`,
      );
    } catch {
      setOperatorStatus(`Could not reach workflow recovery controls for ${label}; no fallback draft was queued.`);
    }
  }
  function continueWorkflowRun(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const approval = approvalForWorkflow(resolved);
    const continueMessage = approval?.resume_message ?? resolved.threadContinueMessage;
    const threadId = approval?.thread_id ?? approval?.session_id ?? resolved.threadId ?? resolved.sessionId;
    void queueLiveWorkflowResumePlan(resolved, {
      action: "resume",
      fallbackDraft: continueMessage ?? undefined,
      fallbackThreadId: threadId,
      label: resolved.workflowName,
    });
  }
  function renderWorkflowCheckpointControls(
    workflow: WorkflowRunRecord,
    scopeLabel: string,
    keyPrefix: string,
  ) {
    const authority = workflowRecoveryAuthority(workflow);
    return workflowCheckpointActions(workflow).map((action) => (
      <button
        key={`${keyPrefix}:${action.stepId}:${action.label}`}
        className="cockpit-feedback-button"
        disabled={!authority.allowed}
        aria-label={`${action.label} from ${scopeLabel} ${workflow.workflowName}`}
        onClick={() => void queueLiveWorkflowResumePlan(workflow, {
          action: action.kind === "retry_failed_step" ? "retry" : "branch",
          stepId: action.stepId,
          actionHandle: action.actionHandle,
          fallbackDraft: action.draft,
          label: `${scopeLabel} ${workflow.workflowName}`,
        })}
      >
        {action.label}
      </button>
    ));
  }
  function renderWorkflowRecoveryControls(
    workflow: WorkflowRunRecord,
    scopeLabel: string,
    keyPrefix: string,
  ) {
    const failedStep = failedWorkflowStep(workflow);
    const authority = workflowRecoveryAuthority(workflow);
    const controls: ReactNode[] = [];
    if (workflow.retryFromStepDraft) {
      controls.push(
        <button
          key={`${keyPrefix}:retry-step`}
          className="cockpit-feedback-button"
          disabled={!authority.allowed}
          aria-label={`Retry step for ${scopeLabel} ${workflow.workflowName}`}
          onClick={() => void queueLiveWorkflowResumePlan(workflow, {
            action: "retry",
            stepId: failedStep?.id ?? workflow.resumeFromStep,
            fallbackDraft: workflow.retryFromStepDraft,
            label: `${scopeLabel} ${workflow.workflowName}`,
          })}
        >
          Retry Step
        </button>,
      );
    }
    if (workflow.replayAllowed === false && workflow.replayRecommendedActions?.length) {
      controls.push(
        <button
          key={`${keyPrefix}:repair-replay`}
          className="cockpit-feedback-button"
          disabled={!authority.allowed}
          aria-label={`Repair replay for ${scopeLabel} ${workflow.workflowName}`}
          onClick={() => void repairWorkflowReplay(workflow)}
        >
          Repair Replay
        </button>,
      );
    }
    if (failedStep?.recoveryActions?.length) {
      controls.push(
        <button
          key={`${keyPrefix}:repair-step:${failedStep.id}`}
          className="cockpit-feedback-button"
          disabled={!authority.allowed}
          aria-label={`Repair step ${failedStep.id} for ${scopeLabel} ${workflow.workflowName}`}
          onClick={() => void runCapabilityActions(readActionList(failedStep.recoveryActions), `${workflow.workflowName} ${failedStep.id}`, workflow)}
        >
          Repair Step
        </button>,
      );
    }
    return controls;
  }
  function buildWorkflowRedirectDraft(workflow: WorkflowRunRecord): string {
    const resolved = resolveWorkflowRun(workflow);
    const parts = [
      `Redirect workflow "${resolved.workflowName}" from its current state.`,
      `Current status: ${resolved.status}.`,
      `Current summary: ${resolved.summary}.`,
    ];
    if (resolved.threadContinueMessage) {
      parts.push("Keep the current thread continuity instead of starting a fresh run.");
    }
    if (resolved.artifactPaths[0]) {
      parts.push(`Consider the latest artifact at "${resolved.artifactPaths[0]}".`);
    }
    return parts.join(" ");
  }
  // Memoized so the entries built from it keep their identity between renders (#1368).
  const recentTrace = useMemo(() => messages
    .filter((message) => message.role === "step" || message.role === "error")
    .slice(-8)
    .reverse(), [messages]);
  const sessionTitleById = useMemo(
    () => Object.fromEntries(sessions.map((item) => [item.id, item.title])),
    [sessions],
  );
  const knownSessionIds = useMemo(
    () => new Set(sessions.map((item) => item.id)),
    [sessions],
  );
  const topGoals = collectGoalTitles(goalTree, 5);
  const runtimeStatus = runtimeReceipt?.status ?? null;
  const runtimeAvailable = runtimeReceipt !== null;
  const effectiveConnectionStatus: ConnectionStatus = connectionStatus === "connected"
    ? "connected"
    : connectionStatus === "connecting" || connectionStatus === "error"
      ? "disconnected"
      : connectionStatus;
  const runtimeRouteLabel = runtimeStatus?.effective_runtime?.route_label
    || runtimeStatus?.effective_runtime?.provider_label
    || runtimeStatus?.provider
    || "unknown";
  const interactiveFabricRoute = runtimeStatus?.model_fabric?.runtime_paths.chat_agent
    ?? runtimeStatus?.model_fabric?.workloads.interactive;
  const actualFabricRoute = interactiveFabricRoute?.succeeded;
  const attemptedFabricRoute = interactiveFabricRoute?.attempted;
  const selectedFabricRoute = interactiveFabricRoute?.selected;
  // A route with no attempts reports persistence "unknown"; that is not a
  // degraded route (#1172). chatFabricRouteDegraded needs attempt evidence.
  const runtimeDegraded = runtimeStatus?.model_fabric?.status === "degraded"
    || chatFabricRouteDegraded(interactiveFabricRoute);
  const runtimeReadinessStatus = runtimeStatus?.effective_runtime?.inference_readiness?.status;
  const runtimeBlocked = runtimeStatus?.effective_runtime?.inference_ready === false
    || runtimeReadinessStatus === "configuration_required";
  const runtimeReadinessDegraded = runtimeReadinessStatus === "degraded";
  // An empty effective model means no slot serves chat (#1189): fall through
  // to the backend's "not configured" label rather than showing nothing.
  const runtimeModelLabel = (
    actualFabricRoute?.model
    || attemptedFabricRoute?.model
    || selectedFabricRoute?.model
    || runtimeStatus?.effective_runtime?.model_label
    || runtimeStatus?.effective_runtime?.model
    || runtimeStatus?.model_label
    || runtimeStatus?.model
    || "unknown"
  )
    .replace(/^openrouter\//, "")
    .replace(/^anthropic\//, "")
    .replace(/[_/-]+/g, " ")
    .toUpperCase();
  const presenceMetadataState = deriveSeraphPresenceMetadataState(
    deepPaneLoadState.presence,
    continuityHasConfirmedPayload,
  );
  const presenceMetadataUnavailable = presenceMetadataState === "unavailable";
  const presenceMetadataStale = presenceMetadataState === "stale";
  // Connections, outside the floating Windows workspace (#1368 slice 7).
  const connectionsDocked = activeSection === "connections" && !advancedWorkspaceOpen;
  // The desktop row reuses the continuity read Connections already makes.
  const connectionsDesktop = {
    status: continuityHasConfirmedPayload ? daemonPresence : null,
    failed: deepPaneLoadState.presence === "stale",
  };
  const isConnectionsCurrent = () => (
    cockpitMountedRef.current && useCockpitLayoutStore.getState().activeSection === "connections"
  );
  const desktopShellMeta = presenceMetadataUnavailable
    ? "presence unknown · alerts unknown"
    : presenceMetadataStale
      ? `last confirmed · ${daemonPresence?.connected ? "linked" : "offline"} · ${desktopNotifications.length} alerts`
      : `${daemonPresence?.connected ? "linked" : "offline"} · ${desktopNotifications.length} alerts`;
  const desktopContinuitySummary = presenceMetadataUnavailable
    ? "presence unknown · bundle unknown · recent unknown"
    : presenceMetadataStale
      ? `presence last confirmed · ${daemonPresence?.connected ? "linked" : "offline"} · bundle last confirmed ${queuedInsights.length} · recent last confirmed ${recentInterventions.length}`
      : `presence ${daemonPresence?.connected ? "linked" : "offline"} · bundle ${queuedInsights.length} · recent ${recentInterventions.length}`;
  const submitDisabled = isAgentBusy || !composer.trim();
  const operatorRunbooks = useMemo(
    () => runbooks,
    [runbooks],
  );
  const allActivityGroups = useMemo(
    () => buildActivityLedgerGroups(activityLedger),
    [activityLedger],
  );
  const visibleActivityGroups = useMemo(
    () => (activityFilter === "all"
      ? allActivityGroups
      : allActivityGroups.filter(
        (group) =>
          group.lead.category === activityFilter
          || group.children.some((child) => child.item?.category === activityFilter),
      )),
    [activityFilter, allActivityGroups],
  );
  const seraphPresenceSnapshot = useMemo(
    () => ({
      connectionStatus: effectiveConnectionStatus,
      metadataState: presenceMetadataState,
      animationState: agentVisual.animationState,
      isAgentBusy,
      pendingApprovalCount: pendingApprovals.length,
      pendingNotificationCount: continuitySummary?.pending_notification_count ?? desktopNotifications.length,
      queuedInsightCount: continuitySummary?.queued_insight_count ?? queuedInsights.length,
      degradedRouteCount: continuitySummary?.degraded_route_count ?? desktopRouteStatuses.filter((route) => route.status !== "ready").length,
      degradedSourceAdapterCount: continuitySummary?.degraded_source_adapter_count ?? continuitySourceAdapters?.summary.degraded_adapter_count ?? 0,
      attentionImportedFamilyCount: continuitySummary?.attention_family_count ?? continuityImportedReach?.summary.attention_family_count ?? 0,
      attentionPresenceSurfaceCount: continuitySummary?.attention_presence_surface_count ?? continuityPresenceSurfaces?.summary.attention_surface_count ?? 0,
      actionableThreadCount: continuitySummary?.actionable_thread_count ?? continuityThreads.length,
      continuityHealth: continuitySummary?.continuity_health ?? null,
      recommendedFocus: continuitySummary?.recommended_focus ?? null,
      recentTraceRole: recentTrace[0]?.role ?? null,
      recentTraceTool: recentTrace.find((message) => message.toolUsed)?.toolUsed ?? null,
      latestResponseRole: latestResponse?.role ?? null,
      ambientState,
      dataQuality: observerState?.data_quality ?? null,
      dataQualityReason: observerState?.data_quality_reason ?? null,
      recentInterventionCount: recentInterventions.length,
      operatorStatus,
    }),
    [
      agentVisual.animationState,
      ambientState,
      effectiveConnectionStatus,
      continuityHasConfirmedPayload,
      presenceMetadataState,
      continuitySummary?.actionable_thread_count,
      continuitySummary?.attention_family_count,
      continuitySummary?.attention_presence_surface_count,
      continuitySummary?.continuity_health,
      continuitySummary?.degraded_route_count,
      continuitySummary?.degraded_source_adapter_count,
      continuitySummary?.pending_notification_count,
      continuitySummary?.queued_insight_count,
      continuitySummary?.recommended_focus,
      continuityImportedReach?.summary.attention_family_count,
      continuityPresenceSurfaces?.summary.attention_surface_count,
      continuitySourceAdapters?.summary.degraded_adapter_count,
      continuityThreads.length,
      desktopNotifications.length,
      desktopRouteStatuses,
      deepPaneLoadState.presence,
      isAgentBusy,
      latestResponse?.role,
      observerState?.data_quality,
      observerState?.data_quality_reason,
      operatorStatus,
      pendingApprovals.length,
      queuedInsights.length,
      recentInterventions.length,
      recentTrace,
    ],
  );
  // Shell status (#1172): one honest summary for the header and its popover.
  const chatRuntimeIdentity = useMemo(
    () => deriveChatRuntimeIdentity(runtimeStatus, runtimeReceipt?.source ?? null),
    [runtimeReceipt?.source, runtimeStatus],
  );
  const shellStatusItems = useMemo<ShellStatusItem[]>(() => {
    const chatItem: ShellStatusItem = {
      id: "chat_model",
      label: "Chat model",
      value: chatRuntimeIdentity.label,
      tone: chatRuntimeIdentity.tone,
      reason: chatRuntimeIdentity.reason
        ?? (chatRuntimeIdentity.lastReceipt ? `Last chat receipt: ${chatRuntimeIdentity.lastReceipt}.` : null),
      source: "/api/runtime/status · effective_runtime",
      action: chatRuntimeIdentity.tone === "ok"
        ? { kind: "settings", label: "Open Settings → Model", section: "model" }
        : chatRuntimeIdentity.tone === "unknown"
          ? { kind: "refresh", label: "Check again" }
          : { kind: "settings", label: "Open Settings → Model", section: "model" },
    };
    return [
      deriveConnectionItem(connectionStatus),
      chatItem,
      derivePolicyItem(toolPolicyMode, mcpPolicyMode, approvalMode, strictModesReason),
      deriveContextItem(observerState?.data_quality ?? null, observerState !== null, observerState?.data_quality_reason ?? null),
      deriveDesktopItem(daemonPresence, presenceMetadataState, deepPaneLoadState.presence === "stale"),
      deriveInterruptionItem(
        observerState?.attention_budget_remaining ?? null,
        observerState !== null,
        presenceMetadataState === "unavailable" ? null : queuedBundleCount,
      ),
      deriveVersionItem(SERAPH_BUILD_ID, runtimeStatus, runtimeReceipt?.source ?? null),
    ];
  }, [
    approvalMode,
    chatRuntimeIdentity,
    connectionStatus,
    daemonPresence,
    deepPaneLoadState.presence,
    mcpPolicyMode,
    observerState,
    presenceMetadataState,
    queuedBundleCount,
    runtimeReceipt?.source,
    runtimeStatus,
    strictModesReason,
    toolPolicyMode,
  ]);
  const shellStatusSummary = useMemo(() => summarizeShellStatus(shellStatusItems), [shellStatusItems]);
  const seraphActivity = useMemo(() => deriveSeraphPresenceState(seraphPresenceSnapshot), [seraphPresenceSnapshot]);

  const handleShellStatusAction = useCallback((action: ShellStatusAction) => {
    if (action.kind === "settings") openSettingsSection(action.section);
    else if (action.kind === "load-presence") void loadPresenceContinuity(() => cockpitMountedRef.current);
    else if (fullCockpitRefreshActive) void refreshCockpit();
    else void refreshShellStatus(() => !cockpitMountedRef.current);
  }, [fullCockpitRefreshActive, loadPresenceContinuity, refreshCockpit, refreshShellStatus]);


  const operatorMacros = useMemo(
    () => savedRunbooks,
    [savedRunbooks],
  );
  const extensionPackagesById = useMemo(
    () => new Map(extensionPackages.map((item) => [item.id, item])),
    [extensionPackages],
  );
  const operatorTriageEntries = useMemo<OperatorTriageEntry[]>(() => {
    const entries: OperatorTriageEntry[] = [];

    pendingApprovals.forEach((approval) => {
      const threadLabel = approval.thread_label
        ?? (approval.thread_id ? sessionTitleById[approval.thread_id] : null)
        ?? (approval.thread_id ? `thread ${approval.thread_id.slice(0, 6)}` : null);
      entries.push({
        id: `approval:${approval.id}`,
        kind: "approval",
        label: `approval: ${approval.tool_name}`,
        detail: `awaiting approval · ${redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}`,
        meta: [approval.risk_level, threadLabel, formatAge(approval.created_at)].filter(Boolean).join(" · "),
        priority: 100,
        threadId: approval.thread_id ?? approval.session_id ?? null,
        continueMessage: approval.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : null,
        approval,
      });
    });

    workflowRunsWithArtifacts.forEach((workflow) => {
      const approval = approvalForWorkflow(workflow);
      const latestBranch = workflowLatestBranchRun(workflow);
      const needsAttention = (
        !!approval
        || workflow.status === "running"
        || workflow.status === "awaiting_approval"
        || workflow.status === "failed"
        || workflow.status === "degraded"
        || workflow.replayAllowed === false
        || workflow.checkpointContextAvailable === true
        || latestBranch !== null
      );
      if (!needsAttention) return;

      let priority = 78;
      if (approval) priority = 96;
      else if (workflow.status === "running") priority = 92;
      else if (workflow.status === "awaiting_approval") priority = 90;
      else if (workflow.status === "failed" || workflow.status === "degraded") priority = 88;
      else if (workflow.replayAllowed === false) priority = 82;

      const threadLabel = workflow.threadLabel
        ?? (workflow.threadId ? sessionTitleById[workflow.threadId] : null)
        ?? (workflow.threadId ? `thread ${workflow.threadId.slice(0, 6)}` : null);
      entries.push({
        id: `workflow:${workflow.id}`,
        kind: "workflow",
        label: `workflow ${formatContinuityLabel(workflow.status)}: ${workflow.workflowName}`,
        detail: `${formatContinuityLabel(workflow.status)} · ${workflow.summary}`,
        meta: [
          workflowSupervisionLabel(workflow),
          approval ? "approval waiting" : null,
          latestBranch ? `latest branch ${latestBranch.workflowName}` : null,
          threadLabel,
          formatAge(workflow.updatedAt),
        ].filter(Boolean).join(" · "),
        priority,
        threadId: approval?.thread_id ?? approval?.session_id ?? workflow.threadId ?? workflow.sessionId ?? null,
        continueMessage: approval?.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : workflow.threadContinueMessage ?? null,
        workflow,
      });
    });

    queuedInsights.forEach((item) => {
      const threadLabel = item.thread_label
        ?? (item.thread_id ? sessionTitleById[item.thread_id] : null)
        ?? (item.thread_id ? `thread ${item.thread_id.slice(0, 6)}` : "ambient queue");
      entries.push({
        id: `queued:${item.id}`,
        kind: "queued",
        label: `queued: ${item.intervention_type}`,
        detail: `queued follow-up · ${item.content_excerpt}`,
        meta: [
          item.continuation_mode ? formatContinuityLabel(item.continuation_mode) : "queued",
          threadLabel,
          formatAge(item.created_at),
        ].filter(Boolean).join(" · "),
        priority: 84,
        threadId: item.thread_id ?? item.session_id ?? null,
        continueMessage: item.resume_message ?? `Follow up on this deferred guardian item: ${item.content_excerpt}`,
      });
    });

    desktopRouteStatuses
      .filter((route) => route.status !== "ready")
      .forEach((route) => {
        entries.push({
          id: `reach:${route.route}`,
          kind: "reach",
          label: `reach: ${route.label}`,
          detail: `${formatContinuityLabel(route.status)} · ${route.summary}`,
          meta: [
            formatContinuityLabel(route.status),
            route.selected_transport ? `via ${formatContinuityLabel(route.selected_transport)}` : null,
            route.repair_hint,
          ].filter(Boolean).join(" · "),
          priority: route.status === "unavailable" ? 86 : 72,
          route,
        });
      });

    continuityRecoveryActions
      .filter((action) => (
        action.kind === "source_adapter_repair"
        || action.kind === "imported_reach_attention"
        || action.kind === "presence_repair"
        || action.kind === "presence_follow_up"
      ))
      .forEach((action) => {
        const followUpBlocked = action.kind === "presence_follow_up" && isPresenceReachBlocked(action);
        entries.push({
          id: `recovery:${action.id}`,
          kind: "reach",
          label: `reach: ${action.label}`,
          detail: `${formatContinuityLabel(action.status)} · ${action.detail}`,
          meta: [
            formatContinuityLabel(action.surface),
            ...continuityBoundaryParts(action),
            followUpBlocked ? "follow-up blocked" : null,
            action.repair_hint,
          ].filter(Boolean).join(" · "),
          priority: action.kind === "source_adapter_repair"
            ? 80
            : action.kind === "presence_repair"
              ? 76
              : action.kind === "presence_follow_up"
                ? 73
                : 74,
          repairDraft: followUpBlocked
            ? undefined
            : action.kind === "presence_follow_up"
            ? (action.continue_message ?? `Plan follow-up for ${action.label.toLowerCase()}: ${action.detail}`)
            : `Review ${action.label.toLowerCase()}: ${action.detail}${action.repair_hint ? ` Repair hint: ${action.repair_hint}` : ""}`,
          draftActionLabel: action.kind === "presence_follow_up" ? "follow-up" : "repair",
          recoveryAction: action,
        });
      });

    return entries
      .sort((left, right) => right.priority - left.priority || left.label.localeCompare(right.label))
      .slice(0, 8);
  }, [
    continuityRecoveryActions,
    desktopRouteStatuses,
    pendingApprovals,
    queuedInsights,
    sessionTitleById,
    workflowRunsWithArtifacts,
  ]);
  // The evidence entries read only the newest trace message. Chat messages are never
  // mutated in place, so keying on that message (not the whole trace) is exact and keeps
  // the entries stable across unrelated chat messages (#1368).
  const latestRecentTrace = recentTrace[0];
  const operatorEvidenceEntries = useMemo<OperatorEvidenceEntry[]>(() => {
    const entries: OperatorEvidenceEntry[] = [];
    const latestArtifactEvidence = [...artifacts]
      .sort((left, right) => new Date(right.createdAt).getTime() - new Date(left.createdAt).getTime())
      .map((artifact) => ({ artifact, lineage: resolveArtifactLineage(artifact) }))[0] ?? null;
    if (latestArtifactEvidence) {
      const { artifact, lineage } = latestArtifactEvidence;
      const workflowWithArtifact = lineage.sourceWorkflow;
      const threadLabel = workflowWithArtifact
        ? workflowWithArtifact.threadLabel
          ?? (workflowWithArtifact.threadId ? sessionTitleById[workflowWithArtifact.threadId] : null)
          ?? (workflowWithArtifact.threadId ? `thread ${workflowWithArtifact.threadId.slice(0, 6)}` : null)
        : null;
      entries.push({
        id: `artifact:${artifact.id}`,
        kind: "artifact",
        label: `artifact: ${artifact.filePath}`,
        detail: workflowWithArtifact
          ? `${workflowWithArtifact.workflowName} · ${formatContinuityLabel(workflowWithArtifact.status)} · ${artifact.summary}`
          : `${lineage.ambiguous ? "source ambiguous" : "source unresolved"} · ${artifact.summary}`,
        meta: [
          artifact.source,
          lineage.ambiguous ? "source ambiguous" : !workflowWithArtifact ? "source unresolved" : null,
          threadLabel,
          formatAge(artifact.createdAt),
        ].filter(Boolean).join(" · "),
        sortKey: new Date(artifact.createdAt).getTime(),
        threadId: workflowWithArtifact?.threadId ?? workflowWithArtifact?.sessionId ?? artifact.sessionId ?? null,
        artifact,
        workflow: workflowWithArtifact ?? undefined,
      });
    }

    const latestTrace = latestRecentTrace;
    if (latestTrace) {
      const relatedAudit = auditEvents.find((event) => event.tool_name === latestTrace.toolUsed) ?? null;
      entries.push({
        id: `trace:${latestTrace.id}`,
        kind: "trace",
        label: `trace: ${latestTrace.toolUsed ?? labelForRole(latestTrace)}`,
        detail: latestTrace.content,
        meta: [
          latestTrace.stepNumber != null ? `step ${latestTrace.stepNumber}` : null,
          relatedAudit?.summary ?? null,
          formatAge(latestTrace.timestamp),
        ].filter(Boolean).join(" · "),
        sortKey: latestTrace.timestamp,
        trace: latestTrace,
        audit: relatedAudit,
      });
    }

    const approval = pendingApprovals[0] ?? null;
    if (approval) {
      const threadLabel = approval.thread_label
        ?? (approval.thread_id ? sessionTitleById[approval.thread_id] : null)
        ?? (approval.thread_id ? `thread ${approval.thread_id.slice(0, 6)}` : null);
      entries.push({
        id: `approval-context:${approval.id}`,
        kind: "approval",
        label: `approval context: ${approval.tool_name}`,
        detail: `approval context · ${redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}`,
        meta: [
          approval.risk_level,
          approval.extension_action ? `extension ${approval.extension_action}` : null,
          threadLabel,
          formatAge(approval.created_at),
        ].filter(Boolean).join(" · "),
        sortKey: new Date(approval.created_at).getTime(),
        threadId: approval.thread_id ?? approval.session_id ?? null,
        continueMessage: approval.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : null,
        approval,
      });
    }

    return entries
      .sort((left, right) => right.sortKey - left.sortKey || left.label.localeCompare(right.label))
      .slice(0, 3);
  }, [
    // resolveArtifactLineage reads the lineage runs and both run indexes (#1368).
    artifactLineageRunsWithArtifacts,
    auditEvents,
    artifacts,
    latestRecentTrace,
    pendingApprovals,
    sessionTitleById,
    workflowRunById,
    workflowRunByIdentity,
  ]);
  const operatorWorkflowEntries = useMemo<OperatorWorkflowEntry[]>(() => {
    const seen = new Set<string>();
    return workspaceWorkflowRunsWithArtifacts
      .map((workflow) => resolveWorkflowRun(workflow))
      .filter((workflow) => {
        const key = workflow.runIdentity ?? workflow.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .map((workflow) => {
        const latestBranch = workflowLatestBranchRun(workflow);
        const bestContinuation = workflowBestContinuationRun(workflow);
        const latestFailure = workflowLatestFailureContext(workflow);
        const outputPath = workflowPrimaryOutputPath(workflow);
        const threadLabel = workflow.threadLabel
          ?? (workflow.threadId ? sessionTitleById[workflow.threadId] : null)
          ?? (workflow.threadId ? `thread ${workflow.threadId.slice(0, 6)}` : null);
        const historySummary = workflowHistorySummary(workflow);
        const branchSummary = workflowBranchDebugSummary(workflow);
        let priority = 50;
        if ((workflow.pendingApprovalCount ?? 0) > 0) priority = 98;
        else if (workflow.status === "running") priority = 94;
        else if (workflow.status === "awaiting_approval") priority = 92;
        else if (workflow.status === "failed" || workflow.status === "degraded") priority = 90;
        else if (latestBranch) priority = 82;
        else if (historySummary.length > 0) priority = 76;
        else if (outputPath) priority = 68;
        return {
          id: `supervision:${workflow.id}`,
          label: `workflow: ${workflow.workflowName}`,
          detail: `${workflowSupervisionLabel(workflow)} · ${workflow.summary}`,
          meta: [threadLabel, formatAge(workflow.updatedAt)].filter(Boolean).join(" · "),
          priority,
          threadId: workflow.threadId ?? workflow.sessionId ?? null,
          workflow,
          latestBranch,
          bestContinuation,
          latestFailure,
          outputPath,
          historySummary: historySummary.join(" · "),
          branchSummary: branchSummary.join(" · "),
        };
      })
      .sort((left, right) => (
        right.priority - left.priority
        || compareWorkflowRunsNewestFirst(left.workflow, right.workflow)
        || left.label.localeCompare(right.label)
      ))
      .slice(0, 8);
    // workflowBestContinuationRun also reads the approval and sign-in state.
  }, [operatorAuth, pendingApprovals, sessionId, sessionTitleById, workspaceWorkflowRunsWithArtifacts]);
  const primaryTriageEntry = operatorTriageEntries[0] ?? null;
  const primaryApprovalTriageEntry = operatorTriageEntries.find((entry) => entry.approval) ?? null;
  const primaryWorkflowTriageEntry = operatorTriageEntries.find((entry) => entry.workflow) ?? null;
  const primaryEvidenceEntry = operatorEvidenceEntries[0] ?? null;
  const primaryWorkflowSupervisionEntry = operatorWorkflowEntries[0] ?? null;
  const m7PrimaryWorkflow = operatorTriageEntries.find((entry) => (
    entry.workflow
    && ["awaiting_approval", "degraded", "failed"].includes(entry.workflow.status)
  ))?.workflow
    ?? primaryWorkflowTriageEntry?.workflow
    ?? primaryWorkflowSupervisionEntry?.workflow
    ?? workflowRunsWithArtifacts.find((workflow) => ["running", "awaiting_approval", "degraded", "failed"].includes(workflow.status))
    ?? workflowRunsWithArtifacts[0]
    ?? null;
  const currentGoalLoop = currentGoal && goalLoopGoalId === currentGoal.id ? goalLoop : null;
  const latestGoalReceipt = currentGoalLoop?.receipts?.[0] ?? null;
  // Keep the existing operator-triage candidate visible, but require the
  // identity helper below to prove that it belongs to this goal before any
  // effectful control can be exposed.
  const outcomeWorkflow = m7PrimaryWorkflow;
  const outcomeBindingState = outcomeWorkflow
    ? goalWorkflowBindingState({
      activeGoalCount: activeGoalsForCockpit.length,
      goalId: currentGoal?.id,
      goalRevision: currentGoal?.revision ?? currentGoalLoop?.goal.revision,
      criterionId: currentGoalLoop?.criterion?.criterion_id ?? currentGoal?.success_criterion?.criterion_id,
      planRevision: latestGoalReceipt?.plan_revision ?? null,
      candidateId: latestGoalReceipt?.candidate_id ?? null,
      workflowGoalId: outcomeWorkflow.goalId,
      workflowGoalRevision: outcomeWorkflow.goalRevision,
      workflowCriterionId: outcomeWorkflow.criterionId,
      workflowPlanRevision: outcomeWorkflow.planRevision,
      workflowCandidateId: outcomeWorkflow.candidateId,
    })
    : activeGoalsForCockpit.length > 1 ? "ambiguous" : currentGoal ? "unlinked" : null;
  const outcomeBindingUnavailableReason = outcomeBindingState === "stale"
    ? "Workflow metadata is from a different goal revision; refresh before acting."
    : outcomeBindingState === "ambiguous"
      ? "Goal/workflow metadata is ambiguous; inspect the matching identifiers before acting."
      : outcomeBindingState === "unlinked"
        ? "The workflow is not linked to the current goal; consequential controls are locked."
        : null;
  const goalOutcomeState: OutcomeCockpitState = (() => {
    if (!currentGoal) {
      if (activeGoalsForCockpit.length > 1) return "partial_metadata";
      return goalTree.length === 0 && loadingGoals ? "loading" : "empty";
    }
    if (loadingGoals || goalLoopLoading) return "loading";
    if (goalLoopError) {
      if (goalLoopError.code === "stale_goal_revision") return "stale";
      if (goalLoopError.status === 401 || goalLoopError.status === 403 || goalLoopError.code === "authentication_required") return "unauthorized";
      if (goalLoopError.status === 503 || goalLoopError.status === 0) return "degraded";
      return goalLoopError.status === 502 ? "partial_metadata" : "failed";
    }
    if (!currentGoalLoop || currentGoalLoop.goal.revision !== (currentGoal.revision ?? currentGoalLoop.goal.revision)) return "partial_metadata";
    if (
      latestGoalReceipt?.goal_revision != null
      && latestGoalReceipt.goal_revision !== currentGoalLoop.goal.revision
    ) return "stale";
    if (
      latestGoalReceipt
      && latestGoalReceipt.goal_id !== currentGoal.id
    ) return "stale";
    if (
      latestGoalReceipt
      && (!latestGoalReceipt.goal_id || latestGoalReceipt.goal_revision == null || !latestGoalReceipt.criterion_id)
    ) return "partial_metadata";
    if (!currentGoalLoop.criterion) return "partial_metadata";
    return outcomeStateForReceipt(latestGoalReceipt, true, currentGoal.status);
  })();
  const workflowLoadState = deepPaneLoadState.workflows;
  const workOutcomeState: OutcomeCockpitState = (() => {
    if (workflowLoadState === "loading") return "loading";
    if (workflowLoadState === "stale") return "stale";
    if (workflowLoadState === "failed") return "degraded";
    if (workflowLoadState === "idle") return "partial_metadata";
    if (!outcomeWorkflow) return "empty";
    if (outcomeBindingState && outcomeBindingState !== "matched") return "partial_metadata";
    if (outcomeWorkflow.status === "awaiting_approval") return "awaiting_approval";
    if (outcomeWorkflow.status === "failed") return "failed";
    if (outcomeWorkflow.status === "degraded") return "degraded";
    if (outcomeWorkflow.status === "denied") return "blocked";
    if (outcomeWorkflow.status === "succeeded" || outcomeWorkflow.status === "approved") return "recovered";
    return "active";
  })();
  const outcomeFailedStep = outcomeWorkflow ? failedWorkflowStep(outcomeWorkflow) : null;
  const outcomeCheckpoint = outcomeWorkflow
    ? workflowCheckpointActions(outcomeWorkflow).find((action) => action.kind !== "retry_failed_step") ?? null
    : null;
  const outcomeApproval = outcomeWorkflow ? approvalForWorkflow(outcomeWorkflow) : null;
  const outcomeApprovalActionState = outcomeApproval ? approvalState[outcomeApproval.id] ?? null : null;
  const approvalAuthorityReady = isApprovalAuthorityReady(
    outcomeApproval,
    operatorAuth,
    approvalLoadState,
  ) && outcomeBindingState === "matched";
  const outcomeRecoveryAuthority = outcomeWorkflow ? workflowRecoveryAuthority(outcomeWorkflow) : null;
  const recoveryAuthorityReady = Boolean(outcomeRecoveryAuthority?.allowed);
  const approvalOutcomeState: OutcomeCockpitState = (() => {
    if (!outcomeApproval) {
      return approvalLoadState === "loading"
        ? "loading"
        : approvalLoadState === "stale" ? "stale" : "empty";
    }
    if (approvalLoadState !== "ready") return approvalLoadState;
    if (outcomeBindingState && outcomeBindingState !== "matched") return "partial_metadata";
    const status = outcomeApproval.status.toLowerCase();
    if (!approvalAuthorityReady || status === "unauthorized" || status === "forbidden") return "unauthorized";
    if (["expired", "stale", "revoked"].includes(status)) return "stale";
    if (status === "blocked") return "blocked";
    if (outcomeApprovalActionState?.toLowerCase().includes("fail")) return "failed";
    return "awaiting_approval";
  })();
  const routeReadiness = runtimeStatus?.effective_runtime?.inference_readiness;
  const routeOutcomeState: OutcomeCockpitState = !runtimeAvailable
    ? "partial_metadata"
    : runtimeReceipt?.source === "retained"
      ? "stale"
      : runtimeBlocked
        ? "blocked"
        : runtimeDegraded || runtimeReadinessDegraded
          ? "degraded"
          : runtimeStatus?.effective_runtime ? "active" : "partial_metadata";
  const outcomeRoute: OutcomeRouteSummary = {
    state: routeOutcomeState,
    provider: runtimeStatus?.effective_runtime?.provider_label ?? runtimeStatus?.provider ?? "unknown",
    model: runtimeModelLabel,
    route: runtimeStatus?.effective_runtime?.route_label ?? runtimeRouteLabel,
    upstream: actualFabricRoute
      ? `${actualFabricRoute.profile_id} · receipt persisted`
      : attemptedFabricRoute
        ? `${attemptedFabricRoute.profile_id} · ${attemptedFabricRoute.outcome}`
        : selectedFabricRoute?.profile_id ?? runtimeStatus?.effective_runtime?.active_profile ?? null,
    egress: routeReadiness?.cloud_egress ?? "unknown",
    queue: runtimeStatus?.effective_runtime?.queue_status_endpoint ? "status endpoint advertised" : "queue status unavailable",
    detail: runtimeBlocked
      ? [
        "Runtime readiness is blocked by the backend; unrelated cockpit controls remain available.",
        routeReadiness?.reasons?.length ? `reason ${routeReadiness.reasons.join(", ")}` : null,
      ].filter(Boolean).join(" ")
      : routeReadiness?.status && routeReadiness.status !== "ready"
        ? `Runtime readiness: ${routeReadiness.status.replace(/_/g, " ")}`
        : runtimeStatus?.effective_runtime?.summary_label ?? null,
  };
  const outcomeGoal: OutcomeGoalSummary | null = currentGoal
    ? {
      id: currentGoal.id,
      title: currentGoal.title,
      status: currentGoal.status,
      state: goalOutcomeState,
      revision: currentGoal.revision ?? currentGoalLoop?.goal.revision ?? null,
      progress: currentGoal.progress ?? null,
      criterionId: currentGoalLoop?.criterion?.criterion_id ?? currentGoal.success_criterion?.criterion_id ?? null,
      criterionSummary: currentGoalLoop?.criterion?.description ?? currentGoal.success_criterion?.description ?? null,
      latestExecution: latestGoalReceipt?.execution_status ?? null,
      latestVerification: latestGoalReceipt?.verification ?? null,
      latestUsefulness: latestGoalReceipt?.usefulness ?? null,
      latestLearning: latestGoalReceipt?.learning ?? null,
    }
    : null;
  const outcomeWork: OutcomeWorkSummary | null = outcomeWorkflow
    ? {
      id: outcomeWorkflow.id,
      label: outcomeWorkflow.workflowName,
      status: outcomeWorkflow.status,
      state: workOutcomeState,
      summary: outcomeWorkflow.summary,
      updatedAt: outcomeWorkflow.updatedAt,
      stepLabel: outcomeWorkflow.resumeFromStep
        ?? outcomeWorkflow.stepRecords?.find((step) => step.status !== "succeeded")?.id
        ?? outcomeWorkflow.resumeCheckpointLabel
        ?? null,
      artifactLabel: outcomeWorkflow.artifacts[0]?.filePath ?? outcomeWorkflow.artifactPaths[0] ?? null,
      threadLabel: outcomeWorkflow.threadLabel ?? outcomeWorkflow.threadId ?? outcomeWorkflow.sessionId ?? null,
      nextAction: outcomeApproval
        ? `Review approval for ${outcomeApproval.tool_name}`
        : outcomeBindingUnavailableReason
          ? outcomeBindingUnavailableReason
        : outcomeFailedStep
          ? `Inspect failed step ${outcomeFailedStep.id}`
          : outcomeWorkflow.status === "running"
            ? "Monitor backend run"
            : workflowCanContinue(outcomeWorkflow)
              ? `Continue ${outcomeWorkflow.resumeCheckpointLabel ?? "from the recorded checkpoint"}`
              : "Inspect backend receipt",
      recoveryHint: outcomeBindingUnavailableReason
        ?? outcomeWorkflow.approvalRecoveryMessage
        ?? outcomeFailedStep?.recoveryHint
        ?? outcomeWorkflow.resumeCheckpointLabel
        ?? null,
      canInspect: true,
      canContinue: recoveryAuthorityReady && workflowCanContinue(outcomeWorkflow),
      canRetry: recoveryAuthorityReady && Boolean(outcomeWorkflow.retryFromStepDraft),
      canBranch: recoveryAuthorityReady && Boolean(outcomeCheckpoint),
    }
    : null;
  const approvalScopeRecord = outcomeApproval?.approval_scope && typeof outcomeApproval.approval_scope === "object"
    ? outcomeApproval.approval_scope
    : outcomeApproval?.approval_context && typeof outcomeApproval.approval_context === "object"
      ? outcomeApproval.approval_context
      : null;
  const approvalScopeLabels = outcomeApproval
    ? [
      ...(outcomeApproval.lifecycle_boundaries ?? []),
      ...displayApprovalScopeTarget(approvalScopeRecord),
      typeof outcomeApproval.goal_revision === "number" ? `goal revision ${outcomeApproval.goal_revision}` : null,
      typeof outcomeApproval.plan_revision === "number" ? `plan revision ${outcomeApproval.plan_revision}` : null,
    ].filter((value): value is string => Boolean(value))
    : [];
  const approvalBoundRevision = typeof outcomeApproval?.goal_revision === "number"
    ? `goal ${outcomeApproval.goal_revision}`
    : typeof outcomeApproval?.plan_revision === "number"
      ? `plan ${outcomeApproval.plan_revision}`
      : typeof approvalScopeRecord?.goal_revision === "number"
        ? `goal ${approvalScopeRecord.goal_revision}`
        : typeof approvalScopeRecord?.plan_revision === "number" ? `plan ${approvalScopeRecord.plan_revision}` : null;
  const outcomeApprovalSummary: OutcomeApprovalSummary | null = outcomeApproval
    ? {
      id: outcomeApproval.id,
      toolLabel: [outcomeApproval.extension_display_name, outcomeApproval.extension_action].filter(Boolean).join(" · ") || outcomeApproval.tool_name,
      summary: redactApprovalText(
        outcomeApproval.summary,
        outcomeApproval.approval_scope ?? outcomeApproval.approval_context,
      ),
      riskLevel: outcomeApproval.risk_level,
      state: approvalOutcomeState,
      createdAt: outcomeApproval.created_at,
      actionStatus: outcomeApprovalActionState,
      scope: approvalScopeLabels,
      permissions: [...new Set([
        ...approvalPermissionLabels(outcomeApproval.permissions),
        ...normalizeApprovalPermissionList(outcomeApproval.required_permissions),
      ])],
      localHostExecutionRequired: isLocalHostExecutionApproval(outcomeApproval),
      threadLabel: outcomeApproval.thread_label ?? outcomeApproval.thread_id ?? outcomeApproval.session_id ?? null,
      authorized: approvalAuthorityReady,
      ownerPrincipal: redactIdentifier(outcomeApproval.approval_owner_principal_id),
      ownerSession: redactIdentifier(outcomeApproval.approval_owner_operator_session_id),
      ownerSource: outcomeApproval.approval_owner_source ?? outcomeApproval.approval_source ?? "unavailable",
      ownerExpiry: String(
        outcomeApproval.approval_owner_expires_at
          ?? outcomeApproval.expires_at
          ?? outcomeApproval.approval_expires_at
          ?? outcomeApproval.decision_expires_at
          ?? "",
      ) || null,
      approvalExpiry: String(
        outcomeApproval.expires_at
          ?? outcomeApproval.approval_expires_at
          ?? outcomeApproval.decision_expires_at
          ?? outcomeApproval.approval_owner_expires_at
          ?? "",
      ) || null,
      boundRevision: approvalBoundRevision,
    }
    : null;
  const latestArtifact = [...artifacts]
    .sort((left, right) => new Date(right.createdAt).getTime() - new Date(left.createdAt).getTime())[0] ?? null;
  const latestGuardianDossier = [...artifacts]
    .filter((artifact) => (
      artifact.artifactType === "guardian_decision_dossier"
      && Boolean(artifact.contentSha256)
      && (!sessionId || !artifact.sessionId || artifact.sessionId === sessionId)
    ))
    .sort((left, right) => new Date(right.createdAt).getTime() - new Date(left.createdAt).getTime())[0] ?? null;
  const githubConnectionReady = Boolean(
    githubConnection
    && githubConnection.mode === "active"
    && githubConnection.credential_configured === true
    && githubConnection.repository
    && githubConnection.revision,
  );

  async function prepareGitHubFollowthrough(action: "create_issue" | "create_comment") {
    if (!operatorAuth.principalId || !operatorAuth.sessionId || operatorAuth.status !== "authenticated") {
      setOperatorStatus("GitHub publication is blocked until the authenticated operator session is current.");
      return;
    }
    const connection = githubConnection ?? await loadGithubConnection();
    const connectionReady = Boolean(
      connection
      && connection.mode === "active"
      && connection.credential_configured === true
      && connection.repository
      && connection.revision,
    );
    if (!connectionReady || !connection?.revision) {
      setOperatorStatus("GitHub publication is blocked: configure an active repository connection and vault credential first.");
      return;
    }
    if (!currentGoal || !latestGuardianDossier?.contentSha256) {
      setOperatorStatus("GitHub publication is blocked: a verified guardian dossier for the current goal is required.");
      return;
    }
    const goalRevision = currentGoal.revision ?? currentGoalLoop?.goal.revision ?? null;
    if (!goalRevision || !sessionId) {
      setOperatorStatus("GitHub publication is blocked: the current goal/session binding is incomplete.");
      return;
    }
    const suggestedBody = [
      `Goal: ${currentGoal.title}`,
      latestGuardianDossier.summary,
    ].filter(Boolean).join("\n\n").slice(0, 19_500);
    const body = typeof window !== "undefined"
      ? window.prompt("Review the exact public GitHub text before preparing approval.", suggestedBody)
      : null;
    if (!body?.trim()) {
      setOperatorStatus("GitHub publication preparation cancelled before any network write.");
      return;
    }
    const title = action === "create_issue"
      ? (typeof window !== "undefined" ? window.prompt("Review the GitHub issue title.", currentGoal.title.slice(0, 200)) : null)
      : null;
    if (action === "create_issue" && !title?.trim()) {
      setOperatorStatus("GitHub issue preparation cancelled before any network write.");
      return;
    }
    let issueNumber: number | undefined;
    if (action === "create_comment") {
      const rawIssueNumber = typeof window !== "undefined" ? window.prompt("Enter the existing GitHub issue or PR number.") : null;
      issueNumber = rawIssueNumber ? Number.parseInt(rawIssueNumber, 10) : NaN;
      if (!Number.isSafeInteger(issueNumber) || issueNumber <= 0) {
        setOperatorStatus("GitHub comment preparation cancelled: a positive issue/PR number is required.");
        return;
      }
    }
    setOperatorStatus("Preparing the exact GitHub preview; no publication request is sent yet…");
    try {
      const response = await apiFetch(`${API_URL}/api/capabilities/github/prepare`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          conversation_id: sessionId,
          goal_id: currentGoal.id,
          goal_revision: goalRevision,
          dossier_artifact_id: latestGuardianDossier.id,
          dossier_sha256: latestGuardianDossier.contentSha256,
          connection_revision: connection.revision,
          action,
          title: action === "create_issue" ? title?.trim() : undefined,
          body: body.trim(),
          issue_number: action === "create_comment" ? issueNumber : undefined,
          idempotency_key: typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
            ? crypto.randomUUID()
            : `00000000-0000-4000-8000-${Date.now().toString(16).padStart(12, "0").slice(-12)}`,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" && "detail" in payload
          ? (payload as { detail?: unknown }).detail
          : null;
        setOperatorStatus(`GitHub preview refused: ${typeof detail === "string" ? detail : "the bound dossier or connection is stale"}.`);
        return;
      }
      const next = normalizeGitHubFollowthrough(payload, true);
      if (!next) {
        setOperatorStatus("GitHub preview returned incomplete metadata; no publication action is enabled.");
        return;
      }
      if (next.approvalId && pendingApprovals.some((approval) => approval.id === next.approvalId)) {
        next.approvalStatus = "pending";
      }
      setGithubFollowthrough(next);
      setOperatorStatus("GitHub preview is ready in the approval queue. Review the exact text and approve it there.");
      await refreshCockpit();
    } catch {
      setOperatorStatus("GitHub preview could not be prepared; no publication request was sent.");
    }
  }

  async function refreshGitHubJob(jobId: string, path: "" | "/execute" | "/cancel" | "/reconcile" | "/close-capacity", body?: Record<string, unknown>, currentScope?: () => boolean) {
    if (!operatorAuth.sessionId || (currentScope && !currentScope())) return;
    const controller = new AbortController();
    const closeTimer = path === "/close-capacity" ? setTimeout(() => controller.abort(), 15000) : null;
    try {
      const response = await apiFetch(`${API_URL}/api/capabilities/github/jobs/${encodeURIComponent(jobId)}${path}`, {
        method: path ? "POST" : "GET",
        headers: path ? { "Content-Type": "application/json" } : undefined,
        body: path ? JSON.stringify(body ?? {}) : undefined,
        signal: controller.signal,
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" && "detail" in payload
          ? (payload as { detail?: unknown }).detail
          : null;
        setOperatorStatus(`GitHub follow-through refused: ${typeof detail === "string" ? detail : "the current job state is stale"}.`);
        return;
      }
      if (currentScope && !currentScope()) return;
      const next = normalizeGitHubFollowthrough(payload, githubConnectionReady);
      if (next) {
        setGithubFollowthrough((current) => ({
          ...next,
          approvalStatus: current?.approvalStatus ?? next.approvalStatus,
        }));
      }
      await refreshCockpit();
      return next;
    } catch {
      setOperatorStatus("GitHub follow-through status is temporarily unavailable; inspect the durable job before acting again.");
    } finally {
      if (closeTimer !== null) clearTimeout(closeTimer);
    }
  }

  async function executeGitHubFollowthrough() {
    const jobId = githubFollowthrough?.jobId;
    if (!jobId) return;
    setOperatorStatus("Resuming the approved GitHub publication…");
    await refreshGitHubJob(jobId, "/execute");
  }

  async function cancelGitHubFollowthrough() {
    const jobId = githubFollowthrough?.jobId;
    if (!jobId) return;
    setOperatorStatus("Cancelling GitHub publication before any further dispatch…");
    await refreshGitHubJob(jobId, "/cancel");
  }

  async function closeGitHubCapacity(acknowledged: true) {
    const jobId = githubFollowthrough?.jobId;
    const originalOwner = operatorAuth.principalId;
    const originalRoot = operatorAuth.sessionId;
    const capturedGeneration = capacityGeneration.current;
    const stillCurrent = () => capacityGeneration.current === capturedGeneration;
    if (acknowledged !== true || !jobId || !originalOwner || !originalRoot || !githubFollowthrough?.jobRevision) return;
    setCapacityInspection(null);
    try {
      const connection = await loadGithubConnection();
      const response = await apiFetch(`${API_URL}/api/auth/session`);
      const current = await response.json();
      if (!response.ok || current.principal_id !== originalOwner || current.session_id !== originalRoot || !connection || !stillCurrent()) throw new Error("Original login changed");
      const pending = githubCapacityClosePending(`${originalOwner}:${originalRoot}:${jobId}:work.github-followthrough.v1`, {
        acknowledged_capacity_close: true, expected_job_revision: githubFollowthrough.jobRevision,
        expected_connection_revision: connection.revision, expected_connection_fence: connection.active_fence,
        idempotency_key: publicationKey(), ...(githubFollowthrough.remoteId ? { remote_id: githubFollowthrough.remoteId } : {}),
      });
      const next = await refreshGitHubJob(jobId, "/close-capacity", pending.body, stillCurrent);
      if (next?.capacityClosure) pending.clear();
    } catch {
      setOperatorStatus("Capacity closure unavailable; no new request can be sent without exact original-login metadata and durable request storage.");
    }
  }

  async function inspectGitHubCapacity(discardRejected = false) {
    const jobId = githubFollowthrough?.jobId;
    const originalOwner = operatorAuth.principalId;
    const originalRoot = operatorAuth.sessionId;
    const capturedGeneration = capacityGeneration.current;
    const scope = capacityScope;
    const stillCurrent = () => capacityGeneration.current === capturedGeneration;
    if (operatorAuth.status !== "authenticated" || !jobId || !originalOwner || !originalRoot) return;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const pending = githubCapacityCloseStored(`${originalOwner}:${originalRoot}:${jobId}:work.github-followthrough.v1`);
      if (!pending) throw new Error("No retained close request");
      const response = await apiFetch(`${API_URL}/api/capabilities/github/jobs/${encodeURIComponent(jobId)}?pending_capacity_close=${encodeURIComponent(JSON.stringify(pending.body))}`, { signal: controller.signal });
      const payload = await response.json();
      if (!response.ok) throw new Error("Canonical pending-close inspection unavailable");
      const result = githubCapacityCloseInspection(payload.pending_capacity_close, jobId, pending.body);
      const next = normalizeGitHubFollowthrough(payload, githubConnectionReady);
      if (!next || next.jobId !== jobId || next.jobRevision !== result.job_revision) throw new Error("Canonical job inspection changed");
      if (!stillCurrent()) return;
      setGithubFollowthrough(current => ({ ...next, approvalStatus: current?.approvalStatus ?? next.approvalStatus }));
      setCapacityInspection({ scope, result });
      if (result.state === "applied") pending.clear();
      else if (discardRejected && result.state === "permanently_stale_not_applied") {
        pending.clear();
        setCapacityInspection(null);
        await loadGithubConnection();
        setOperatorStatus("Rejected request discarded. Review current metadata and acknowledge a new capacity-close request separately.");
      }
    } catch {
      if (stillCurrent()) {
        setCapacityInspection(null);
        setOperatorStatus("Pending-close inspection is inconclusive; the exact retained request is unchanged.");
      }
    } finally { clearTimeout(timer); }
  }

  async function reconcileGitHubFollowthrough() {
    const jobId = githubFollowthrough?.jobId;
    const originalOwner = operatorAuth.principalId;
    const originalRoot = operatorAuth.sessionId;
    if (!jobId || !originalOwner || !originalRoot) return;
    const suggested = githubFollowthrough.remoteId ? String(githubFollowthrough.remoteId) : "";
    const rawRemoteId = typeof window !== "undefined"
      ? window.prompt("Enter the verified GitHub object ID if it is known; leave blank to receive a durable block.", suggested)
      : null;
    const remoteId = rawRemoteId?.trim() ? Number.parseInt(rawRemoteId, 10) : undefined;
    if (remoteId !== undefined && (!Number.isSafeInteger(remoteId) || remoteId <= 0)) {
      setOperatorStatus("GitHub reconciliation cancelled: the remote ID must be a positive integer.");
      return;
    }
    if (rawRemoteId === null || !window.confirm("Authorize GET-only readback of this exact publication under the current connection revision? This does not permit another publication.")) return;
    try {
      const connection = await loadGithubConnection();
      const response = await apiFetch(`${API_URL}/api/auth/session`);
      const current = await response.json();
      if (!response.ok || current.principal_id !== originalOwner || current.session_id !== originalRoot || !connection || typeof connection.revision !== "number" || !Number.isSafeInteger(connection.revision) || connection.revision < 1) {
        setOperatorStatus("GitHub readback blocked: the original login or connection metadata changed.");
        return;
      }
      const { githubReadbackRequest } = await import("../../lib/githubReadback");
      await refreshGitHubJob(jobId, "/reconcile", githubReadbackRequest(true, connection.revision, remoteId));
    } catch {
      setOperatorStatus("GitHub readback metadata unavailable; no reconciliation request was sent.");
    }
  }
  const latestArtifactLineage = latestArtifact ? resolveArtifactLineage(latestArtifact) : null;
  const artifactSourceMatchesOutcome = Boolean(
    outcomeWorkflow
    && latestArtifactLineage?.sourceWorkflow
    && !latestArtifactLineage.ambiguous
    && (latestArtifactLineage.sourceWorkflow.runIdentity ?? latestArtifactLineage.sourceWorkflow.id)
      === (outcomeWorkflow.runIdentity ?? outcomeWorkflow.id),
  );
  const artifactEvidenceEntry = artifactSourceMatchesOutcome
    ? operatorEvidenceEntries.find((entry) => entry.artifact?.id === latestArtifact?.id) ?? null
    : null;
  const artifactLineageBound = Boolean(
    outcomeBindingState === "matched" && artifactSourceMatchesOutcome,
  );
  const outcomeEvidence: OutcomeEvidenceSummary = latestArtifact
    ? {
      state: artifactLineageBound ? "active" : "partial_metadata",
      label: latestArtifact.filePath,
      summary: latestArtifact.summary,
      source: latestArtifact.source,
      createdAt: latestArtifact.createdAt,
      provenance: artifactLineageBound
        ? artifactEvidenceEntry?.detail ?? latestArtifact.source
        : latestArtifactLineage?.ambiguous
          ? "source ambiguous; artifact is not bound to the current workflow"
          : latestArtifactLineage?.sourceWorkflow
            ? "artifact belongs to a different workflow than the current goal"
            : "source unresolved; artifact is not bound to the current workflow",
      handle: latestArtifact.id,
    }
    : {
      state: auditEvents.length ? "partial_metadata" : "empty",
      label: "No artifact receipt",
      summary: auditEvents.length ? "Audit events are present, but no file artifact receipt is linked." : "No artifact receipt is available in the current audit window.",
      source: "audit endpoint",
      provenance: null,
      handle: null,
    };
  const outcomeExecution = latestGoalReceipt?.execution_status ?? "unknown";
  const outcomeCriterionId = currentGoalLoop?.criterion?.criterion_id
    ?? currentGoal?.success_criterion?.criterion_id
    ?? null;
  const outcomeReceiptIdentityState: OutcomeCockpitState | null = latestGoalReceipt
    ? latestGoalReceipt.goal_id !== currentGoal?.id
      || (latestGoalReceipt.goal_revision != null && currentGoalLoop?.goal.revision != null
        && latestGoalReceipt.goal_revision !== currentGoalLoop.goal.revision)
      || (latestGoalReceipt.criterion_id && outcomeCriterionId && latestGoalReceipt.criterion_id !== outcomeCriterionId)
      ? "stale"
      : !latestGoalReceipt.goal_id
        || latestGoalReceipt.goal_revision == null
        || !latestGoalReceipt.criterion_id
        ? "partial_metadata"
        : null
    : null;
  const outcomeResult: OutcomeResultSummary = {
    state: outcomeReceiptIdentityState
      ?? outcomeStateForReceipt(latestGoalReceipt, Boolean(currentGoalLoop?.criterion), currentGoal?.status),
    label: latestGoalReceipt?.receipt_type ?? latestGoalReceipt?.event_type ?? "No outcome receipt",
    summary: latestGoalReceipt
      ? [latestGoalReceipt.reason, latestGoalReceipt.artifact_ref ? `artifact ${latestGoalReceipt.artifact_ref}` : null].filter(Boolean).join(" · ") || "Receipt fields are available; inspect verification before deciding success."
      : "The goal loop endpoint has not supplied a backend outcome receipt.",
    source: "goal loop endpoint",
    execution: outcomeExecution,
    verification: latestGoalReceipt?.verification ?? "unknown",
    usefulness: latestGoalReceipt?.usefulness ?? "unknown",
    learning: latestGoalReceipt?.learning ?? "unknown",
    createdAt: latestGoalReceipt?.created_at ?? null,
    receiptType: latestGoalReceipt?.receipt_type ?? null,
    candidateId: latestGoalReceipt?.candidate_id ?? null,
    outcomeId: latestGoalReceipt?.outcome_id ?? null,
    criterionId: latestGoalReceipt?.criterion_id ?? null,
    artifactRef: latestGoalReceipt?.artifact_ref ?? null,
    learningRecordId: latestGoalReceipt?.learning_record_id ?? null,
  };
  const approvalActionAllowed = (approval: PendingApproval | null | undefined): boolean => (
    isApprovalAuthorityReady(approval, operatorAuth, approvalLoadState)
  );
  const approvalActionDisabled = (approval: PendingApproval | null | undefined): boolean => (
    !approvalActionAllowed(approval) || approvalState[approval?.id ?? ""] === "saving"
  );
  function inspectOperatorTriageEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry) return;
    if (entry.approval) {
      setSelectedInspector({ kind: "approval", approval: entry.approval });
      return;
    }
    if (entry.workflow) {
      inspectWorkflowRun(entry.workflow);
      return;
    }
    if (entry.recoveryAction && !entry.route) {
      focusPane("operator_surface_pane");
      return;
    }
    focusPane("desktop_shell_pane");
  }
  function continueOperatorTriageEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry) return;
    if (entry.workflow) {
      continueWorkflowRun(entry.workflow);
      return;
    }
    if (entry.continueMessage) {
      void queueThreadDraft(entry.continueMessage, entry.threadId ?? undefined);
    }
  }
  function approveOperatorTriageEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.approval) return;
    void handleApprovalDecision(entry.approval, "approve");
  }
  function openOperatorTriageThread(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.threadId || !canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds)) return;
    void openThread(entry.threadId);
  }
  function redirectOperatorWorkflowEntry(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.workflow) return;
    queueComposerDraft(buildWorkflowRedirectDraft(entry.workflow));
  }
  function inspectOperatorEvidenceEntry(entry: OperatorEvidenceEntry | null | undefined) {
    if (!entry) return;
    if (entry.approval) {
      setSelectedInspector({ kind: "approval", approval: entry.approval });
      return;
    }
    if (entry.artifact) {
      setSelectedInspector({ kind: "artifact", artifact: entry.artifact });
      return;
    }
    if (entry.trace) {
      setSelectedInspector({ kind: "trace", message: entry.trace });
    }
  }
  function inspectOperatorWorkflowEntry(entry: OperatorWorkflowEntry | null | undefined) {
    if (!entry) return;
    inspectWorkflowRun(entry.workflow);
  }
  function continueOperatorWorkflowEntry(entry: OperatorWorkflowEntry | null | undefined) {
    if (!entry) return;
    continueWorkflowRun(entry.workflow);
  }
  function openOperatorWorkflowThread(entry: OperatorWorkflowEntry | null | undefined) {
    if (!entry?.threadId || !canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds)) return;
    void openThread(entry.threadId);
  }
  useEffect(() => {
    const handleOperatorShortcut = (event: KeyboardEvent) => {
      const key = event.key.toLowerCase();
      if ((event.ctrlKey || event.metaKey) && key === "k") {
        event.preventDefault();
        setPaletteOpen(true);
        return;
      }
      if (paletteOpen || studioOpen || windowsMenuOpen || isEditableTarget(event.target)) return;
      if (!event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return;
      if (key === "k") {
        event.preventDefault();
        setPaletteOpen(true);
      } else if (key === "i") {
        event.preventDefault();
        inspectOperatorTriageEntry(primaryTriageEntry);
      } else if (key === "a") {
        event.preventDefault();
        approveOperatorTriageEntry(primaryApprovalTriageEntry);
      } else if (key === "c") {
        event.preventDefault();
        continueOperatorTriageEntry(primaryTriageEntry);
      } else if (key === "o") {
        event.preventDefault();
        openOperatorTriageThread(primaryTriageEntry);
      } else if (key === "r") {
        event.preventDefault();
        redirectOperatorWorkflowEntry(primaryWorkflowTriageEntry);
      } else if (key === "e") {
        event.preventDefault();
        inspectOperatorEvidenceEntry(primaryEvidenceEntry);
      } else if (key === "f") {
        event.preventDefault();
        queueWorkflowLatestFailureContext(primaryWorkflowShortcutTarget());
      } else if (key === "w") {
        event.preventDefault();
        inspectPrimaryWorkflowEntry();
      } else if (key === "h") {
        event.preventDefault();
        inspectOperatorWorkflowEntry(primaryWorkflowSupervisionEntry);
      } else if (key === "l") {
        event.preventDefault();
        inspectLatestWorkflowBranch(primaryWorkflowShortcutTarget());
      } else if (key === "b") {
        event.preventDefault();
        inspectWorkflowBestContinuation(primaryWorkflowShortcutTarget());
      } else if (key === "n") {
        event.preventDefault();
        continueWorkflowBestContinuation(primaryWorkflowShortcutTarget());
      } else if (key === "g") {
        event.preventDefault();
        queueWorkflowBestContinuationComparison(primaryWorkflowShortcutTarget());
      } else if (key === "u") {
        event.preventDefault();
        queueWorkflowOutputContext(primaryWorkflowShortcutTarget());
      } else if (key === "p") {
        event.preventDefault();
        queueWorkflowFamilyPlan(primaryWorkflowShortcutTarget());
      } else if (key === "t") {
        event.preventDefault();
        queueWorkflowRecoveryDraft(primaryWorkflowShortcutTarget());
      } else if (key === "m") {
        event.preventDefault();
        inspectPrimaryArtifactEntry();
      } else if (key === "s") {
        event.preventDefault();
        openPrimaryArtifactSourceRun();
      } else if (key === "d") {
        event.preventDefault();
        continuePrimaryArtifactSourceRun();
      } else if (key === "q") {
        event.preventDefault();
        queuePrimaryArtifactSourceFailure();
      } else if (key === "x") {
        event.preventDefault();
        queuePrimaryArtifactRelatedOutputComparison();
      } else if (key === "j") {
        event.preventDefault();
        queueArtifactFollowOnPlan(primaryArtifactShortcutTarget());
      } else if (key === "y") {
        event.preventDefault();
        queueArtifactTopFollowOnWorkflowDraft(primaryArtifactShortcutTarget());
      }
    };
    window.addEventListener("keydown", handleOperatorShortcut);
    return () => window.removeEventListener("keydown", handleOperatorShortcut);
  }, [
    approveOperatorTriageEntry,
    continueOperatorTriageEntry,
    continueOperatorWorkflowEntry,
    inspectOperatorEvidenceEntry,
    inspectOperatorTriageEntry,
    inspectOperatorWorkflowEntry,
    openOperatorTriageThread,
    openOperatorWorkflowThread,
    paletteOpen,
    primaryApprovalTriageEntry,
    primaryEvidenceEntry,
    primaryWorkflowSupervisionEntry,
    primaryTriageEntry,
    primaryWorkflowTriageEntry,
    inspectLatestWorkflowBranch,
    inspectPrimaryArtifactEntry,
    inspectWorkflowBestContinuation,
    inspectPrimaryWorkflowEntry,
    continueWorkflowBestContinuation,
    continuePrimaryArtifactSourceRun,
    openPrimaryArtifactSourceRun,
    queueArtifactFollowOnPlan,
    queuePrimaryArtifactRelatedOutputComparison,
    queuePrimaryArtifactSourceFailure,
    queueArtifactTopFollowOnWorkflowDraft,
    queueWorkflowBestContinuationComparison,
    queueWorkflowFamilyPlan,
    queueWorkflowLatestFailureContext,
    queueWorkflowRecoveryDraft,
    primaryArtifactShortcutTarget,
    primaryWorkflowShortcutTarget,
    queueWorkflowOutputContext,
    redirectOperatorWorkflowEntry,
    studioOpen,
    workflowRunsWithArtifacts,
    windowsMenuOpen,
  ]);
  const activitySpendByCapabilityFamily = useMemo(
    () => (activitySummary?.llm_cost_by_capability_family ?? []).slice(0, 3),
    [activitySummary],
  );
  const activitySpendByRuntimePath = useMemo(
    () => (activitySummary?.llm_cost_by_runtime_path ?? []).slice(0, 3),
    [activitySummary],
  );

  const matchPackageFile = useCallback(
    (
      extensionId: string | null | undefined,
      displayType: "skill" | "workflow" | "mcp_server",
      name: string,
      filePath: string | null | undefined,
    ): ExtensionStudioFileInfo | null => {
      if (!extensionId) return null;
      const extensionPackage = extensionPackagesById.get(extensionId);
      if (!extensionPackage) return null;
      return extensionPackage.studio_files.find((entry) => {
        if (entry.role !== "contribution" || entry.display_type !== displayType) return false;
        if (entry.name === name) return true;
        return typeof entry.resolved_path === "string" && !!filePath && entry.resolved_path === filePath;
      }) ?? null;
    },
    [extensionPackagesById],
  );

  const studioEntries = useMemo<ExtensionStudioEntry[]>(
    () => [
      ...workflows.map((workflow) => ({
        ...(() => {
          const packageFile = matchPackageFile(workflow.extension_id, "workflow", workflow.name, workflow.file_path);
          const extensionPackage = workflow.extension_id ? extensionPackagesById.get(workflow.extension_id) ?? null : null;
          return {
            extensionId: workflow.extension_id ?? null,
            packageReference: packageFile?.reference ?? null,
            packageDisplayName: extensionPackage?.display_name ?? null,
            packageVersion: extensionPackage?.version ?? null,
            packageLocation: extensionPackage?.location ?? null,
            packageTrust: extensionPackage?.trust ?? null,
            studioFormat: packageFile?.format ?? null,
            saveSupported: workflow.extension_id ? (packageFile?.save_supported ?? false) : true,
            validationSupported: workflow.extension_id ? (packageFile?.validation_supported ?? false) : true,
          };
        })(),
        id: `workflow:${workflow.name}`,
        entityType: "workflow_definition" as const,
        name: workflow.name,
        summary: workflow.description,
        availability: workflow.availability ?? (workflow.is_available === false ? "blocked" : "ready"),
        meta: `${workflow.risk_level} risk · ${workflow.step_count} steps`,
        entity: buildWorkflowDefinitionEntity(workflow),
      })),
      ...skills.map((skill) => ({
        id: `skill:${skill.name}`,
        entityType: "skill" as const,
        name: skill.name,
        summary: skill.description ?? "Skill capability",
        availability: skill.availability ?? (skill.enabled ? "ready" : "disabled"),
        meta: skill.user_invocable ? "invocable skill" : "support skill",
        entity: buildSkillEntity(skill),
        ...(() => {
          const packageFile = matchPackageFile(skill.extension_id, "skill", skill.name, skill.file_path ?? null);
          const extensionPackage = skill.extension_id ? extensionPackagesById.get(skill.extension_id) ?? null : null;
          return {
            extensionId: skill.extension_id ?? null,
            packageReference: packageFile?.reference ?? null,
            packageDisplayName: extensionPackage?.display_name ?? null,
            packageVersion: extensionPackage?.version ?? null,
            packageLocation: extensionPackage?.location ?? null,
            packageTrust: extensionPackage?.trust ?? null,
            studioFormat: packageFile?.format ?? null,
            saveSupported: skill.extension_id ? (packageFile?.save_supported ?? false) : true,
            validationSupported: skill.extension_id ? (packageFile?.validation_supported ?? false) : true,
          };
        })(),
      })),
      ...mcpServers.map((server) => ({
        ...(() => {
          const extensionPackage = server.extension_id ? extensionPackagesById.get(server.extension_id) ?? null : null;
          const packagedServer = server.source === "extension" && !!server.extension_id;
          return {
            extensionId: server.extension_id ?? null,
            packageReference: server.extension_reference ?? null,
            packageDisplayName: extensionPackage?.display_name ?? server.extension_display_name ?? null,
            packageVersion: extensionPackage?.version ?? null,
            packageLocation: extensionPackage?.location ?? null,
            packageTrust: extensionPackage?.trust ?? null,
            studioFormat: null,
            saveSupported: packagedServer ? false : true,
            validationSupported: packagedServer ? false : true,
          };
        })(),
        id: `mcp:${server.name}`,
        entityType: "mcp" as const,
        name: server.name,
        summary: server.description || server.url || "MCP server",
        availability: server.availability ?? server.status ?? "unknown",
        meta: `${server.status ?? "unknown"} · ${server.tool_count ?? 0} tools`,
        entity: buildMcpEntity(server),
      })),
      ...extensionPackages.map((extensionPackage) => {
        const manifestFile = extensionPackage.studio_files.find((entry) => entry.role === "manifest") ?? null;
        return {
          id: `extension:${extensionPackage.id}`,
          entityType: "extension_manifest" as const,
          name: extensionPackage.display_name,
          summary: extensionPackage.summary || extensionPackage.description || "Extension package manifest",
          availability: extensionPackage.status,
          meta: `${extensionPackage.location} · ${extensionPackage.trust} · ${extensionPackage.version ?? "unknown version"}`,
          entity: buildExtensionManifestEntity(extensionPackage),
          extensionId: extensionPackage.id,
          packageReference: manifestFile?.reference ?? null,
          packageDisplayName: extensionPackage.display_name,
          packageVersion: extensionPackage.version ?? null,
          packageLocation: extensionPackage.location,
          packageTrust: extensionPackage.trust,
          studioFormat: manifestFile?.format ?? "yaml",
          saveSupported: manifestFile?.save_supported ?? false,
          validationSupported: manifestFile?.validation_supported ?? false,
        };
      }),
    ],
    [extensionPackages, extensionPackagesById, matchPackageFile, mcpServers, skills, workflows],
  );

  // Rarely used shell controls live in one overflow menu (#1172). Shortcuts are
  // shown here and in tooltips instead of permanent hint chips.
  const moreMenuItems = useMemo<CockpitMenuItem[]>(() => {
    const items: CockpitMenuItem[] = [
      {
        id: "toggle-chat",
        group: "Conversation",
        label: chatDockOpen ? "Hide conversation" : "Show conversation",
        shortcut: "⇧C",
        onSelect: () => setChatDockOpen(!chatDockOpen),
      },
      {
        id: "start-fresh",
        group: "Conversation",
        label: "Start fresh",
        description: "Open a blank thread; earlier threads stay listed.",
        onSelect: () => newSession(),
      },
    ];
    if (onboardingCompleted === false && onSkipOnboarding) {
      items.push({
        id: "skip-onboarding",
        group: "Conversation",
        label: "Skip onboarding",
        description: "Open the full workspace without the setup questions.",
        onSelect: () => void handleSkipOnboarding(),
      });
    }
    if (activeSection !== "goals") {
      items.push({
        id: "priorities",
        group: "Tools",
        label: "Priorities overlay",
        description: "Glance at goals without leaving this section.",
        shortcut: "⇧Q",
        onSelect: () => setQuestPanelOpen(true),
      });
    }
    items.push(
      {
        id: "palette",
        group: "Tools",
        label: "Capability palette",
        description: "Run capabilities, workflows and repair actions.",
        shortcut: "⌘K",
        onSelect: () => setPaletteOpen(true),
      },
      {
        id: "studio",
        group: "Tools",
        label: "Extension studio",
        description: "Validate and author extensions, workflows, skills and MCP config.",
        onSelect: () => {
          setStudioSelectedId(studioEntries[0]?.id ?? null);
          setStudioOpen(true);
        },
      },
      {
        id: "windows",
        group: "Workspace",
        label: "Workspace windows",
        description: `Advanced draggable panes and layouts (${visiblePaneCount}/${COCKPIT_PANES.length} shown).`,
        shortcut: "⇧1–3",
        onSelect: () => {
          setAdvancedWorkspaceOpen(true);
          setWindowsMenuOpen(true);
        },
      },
    );
    return items;
  }, [
    activeSection,
    chatDockOpen,
    handleSkipOnboarding,
    newSession,
    onSkipOnboarding,
    onboardingCompleted,
    setChatDockOpen,
    setQuestPanelOpen,
    studioEntries,
    visiblePaneCount,
  ]);
  const selectedStudioEntry = useMemo(
    () => studioEntries.find((entry) => entry.id === studioSelectedId) ?? studioEntries[0] ?? null,
    [studioEntries, studioSelectedId],
  );
  const selectedExtensionPackage = useMemo(
    () => (
      selectedStudioEntry?.extensionId
        ? extensionPackagesById.get(selectedStudioEntry.extensionId) ?? null
        : null
    ),
    [extensionPackagesById, selectedStudioEntry?.extensionId],
  );
  const studioMcpReadOnly = selectedStudioEntry?.entityType === "mcp" && !!selectedStudioEntry.extensionId;
  const selectedExtensionToggleAction = useMemo(() => {
    if (!selectedExtensionPackage) return null;
    const currentlyEnabled = selectedExtensionPackage.enabled !== false;
    const toggleSupported = currentlyEnabled
      ? selectedExtensionPackage.disable_supported
      : selectedExtensionPackage.enable_supported;
    if (!toggleSupported) return null;
    const scopeLabel =
      selectedExtensionPackage.enabled_scope === "toggleable_contributions"
        ? "contributions"
        : "extension";
    return {
      nextEnabled: !currentlyEnabled,
      label: `${currentlyEnabled ? "Disable" : "Enable"} ${scopeLabel}`,
    };
  }, [selectedExtensionPackage]);
  useEffect(() => {
    studioSelectionRef.current = selectedStudioEntry?.id ?? null;
  }, [selectedStudioEntry?.id]);
  useEffect(() => {
    if (selectedStudioEntry?.entityType === "extension_manifest") {
      const nextSelection = selectedExtensionPackage?.id ?? null;
      const nextConfig =
        selectedExtensionPackage?.config && Object.keys(selectedExtensionPackage.config).length > 0
          ? selectedExtensionPackage.config
          : {};
      const nextDraft = JSON.stringify(nextConfig, null, 2);
      const selectionChanged = studioExtensionConfigSelectionRef.current !== nextSelection;
      studioExtensionConfigSelectionRef.current = nextSelection;
      if (selectionChanged || !studioExtensionConfigDirty) {
        setStudioExtensionConfigDraft(nextDraft);
        setStudioExtensionConfigDirty(false);
      }
      return;
    }
    studioExtensionConfigSelectionRef.current = null;
    setStudioExtensionConfigDirty(false);
    setStudioExtensionConfigDraft("{}");
  }, [selectedExtensionPackage?.config, selectedExtensionPackage?.id, selectedStudioEntry?.entityType, studioExtensionConfigDirty]);
  const studioRecommendedActions = useMemo(
    () => readActionList(selectedStudioEntry?.entity.details.recommended_actions),
    [selectedStudioEntry],
  );
  const studioPackagePreviewIssueCount = useMemo(() => {
    if (!studioPackagePreview || !Array.isArray(studioPackagePreview.results)) return 0;
    return studioPackagePreview.results.reduce((count, result) => {
      const issues = Array.isArray(result?.issues) ? result.issues.length : 0;
      return count + issues;
    }, 0);
  }, [studioPackagePreview]);
  const studioPackagePreviewHasLoadErrors = useMemo(
    () => Array.isArray(studioPackagePreview?.load_errors) && studioPackagePreview.load_errors.length > 0,
    [studioPackagePreview],
  );
  const studioPackagePreviewActionable = useMemo(
    () => Boolean(studioPackagePreview?.ok)
      && !studioPackagePreviewHasLoadErrors
      && studioPackagePreviewIssueCount === 0,
    [studioPackagePreview, studioPackagePreviewHasLoadErrors, studioPackagePreviewIssueCount],
  );
  const studioPackageAction = useMemo(() => {
    const lifecyclePlan = studioPackagePreview?.lifecycle_plan;
    const recommendedAction = lifecyclePlan?.recommended_action ?? "install";
    if (recommendedAction === "update") {
      return {
        key: "update",
        label: "Update package",
        disabled: !studioPackagePreviewActionable,
      };
    }
    if (recommendedAction === "none") {
      return {
        key: "none",
        label: "Up to date",
        disabled: true,
      };
    }
    return {
      key: "install",
      label: "Install package",
      disabled: !studioPackagePreviewActionable,
    };
  }, [studioPackagePreview, studioPackagePreviewActionable]);
  const studioSidebarSections = useMemo(() => {
    const grouped = new Map<string, ExtensionStudioEntry[]>();
    extensionPackages.forEach((extensionPackage) => {
      grouped.set(extensionPackage.id, []);
    });
    const standalone: ExtensionStudioEntry[] = [];
    studioEntries.forEach((entry) => {
      if (entry.extensionId && grouped.has(entry.extensionId)) {
        grouped.get(entry.extensionId)?.push(entry);
      } else {
        standalone.push(entry);
      }
    });
    const sortEntries = (entries: ExtensionStudioEntry[]) => entries.slice().sort((left, right) => {
      if (left.entityType === "extension_manifest" && right.entityType !== "extension_manifest") return -1;
      if (right.entityType === "extension_manifest" && left.entityType !== "extension_manifest") return 1;
      return left.name.localeCompare(right.name);
    });
    return {
      packages: extensionPackages
        .map((extensionPackage) => ({
          extension: extensionPackage,
          entries: sortEntries(grouped.get(extensionPackage.id) ?? []),
        }))
        .filter((group) => group.entries.length > 0),
      standalone: sortEntries(standalone),
    };
  }, [extensionPackages, studioEntries]);

  useEffect(() => {
    if (!studioOpen) return;
    if (!studioSelectedId && studioEntries[0]) {
      setStudioSelectedId(studioEntries[0].id);
      return;
    }
    if (studioSelectedId && !studioEntries.some((entry) => entry.id === studioSelectedId)) {
      setStudioSelectedId(studioEntries[0]?.id ?? null);
    }
  }, [studioEntries, studioOpen, studioSelectedId]);
  const studioWorkflowErrors = useMemo(() => {
    if (!studioWorkflowDiagnostics || !selectedStudioEntry) return [];
    const filePath = typeof selectedStudioEntry.entity.details.file_path === "string"
      ? selectedStudioEntry.entity.details.file_path
      : null;
    const errors = Array.isArray(studioWorkflowDiagnostics.load_errors)
      ? studioWorkflowDiagnostics.load_errors
      : [];
    if (!filePath) return errors;
    return errors.filter((entry) => entry.file_path === filePath || entry.message.includes(selectedStudioEntry.name));
  }, [selectedStudioEntry, studioWorkflowDiagnostics]);
  useEffect(() => {
    if (!studioOpen || !selectedStudioEntry) return;
    const entryId = selectedStudioEntry.id;
    const requestId = ++studioLoadRequestRef.current;
    let cancelled = false;
    const fallbackDraft = buildExtensionStudioDraft(selectedStudioEntry.entity);
    setStudioDraft(fallbackDraft);
    setStudioStatus(null);
    setStudioPreflight(null);
    setStudioWorkflowDiagnostics(null);
    setStudioDraftValidation(null);
    setStudioMcpTestResult(null);
    setStudioMcpUrl(typeof selectedStudioEntry.entity.details.url === "string" ? selectedStudioEntry.entity.details.url : "");
    setStudioMcpDescription(
      typeof selectedStudioEntry.entity.details.description === "string"
        ? selectedStudioEntry.entity.details.description
        : "",
    );
    if (selectedStudioEntry.entityType === "mcp" && selectedStudioEntry.extensionId) {
      setStudioStatus("Packaged MCP definitions are read-only here; use connector test/toggle controls or update the package itself.");
    }
    const loadStudioSource = async () => {
      try {
        if (selectedStudioEntry.extensionId && selectedStudioEntry.packageReference && selectedStudioEntry.entityType !== "mcp") {
          const response = await apiFetch(
            `${API_URL}/api/extensions/${encodeURIComponent(selectedStudioEntry.extensionId)}/source?reference=${encodeURIComponent(selectedStudioEntry.packageReference)}`,
          );
          const payload = await response.json().catch(() => null);
          if (
            !cancelled
            && requestId === studioLoadRequestRef.current
            && studioSelectionRef.current === entryId
            && response.ok
            && typeof payload?.content === "string"
          ) {
            setStudioDraft(payload.content);
            setStudioDraftValidation(
              payload.validation && typeof payload.validation === "object"
                ? payload.validation as Record<string, unknown>
                : null,
            );
            if (selectedStudioEntry.entityType === "extension_manifest") {
              setStudioStatus(`${selectedStudioEntry.packageDisplayName ?? selectedStudioEntry.name} manifest loaded`);
            }
          }
          return;
        }
        if (selectedStudioEntry.extensionId && selectedStudioEntry.entityType !== "mcp") {
          if (!cancelled && requestId === studioLoadRequestRef.current && studioSelectionRef.current === entryId) {
            setStudioDraftValidation(null);
            setStudioStatus(`Reload extension package metadata before editing ${selectedStudioEntry.name}`);
          }
          return;
        }
        if (selectedStudioEntry.entityType === "workflow_definition") {
          const response = await apiFetch(`${API_URL}/api/workflows/${encodeURIComponent(selectedStudioEntry.name)}/source`);
          const payload = await response.json().catch(() => null);
          if (
            !cancelled
            && requestId === studioLoadRequestRef.current
            && studioSelectionRef.current === entryId
            && response.ok
            && typeof payload?.content === "string"
          ) {
            setStudioDraft(payload.content);
            setStudioDraftValidation(payload && typeof payload === "object" ? payload : null);
          }
          return;
        }
        if (selectedStudioEntry.entityType === "skill") {
          const response = await apiFetch(`${API_URL}/api/skills/${encodeURIComponent(selectedStudioEntry.name)}/source`);
          const payload = await response.json().catch(() => null);
          if (
            !cancelled
            && requestId === studioLoadRequestRef.current
            && studioSelectionRef.current === entryId
            && response.ok
            && typeof payload?.content === "string"
          ) {
            setStudioDraft(payload.content);
            setStudioDraftValidation(payload && typeof payload === "object" ? payload : null);
          }
        }
      } catch {
        if (!cancelled && requestId === studioLoadRequestRef.current && studioSelectionRef.current === entryId) {
          setStudioStatus(`Using generated draft for ${selectedStudioEntry.name}`);
        }
      }
    };
    void loadStudioSource();
    return () => {
      cancelled = true;
    };
  }, [selectedStudioEntry?.id, studioOpen]);
  const paletteItems = useMemo(() => {
    const query = paletteQuery.trim().toLowerCase();
    const items: Array<{
      id: string;
      kind: string;
      label: string;
      detail: string;
      action?: CapabilityAction | null;
      draft?: string | null;
      entity?: OperatorEntity | null;
    }> = [];

    capabilityRecommendations.forEach((item) => {
      items.push({
        id: `recommendation:${item.id}`,
        kind: "recommendation",
        label: item.label,
        detail: item.description,
        action: item.action ?? null,
      });
    });
    operatorRunbooks.forEach((item) => {
      items.push({
        id: `runbook:${item.id}`,
        kind: "runbook",
        label: item.label,
        detail: `${item.availability ?? "unknown"} · ${item.description}${item.blocking_reasons?.length ? ` · ${item.blocking_reasons.join(", ")}` : ""}`,
        action: item.action ?? null,
        draft: item.command,
      });
    });
    operatorMacros.forEach((item) => {
      items.push({
        id: `macro:${item.id}`,
        kind: "macro",
        label: item.label,
        detail: `saved runbook · ${item.availability ?? "unknown"} · ${item.description}`,
        action: item.action ?? null,
        draft: item.command,
      });
    });
    starterPacks.forEach((pack) => {
      items.push({
        id: `starter-pack:${pack.name}`,
        kind: "starter pack",
        label: pack.label,
        detail: `${pack.availability} · ${pack.description}${pack.blocked_skills[0] ? ` · blocked skill ${pack.blocked_skills[0].name}` : pack.blocked_workflows[0] ? ` · blocked workflow ${pack.blocked_workflows[0].name}` : ""}`,
        action: { type: "activate_starter_pack", label: "Activate pack", name: pack.name },
      });
    });
    workflows.forEach((workflow) => {
      items.push({
        id: `workflow:${workflow.name}`,
        kind: "workflow",
        label: workflow.name,
        detail: `${workflow.is_available === false ? "blocked" : "ready"} · ${workflow.description}${workflow.missing_tools?.length ? ` · tools ${workflow.missing_tools.join(", ")}` : ""}${workflow.missing_skills?.length ? ` · skills ${workflow.missing_skills.join(", ")}` : ""}`,
        action: workflow.is_available === false
          ? workflow.missing_skills?.[0]
            ? { type: "open_settings", label: "Open settings", target: "workflows" }
            : null
          : { type: "draft_workflow", label: "Draft workflow", name: workflow.name },
      });
    });
    skills.forEach((skill) => {
      items.push({
        id: `skill:${skill.name}`,
        kind: "skill",
        label: skill.name,
        detail: `${skill.availability ?? (skill.enabled ? "ready" : "disabled")} · ${skill.description ?? ""}`.trim(),
        action: skill.recommended_actions?.[0] ?? null,
      });
    });
    mcpServers.forEach((server) => {
      items.push({
        id: `mcp:${server.name}`,
        kind: "mcp",
        label: server.name,
        detail: `${server.availability ?? "unknown"} · ${server.status ?? "unknown"}`,
        action: server.recommended_actions?.[0] ?? { type: "test_mcp_server", label: "Test connection", name: server.name },
      });
    });
    tools.forEach((tool) => {
      items.push({
        id: `tool:${tool.name}`,
        kind: "tool",
        label: tool.name,
        detail: `${tool.availability ?? "unknown"} · ${tool.description ?? ""}`.trim(),
        action: tool.recommended_actions?.[0] ?? null,
      });
    });
    catalogItems.forEach((item) => {
      if (item.installed && !item.update_available) return;
      if (item.type === "extension_pack" && item.status && item.status !== "ready") return;
      const itemKind = item.type === "extension_pack"
        ? (item.installed && item.update_available ? "update pack" : "install pack")
        : `install ${item.type}`;
      const detailParts = [item.description];
      if (item.missing_tools?.length) detailParts.push(`missing tools ${item.missing_tools.join(", ")}`);
      if (item.type === "extension_pack" && item.contribution_types?.length) {
        detailParts.push(item.contribution_types.join(", "));
      }
      items.push({
        id: `catalog:${item.type}:${item.name}`,
        kind: itemKind,
        label: item.name,
        detail: detailParts.filter(Boolean).join(" · "),
        action: item.recommended_actions?.[0] ?? { type: "install_catalog_item", label: item.installed && item.update_available ? "Update" : "Install", name: item.catalog_id ?? item.name },
      });
    });

    if (!query) return items.slice(0, 40);
    return items.filter((item) => `${item.kind} ${item.label} ${item.detail}`.toLowerCase().includes(query)).slice(0, 40);
  }, [
    capabilityRecommendations,
    operatorRunbooks,
    starterPacks,
    workflows,
    skills,
    mcpServers,
    tools,
    catalogItems,
    operatorMacros,
    paletteQuery,
  ]);
  function approvalForWorkflow(workflow: WorkflowRunRecord): PendingApproval | null {
    const attachedApprovals: PendingApproval[] = (workflow.pendingApprovals ?? []).map((attached) => ({
      id: attached.id,
      workflow_id: attached.workflowId ?? null,
      goal_id: attached.goalId ?? null,
      criterion_id: attached.criterionId ?? null,
      session_id: workflow.sessionId ?? null,
      thread_id: attached.threadId ?? workflow.threadId ?? workflow.sessionId ?? null,
      thread_label: attached.threadLabel ?? workflow.threadLabel ?? null,
      tool_name: workflow.toolName,
      risk_level: attached.riskLevel ?? workflow.riskLevel ?? "unknown",
      status: "pending",
      summary: attached.summary,
      created_at: attached.createdAt,
      resume_message: attached.resumeMessage ?? null,
      approval_conversation_id: attached.approvalConversationId ?? workflow.sessionId ?? null,
      approval_owner_principal_id: attached.approvalOwnerPrincipalId,
      approval_owner_operator_session_id: attached.approvalOwnerOperatorSessionId,
      approval_owner_source: attached.approvalOwnerSource,
      approval_owner_expires_at: attached.approvalOwnerExpiresAt,
      approval_expires_at: attached.approvalExpiresAt,
      decision_expires_at: attached.decisionExpiresAt,
      expires_at: attached.expiresAt,
      approval_scope: attached.approvalScope,
      approval_context: attached.approvalContext,
      goal_revision: attached.goalRevision,
      plan_revision: attached.planRevision,
      candidate_id: attached.candidateId,
      approval_receipt: attached.approvalReceipt,
    }));
    const selected = selectApprovalForWorkflow(pendingApprovals, {
      workflowId: workflow.runIdentity,
      goalId: workflow.goalId,
      goalRevision: workflow.goalRevision,
      criterionId: workflow.criterionId,
      planRevision: workflow.planRevision,
      candidateId: workflow.candidateId,
      sessionId: workflow.sessionId,
      conversationId: workflow.sessionId,
      ownerPrincipalId: operatorAuth.principalId,
      operatorSessionId: operatorAuth.sessionId,
      pendingApprovalIds: workflow.pendingApprovalIds,
      pendingApprovals: attachedApprovals,
    });
    return selected;
  }

  function workflowRecoveryAuthority(workflow: WorkflowRunRecord | null | undefined): {
    allowed: boolean;
    reason: string;
    workflow: WorkflowRunRecord | null;
    approval: PendingApproval | null;
  } {
    if (!workflow) {
      return {
        allowed: false,
        reason: "workflow identity is unavailable",
        workflow: null,
        approval: null,
      };
    }
    const resolved = resolveWorkflowRun(workflow);
    const approval = approvalForWorkflow(resolved);
    const hasPendingApproval = Boolean(
      (resolved.pendingApprovalCount ?? 0) > 0
      || resolved.pendingApprovalIds?.length
      || resolved.pendingApprovals?.length,
    );
    const bindingState = goalWorkflowBindingState({
      activeGoalCount: activeGoalsForCockpit.length,
      goalId: currentGoal?.id,
      goalRevision: currentGoal?.revision ?? currentGoalLoop?.goal.revision,
      criterionId: currentGoalLoop?.criterion?.criterion_id ?? currentGoal?.success_criterion?.criterion_id,
      planRevision: latestGoalReceipt?.plan_revision ?? null,
      candidateId: latestGoalReceipt?.candidate_id ?? null,
      workflowGoalId: resolved.goalId,
      workflowGoalRevision: resolved.goalRevision,
      workflowCriterionId: resolved.criterionId,
      workflowPlanRevision: resolved.planRevision,
      workflowCandidateId: resolved.candidateId,
    });
    if (operatorAuth.status !== "authenticated" || !operatorAuth.principalId || !operatorAuth.sessionId) {
      return {
        allowed: false,
        reason: "operator authority is unavailable",
        workflow: resolved,
        approval,
      };
    }
    if (!resolved.runIdentity) {
      return {
        allowed: false,
        reason: "workflow run identity is unavailable",
        workflow: resolved,
        approval,
      };
    }
    if (!resolved.sessionId || resolved.sessionId !== operatorAuth.sessionId) {
      return {
        allowed: false,
        reason: "workflow conversation or operator session does not match",
        workflow: resolved,
        approval,
      };
    }
    if (bindingState !== "matched") {
      return {
        allowed: false,
        reason: "workflow goal, criterion, or revision binding is unavailable or stale",
        workflow: resolved,
        approval,
      };
    }
    if (
      resolved.availability === "durable"
      && resolved.status === "awaiting_approval"
      && (!approval || !approval.approval_receipt)
    ) {
      return {
        allowed: false,
        reason: "typed approval receipt is unavailable",
        workflow: resolved,
        approval,
      };
    }
    if (approvalLoadState !== "ready") {
      return {
        allowed: false,
        reason: "approval authority is unavailable or stale",
        workflow: resolved,
        approval,
      };
    }
    if ((hasPendingApproval || Boolean(approval)) && !isApprovalAuthorityReady(approval, operatorAuth, approvalLoadState)) {
      return {
        allowed: false,
        reason: "approval authority is unavailable or stale",
        workflow: resolved,
        approval,
      };
    }
    return { allowed: true, reason: "", workflow: resolved, approval };
  }

  function interventionsForWorkflow(workflow: WorkflowRunRecord): GuardianContinuityIntervention[] {
    if (!workflow.sessionId || workflow.sessionId !== sessionId) return [];
    return recentInterventions.filter((intervention) => intervention.session_id === workflow.sessionId);
  }

  function studioEntryForWorkflowRun(workflow: WorkflowRunRecord): ExtensionStudioEntry | null {
    return studioEntries.find(
      (entry) => entry.entityType === "workflow_definition" && entry.name === workflow.workflowName,
    ) ?? null;
  }

  function appendOperatorFeed(summary: string, status: "info" | "success" | "failed") {
    setOperatorStatus(
      status === "failed"
        ? `Action failed: ${summary}`
        : status === "success"
          ? summary
          : `Action recorded: ${summary}`,
    );
  }

  async function handleExtensionLifecycleFailure(
    payload: unknown,
    fallbackMessage: string,
    setStatus: (value: string) => void,
  ): Promise<boolean> {
    const approvalDetail = normalizeExtensionLifecycleApprovalDetail(payload);
    if (approvalDetail) {
      setStatus(`${approvalDetail.message} Review Pending approvals, then retry.`);
      openApprovalsPane(approvalDetail.approval_id || undefined);
      appendOperatorFeed(
        `${approvalDetail.tool_name} requires ${approvalDetail.risk_level} approval`,
        "info",
      );
      return true;
    }

    const detail = payload && typeof payload === "object" && !Array.isArray(payload)
      ? (payload as { detail?: unknown }).detail
      : null;
    setStatus(typeof detail === "string" ? detail : fallbackMessage);
    return false;
  }

  function rememberDoctorPlan(plan: Omit<DoctorPlanRecord, "id" | "createdAt">) {
    const next: DoctorPlanRecord = {
      ...plan,
      id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
      createdAt: new Date().toISOString(),
    };
    setDoctorPlans((current) => [next, ...current].slice(0, 6));
  }

  function openExtensionStudio(entry: ExtensionStudioEntry | null) {
    if (!entry) return;
    setStudioSelectedId(entry.id);
    setStudioOpen(true);
  }

  function openExtensionStudioForEntity(entity: OperatorEntity | null) {
    if (!entity) return;
    const match = studioEntries.find(
      (entry) => entry.entityType === entity.entityType && entry.name === entity.name,
    );
    if (match) {
      openExtensionStudio(match);
      return;
    }
    if (entity.entityType === "workflow_definition" || entity.entityType === "skill" || entity.entityType === "mcp") {
      setStudioSelectedId(`${entity.entityType === "workflow_definition" ? "workflow" : entity.entityType}:${entity.name}`);
      setStudioOpen(true);
    }
  }

  async function refreshStudioValidation() {
    if (!selectedStudioEntry) return;
    const entry = selectedStudioEntry;
    const entryId = entry.id;
    const fileName = managedFileName(entry.entity.details.file_path);
    const requestId = ++studioValidationRequestRef.current;
    setStudioBusy("validation");
    setStudioStatus(`Validating ${entry.name}...`);
    try {
      if (entry.entityType === "extension_manifest" && entry.extensionId && entry.packageReference) {
        const response = await apiFetch(
          `${API_URL}/api/extensions/${encodeURIComponent(entry.extensionId)}/source?reference=${encodeURIComponent(entry.packageReference)}`,
        );
        const payload = await response.json().catch(() => null);
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(
          payload?.validation && typeof payload.validation === "object"
            ? payload.validation as Record<string, unknown>
            : null,
        );
        if (!response.ok) {
          setStudioStatus(typeof payload?.detail === "string" ? payload.detail : `Failed to validate ${entry.name}`);
        } else {
          setStudioStatus(`${entry.packageDisplayName ?? entry.name} manifest is valid`);
        }
        return;
      }

      if (entry.entityType === "workflow_definition") {
        const [validationResponse, preflightResponse, diagnosticsResponse] = await Promise.all([
          apiFetch(`${API_URL}/api/workflows/validate`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ content: studioDraft, file_name: fileName }),
          }),
          apiFetch(
            `${API_URL}/api/capabilities/preflight?target_type=workflow&name=${encodeURIComponent(entry.name)}`,
          ),
          apiFetch(`${API_URL}/api/workflows/diagnostics`),
        ]);

        const validationPayload = await validationResponse.json().catch(() => null);
        const preflightPayload = preflightResponse.ok
          ? await preflightResponse.json() as CapabilityPreflightResponse
          : null;
        const diagnosticsPayload = diagnosticsResponse.ok
          ? await diagnosticsResponse.json() as WorkflowDiagnosticsPayload
          : null;
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(validationPayload && typeof validationPayload === "object" ? validationPayload : null);
        setStudioPreflight(preflightPayload);
        setStudioWorkflowDiagnostics(diagnosticsPayload);
        setStudioStatus(
          validationPayload?.valid === false
            ? `${entry.name} has draft validation errors`
            : preflightPayload?.ready
            ? `${entry.name} is runtime-ready`
            : `${entry.name} still has runtime blockers`,
        );
        return;
      }

      if (entry.entityType === "skill") {
        const response = await apiFetch(`${API_URL}/api/skills/validate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: studioDraft, file_name: fileName }),
        });
        const payload = await response.json().catch(() => null);
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(payload && typeof payload === "object" ? payload : null);
        if (!response.ok) {
          setStudioStatus(typeof payload?.detail === "string" ? payload.detail : `Failed to validate ${entry.name}`);
        } else if (payload?.valid === false) {
          setStudioStatus(`${entry.name} has draft validation errors`);
        } else if (Array.isArray(payload?.missing_tools) && payload.missing_tools.length > 0) {
          setStudioStatus(`${entry.name} saves cleanly but still needs runtime tools`);
        } else {
          setStudioStatus(`${entry.name} is valid and runtime-ready`);
        }
        return;
      }

      if (entry.entityType === "mcp") {
        const response = await apiFetch(`${API_URL}/api/mcp/servers/validate`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: entry.name,
            url: studioMcpUrl.trim(),
            description: studioMcpDescription.trim(),
            enabled: Boolean(entry.entity.details.enabled ?? true),
            headers:
              entry.entity.details.headers && typeof entry.entity.details.headers === "object"
                ? entry.entity.details.headers
                : null,
            auth_hint:
              typeof entry.entity.details.auth_hint === "string"
                ? entry.entity.details.auth_hint
                : "",
          }),
        });
        const payload = await response.json().catch(() => null);
        if (requestId !== studioValidationRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioMcpTestResult(payload && typeof payload === "object" ? payload : null);
        if (!response.ok) {
          setStudioStatus(
            typeof payload?.detail === "string" ? payload.detail : `${entry.name} test failed`,
          );
        } else if (payload?.valid === false) {
          const issues = Array.isArray(payload?.issues)
            ? payload.issues.filter((item: unknown): item is string => typeof item === "string")
            : [];
          setStudioStatus(
            issues.length > 0
              ? issues[0]
              : `${entry.name} config has validation issues`,
          );
        } else {
          const warnings = Array.isArray(payload?.warnings)
            ? payload.warnings.filter((item: unknown): item is string => typeof item === "string")
            : [];
          setStudioStatus(
            payload?.status === "auth_required"
              ? `${entry.name} config is valid but still needs auth`
              : warnings.length > 0
                ? warnings[0]
                : `${entry.name} config is ready to test`,
          );
        }
        return;
      }
    } catch {
      if (requestId === studioValidationRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioStatus(`Failed to validate ${entry.name}`);
      }
    } finally {
      if (requestId === studioValidationRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioBusy(null);
      }
    }
  }

  async function saveStudioDraft() {
    if (!selectedStudioEntry || selectedStudioEntry.entityType === "mcp") {
      await saveStudioMcpConfig();
      return;
    }
    const entry = selectedStudioEntry;
    if (entry.extensionId && !entry.packageReference) {
      setStudioStatus(`Reload extension packages before saving ${entry.name}`);
      return;
    }
    const entryId = entry.id;
    const fileName = managedFileName(entry.entity.details.file_path);
    const requestId = ++studioSaveRequestRef.current;
    setStudioBusy("save");
    setStudioStatus(`Saving ${entry.name}...`);
    try {
      if (entry.extensionId && entry.packageReference) {
        const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(entry.extensionId)}/source`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            reference: entry.packageReference,
            content: studioDraft,
          }),
        });
        const payload = await response.json().catch(() => null);
        if (!response.ok) {
          if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
            setStudioStatus(
              typeof payload?.detail === "string"
                ? payload.detail
                : `Failed to save ${entry.name}`,
            );
          }
          return;
        }
        await refreshCockpit();
        if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
        setStudioDraftValidation(
          payload?.validation && typeof payload.validation === "object"
            ? payload.validation as Record<string, unknown>
            : null,
        );
        setStudioStatus(
          entry.entityType === "extension_manifest"
            ? `${entry.packageDisplayName ?? entry.name} manifest saved`
            : `${entry.name} saved`,
        );
        appendOperatorFeed(
          entry.entityType === "extension_manifest"
            ? `${entry.packageDisplayName ?? entry.name} manifest saved`
            : `${entry.name} saved`,
          "success",
        );
        return;
      }

      const endpoint = entry.entityType === "workflow_definition"
        ? `${API_URL}/api/workflows/save`
        : `${API_URL}/api/skills/save`;
      const response = await apiFetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: studioDraft,
          file_name: fileName,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload?.detail;
        if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
          setStudioStatus(
            typeof detail === "string"
              ? detail
              : `Failed to save ${entry.name}`,
          );
          if (detail && typeof detail === "object") {
            setStudioDraftValidation(detail as Record<string, unknown>);
          }
        }
        return;
      }
      await refreshCockpit();
      if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
      await refreshStudioValidation();
      if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
      setStudioStatus(`${entry.name} saved`);
      appendOperatorFeed(`${entry.name} saved`, "success");
    } catch {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioStatus(`Failed to save ${entry.name}`);
      }
    } finally {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioBusy(null);
      }
    }
  }

  async function saveStudioMcpConfig() {
    if (!selectedStudioEntry || selectedStudioEntry.entityType !== "mcp") return;
    const entry = selectedStudioEntry;
    const entryId = entry.id;
    const requestId = ++studioSaveRequestRef.current;
    setStudioBusy("save");
    setStudioStatus(`Saving ${entry.name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/mcp/servers/${entry.name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url: studioMcpUrl.trim(),
          description: studioMcpDescription.trim(),
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
          setStudioStatus(
            typeof payload?.detail === "string" ? payload.detail : `Failed to save ${entry.name}`,
          );
        }
        return;
      }
      await refreshCockpit();
      if (requestId !== studioSaveRequestRef.current || studioSelectionRef.current !== entryId) return;
      setStudioStatus(`${entry.name} config saved`);
      appendOperatorFeed(`${entry.name} config saved`, "success");
    } catch {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioStatus(`Failed to save ${entry.name}`);
      }
    } finally {
      if (requestId === studioSaveRequestRef.current && studioSelectionRef.current === entryId) {
        setStudioBusy(null);
      }
    }
  }

  async function validateStudioExtensionPath() {
    const path = studioExtensionPath.trim();
    if (!path) {
      setStudioPackageStatus("Enter a local extension package path first");
      return;
    }
    setStudioBusy("extension-validate");
    setStudioPackagePreview(null);
    setStudioPackageStatus(`Validating ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/validate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setStudioPackageStatus(
          typeof payload?.detail === "string"
            ? payload.detail
            : `Failed to validate ${path}`,
        );
        return;
      }
      const preview = payload as ExtensionPathPreview;
      setStudioPackagePreview(preview);
      const issueCount = Array.isArray(payload?.results)
        ? payload.results.reduce((count: number, result: unknown) => {
          if (!result || typeof result !== "object" || Array.isArray(result)) return count;
          const issues = Array.isArray((result as { issues?: unknown }).issues)
            ? ((result as { issues?: unknown }).issues as unknown[]).length
            : 0;
          return count + issues;
        }, 0)
        : 0;
      const loadErrorCount = Array.isArray(payload?.load_errors) ? payload.load_errors.length : 0;
      const lifecyclePlan = preview.lifecycle_plan;
      const packageLabel = payload?.display_name ?? payload?.extension_id ?? path;
      const currentVersion = lifecyclePlan?.current_version;
      const candidateVersion = lifecyclePlan?.candidate_version ?? payload?.version;
      const location = lifecyclePlan?.current_location;
      const validationFailureSummary = [
        issueCount > 0 ? `${issueCount} doctor issue${issueCount === 1 ? "" : "s"}` : null,
        loadErrorCount > 0 ? `${loadErrorCount} load error${loadErrorCount === 1 ? "" : "s"}` : null,
      ].filter(Boolean).join(" and ");
      setStudioPackageStatus(
        issueCount > 0 || loadErrorCount > 0 || payload?.ok === false
          ? `${packageLabel} failed validation${validationFailureSummary ? ` with ${validationFailureSummary}` : ""}`
          : lifecyclePlan?.recommended_action === "update"
            ? `${packageLabel} can update ${currentVersion ?? "installed package"} -> ${candidateVersion ?? "candidate"}`
            : lifecyclePlan?.mode === "workspace_override"
              ? `${packageLabel} will install as a workspace override for the ${location ?? "bundled"} package`
              : lifecyclePlan?.recommended_action === "none"
                ? `${packageLabel} is already up to date`
                : `${packageLabel} is valid and installable`,
      );
    } catch {
      setStudioPackagePreview(null);
      setStudioPackageStatus(`Failed to validate ${path}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function scaffoldStudioSkillPack() {
    const packageName = studioScaffoldName.trim();
    const displayName = studioScaffoldDisplayName.trim() || packageName;
    if (!packageName) {
      setStudioPackageStatus("Enter a package slug before scaffolding");
      return;
    }
    setStudioBusy("extension-scaffold");
    setStudioPackagePreview(null);
    setStudioPackageStatus(`Scaffolding ${displayName}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/scaffold`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          package_name: packageName,
          display_name: displayName,
          kind: "capability-pack",
          contributions: ["skills"],
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setStudioPackageStatus(
          typeof payload?.detail === "string"
            ? payload.detail
            : `Failed to scaffold ${displayName}`,
        );
        return;
      }
      const scaffold = payload as ExtensionScaffoldResponse;
      setStudioExtensionPath(scaffold.path);
      setStudioPackagePreview(scaffold.preview);
      const scaffoldLabel = scaffold.preview.display_name ?? displayName;
      const invalidScaffold = scaffold.status !== "scaffolded" || scaffold.preview.ok === false;
      if (invalidScaffold) {
        const issueCount = Array.isArray(scaffold.preview.results)
          ? scaffold.preview.results.reduce((count, result) => count + (Array.isArray(result.issues) ? result.issues.length : 0), 0)
          : 0;
        setStudioPackageStatus(
          `${scaffoldLabel} scaffolded but needs fixes${issueCount > 0 ? ` (${issueCount} issue${issueCount === 1 ? "" : "s"})` : ""}`,
        );
        appendOperatorFeed(
          `Scaffolded extension package needs fixes: ${scaffoldLabel}`,
          "info",
        );
        return;
      }
      setStudioPackageStatus(
        `${scaffoldLabel} scaffolded with ${scaffold.created_files.length} file${scaffold.created_files.length === 1 ? "" : "s"}`,
      );
      appendOperatorFeed(`Scaffolded extension package: ${scaffoldLabel}`, "success");
    } catch {
      setStudioPackageStatus(`Failed to scaffold ${displayName}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function installStudioExtensionPath() {
    const path = studioExtensionPath.trim();
    if (!path) {
      setStudioPackageStatus("Enter a local extension package path first");
      return;
    }
    setStudioBusy("extension-install");
    setStudioPackageStatus(`Installing ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/install`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(payload, `Failed to install ${path}`, setStudioPackageStatus);
        return;
      }
      await refreshCockpit();
      setStudioPackagePreview(null);
      const extensionId = typeof payload?.extension?.id === "string" ? payload.extension.id : null;
      if (extensionId) {
        setStudioSelectedId(`extension:${extensionId}`);
      }
      setStudioPackageStatus(
        `${payload?.extension?.display_name ?? extensionId ?? path} installed`,
      );
      appendOperatorFeed(
        `Installed extension package: ${payload?.extension?.display_name ?? extensionId ?? path}`,
        "success",
      );
    } catch {
      setStudioPackageStatus(`Failed to install ${path}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function updateStudioExtensionPath() {
    const path = studioExtensionPath.trim();
    if (!path) {
      setStudioPackageStatus("Enter a local extension package path first");
      return;
    }
    setStudioBusy("extension-update");
    setStudioPackageStatus(`Updating ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(payload, `Failed to update ${path}`, setStudioPackageStatus);
        return;
      }
      await refreshCockpit();
      setStudioPackagePreview(null);
      const extensionId = typeof payload?.extension?.id === "string" ? payload.extension.id : null;
      if (extensionId) {
        setStudioSelectedId(`extension:${extensionId}`);
      }
      setStudioPackageStatus(
        `${payload?.extension?.display_name ?? extensionId ?? path} updated`,
      );
      appendOperatorFeed(
        `Updated extension package: ${payload?.extension?.display_name ?? extensionId ?? path}`,
        "success",
      );
    } catch {
      setStudioPackageStatus(`Failed to update ${path}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function setSelectedExtensionEnabled(enabled: boolean) {
    const extensionId = selectedExtensionPackage?.id;
    if (!extensionId) return;
    setStudioBusy(enabled ? "extension-enable" : "extension-disable");
    setStudioStatus(`${enabled ? "Enabling" : "Disabling"} ${selectedExtensionPackage.display_name}...`);
    try {
      const response = await apiFetch(
        `${API_URL}/api/extensions/${encodeURIComponent(extensionId)}/${enabled ? "enable" : "disable"}`,
        { method: "POST" },
      );
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(
          payload,
          `Failed to ${enabled ? "enable" : "disable"} ${selectedExtensionPackage.display_name}`,
          setStudioStatus,
        );
        return;
      }
      await refreshCockpit();
      setStudioStatus(
        `${selectedExtensionPackage.display_name} ${enabled ? "enabled" : "disabled"}`,
      );
      appendOperatorFeed(
        `${selectedExtensionPackage.display_name} ${enabled ? "enabled" : "disabled"}`,
        "success",
      );
    } catch {
      setStudioStatus(`Failed to ${enabled ? "enable" : "disable"} ${selectedExtensionPackage.display_name}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function saveSelectedExtensionMetadata() {
    const extensionId = selectedExtensionPackage?.id;
    if (!extensionId) return;
    let configPayload: Record<string, unknown>;
    try {
      const parsed = JSON.parse(studioExtensionConfigDraft);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        setStudioStatus("Extension metadata must be a JSON object");
        return;
      }
      configPayload = parsed as Record<string, unknown>;
    } catch {
      setStudioStatus("Extension metadata must be valid JSON");
      return;
    }
    setStudioBusy("extension-configure");
    setStudioStatus(`Saving metadata for ${selectedExtensionPackage.display_name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionId)}/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ config: configPayload }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(
          payload,
          `Failed to save metadata for ${selectedExtensionPackage.display_name}`,
          setStudioStatus,
        );
        return;
      }
      setStudioExtensionConfigDirty(false);
      await refreshCockpit();
      setStudioStatus(`${selectedExtensionPackage.display_name} metadata saved`);
      appendOperatorFeed(`${selectedExtensionPackage.display_name} metadata saved`, "success");
    } catch {
      setStudioStatus(`Failed to save metadata for ${selectedExtensionPackage.display_name}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function removeSelectedExtension() {
    const extensionId = selectedExtensionPackage?.id;
    if (!extensionId) return;
    setStudioBusy("extension-remove");
    setStudioStatus(`Removing ${selectedExtensionPackage.display_name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionId)}`, {
        method: "DELETE",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        await handleExtensionLifecycleFailure(
          payload,
          `Failed to remove ${selectedExtensionPackage.display_name}`,
          setStudioStatus,
        );
        return;
      }
      await refreshCockpit();
      setStudioSelectedId(null);
      setStudioStatus(`${selectedExtensionPackage.display_name} removed`);
      appendOperatorFeed(`${selectedExtensionPackage.display_name} removed`, "success");
    } catch {
      setStudioStatus(`Failed to remove ${selectedExtensionPackage.display_name}`);
    } finally {
      setStudioBusy(null);
    }
  }

  async function sendFeedback(interventionId: string, feedbackType: "helpful" | "not_helpful") {
    setFeedbackState((current) => ({ ...current, [interventionId]: "saving" }));

    try {
      const response = await apiFetch(`${API_URL}/api/observer/interventions/${interventionId}/feedback`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ feedback_type: feedbackType }),
      });
      const payload = await response.json();
      setFeedbackState((current) => ({
        ...current,
        [interventionId]: payload.recorded ? feedbackType : "failed",
      }));
    } catch {
      setFeedbackState((current) => ({ ...current, [interventionId]: "failed" }));
    }
  }

  async function handleApprovalDecision(approval: PendingApproval, decision: "approve" | "deny") {
    if (approvalState[approval.id] === "saving") return;
    if (!approvalActionAllowed(approval)) {
      setApprovalState((current) => ({
        ...current,
        [approval.id]: "locked: approval owner, scope, or expiry is unavailable",
      }));
      setOperatorStatus("Approval decision locked until the backend owner, scope, and expiry are current.");
      return;
    }
    if (approval.tool_name === "connector.send" && decision === "approve") {
      // #1309: a connector send is approved only where its exact message is shown (Settings → Accounts).
      setApprovalState((current) => ({ ...current, [approval.id]: "read the exact message in Accounts first" }));
      openSettingsSection("connectors");
      return;
    }
    setApprovalState((current) => ({ ...current, [approval.id]: "saving" }));

    try {
      const response = await apiFetch(`${API_URL}/api/approvals/${approval.id}/${decision}`, {
        method: "POST",
      });
      if (!response.ok) {
        setApprovalState((current) => ({ ...current, [approval.id]: "failed" }));
        return;
      }

      const payload = await response.json();
      const nextStatus = payload?.status ?? (decision === "approve" ? "approved" : "denied");
      setApprovalState((current) => ({ ...current, [approval.id]: nextStatus }));
      if (githubFollowthrough?.approvalId === approval.id) {
        setGithubFollowthrough((current) => current ? {
          ...current,
          approvalStatus: nextStatus === "approved"
            ? "approved"
            : nextStatus === "denied"
              ? "denied"
              : nextStatus === "expired"
                ? "expired"
                : "pending",
        } : current);
      }
      setPendingApprovals((current) => current.filter((item) => item.id !== approval.id));

      if (decision === "approve" && payload?.resume_message) {
        if (payload.session_id) {
          await openThread(payload.session_id);
        }
        appEventBus.emit("approval-resume", {
          sessionId: payload.session_id ?? approval.session_id ?? null,
          message: redactApprovalText(
            payload.resume_message,
            approval.approval_scope ?? approval.approval_context,
          ),
        });
      }
    } catch {
      setApprovalState((current) => ({ ...current, [approval.id]: "failed" }));
    }
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const message = composer.trim();
    if (!message || submitDisabled) return;
    const sent = await onSend(message);
    if (sent !== false) {
      setComposer("");
    }
  }

  function queueComposerDraft(message: string) {
    setComposer(message);
    inputRef.current?.focus();
  }

  async function dismissDesktopNotification(notificationId: string) {
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/${notificationId}/dismiss`, {
        method: "POST",
      });
      if (!response.ok) return;
      await refreshCockpit();
    } catch {
      // ignore
    }
  }

  async function dismissAllDesktopNotifications() {
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/dismiss-all`, {
        method: "POST",
      });
      if (!response.ok) return;
      await refreshCockpit();
    } catch {
      // ignore
    }
  }

  function queueArtifactWorkflowDraft(
    workflow: WorkflowInfo,
    artifactPath: string,
    producedArtifactTypes?: string[],
  ) {
    queueComposerDraft(buildWorkflowDraft(workflow, artifactPath, producedArtifactTypes));
  }

  async function activateStarterPack(pack: StarterPackInfo) {
    setOperatorStatus(`Bootstrapping ${pack.label}...`);
    try {
      const payload = await bootstrapCapability("starter_pack", pack.name, pack.label);
      if (payload.ready) {
        const command = payload.command || pack.sample_prompt;
        if (command) {
          queueComposerDraft(command);
          appendOperatorFeed(`${pack.label} drafted`, "success");
          setOperatorStatus(`${pack.label} drafted to command bar`);
        } else {
          setOperatorStatus(`${pack.label} is ready`);
        }
      }
    } catch {
      // bootstrapCapability already reports failures into the operator surface
    }
  }

  async function openThread(sessionIdToOpen: string | null | undefined) {
    if (!sessionIdToOpen) return false;
    if (useChatStore.getState().sessionId === sessionIdToOpen) {
      return true;
    }
    await switchSession(sessionIdToOpen, "restored");
    const opened = useChatStore.getState().sessionId === sessionIdToOpen;
    if (!opened) {
      setOperatorStatus("Unable to open that thread.");
    }
    return opened;
  }

  async function queueThreadDraft(message: string, sessionIdToOpen?: string | null) {
    if (sessionIdToOpen) {
      const opened = await openThread(sessionIdToOpen);
      if (!opened) return;
    }
    queueComposerDraft(message);
  }

  async function preflightCapability(targetType: "runbook" | "workflow" | "starter_pack", name: string) {
    const response = await apiFetch(
      `${API_URL}/api/capabilities/preflight?target_type=${encodeURIComponent(targetType)}&name=${encodeURIComponent(name)}`,
    );
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(payload?.detail || "Capability preflight failed");
    }
    return payload as CapabilityPreflightResponse;
  }

  async function bootstrapCapability(
    targetType: "runbook" | "workflow" | "starter_pack",
    name: string,
    label: string,
    preflight?: CapabilityPreflightResponse | null,
  ) {
    const response = await apiFetch(`${API_URL}/api/capabilities/bootstrap`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_type: targetType, name }),
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok || !payload) {
      const detail = payload?.detail || `Failed to bootstrap ${label}`;
      setOperatorStatus(detail);
      appendOperatorFeed(detail, "failed");
      const error = new Error(detail) as LoggedOperatorError;
      error.operatorLogged = true;
      throw error;
    }
    const result = payload as CapabilityBootstrapResponse;
    await refreshCockpit();
    rememberDoctorPlan({
      label,
      source: targetType,
      availability: result.availability,
      blockingReasons: result.blocking_reasons ?? [],
      autorepairActions: preflight?.autorepair_actions ?? [],
      recommendedActions: preflight?.recommended_actions ?? [],
      manualActions: result.manual_actions ?? [],
      appliedActions: (result.applied_actions ?? []).map((action) => formatCapabilityAction(action)),
      command: result.command ?? preflight?.command ?? null,
      riskLevel: result.risk_level ?? preflight?.risk_level ?? null,
      executionBoundaries: result.execution_boundaries ?? preflight?.execution_boundaries ?? [],
    });
    if (result.applied_actions?.length) {
      appendOperatorFeed(
        `${label}: ${result.applied_actions.map((action) => formatCapabilityAction(action)).join(" · ")}`,
        result.ready ? "success" : "info",
      );
    }
    if (!result.ready && result.manual_actions?.length) {
      appendOperatorFeed(
        `${label}: ${result.manual_actions.map((action) => formatCapabilityAction(action)).join(" · ")}`,
        "info",
      );
    }
    if (result.ready) {
      setOperatorStatus(`${label} ready`);
    } else {
      setOperatorStatus(
        result.blocking_reasons?.[0]
          ? `${label} still blocked: ${result.blocking_reasons[0]}`
          : `${label} still blocked`,
      );
    }
    return result;
  }

  async function executeRunbook(runbook: RunbookInfo) {
    setOperatorStatus(`Preflighting ${runbook.label}...`);
    try {
      const preflight = await preflightCapability("runbook", runbook.id);
      if (!preflight.ready) {
        const bootstrap = await bootstrapCapability("runbook", runbook.id, runbook.label, preflight);
        if (bootstrap.ready && bootstrap.command) {
          queueComposerDraft(bootstrap.command);
          appendOperatorFeed(`${runbook.label} drafted`, "success");
        }
        return;
      }
      if (preflight.command) {
        queueComposerDraft(preflight.command);
        setOperatorStatus(`${runbook.label} drafted to command bar`);
        appendOperatorFeed(`${runbook.label} drafted`, "success");
      } else if (runbook.action) {
        await runCapabilityAction(runbook.action);
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : "Capability preflight failed";
      if (!(error instanceof Error && (error as LoggedOperatorError).operatorLogged)) {
        setOperatorStatus(message);
        appendOperatorFeed(message, "failed");
      }
    }
  }

  async function repairWorkflowReplay(workflow: WorkflowRunRecord) {
    const actions: CapabilityAction[] = Array.isArray(workflow.replayRecommendedActions)
      ? workflow.replayRecommendedActions.flatMap((item) => {
          if (
            !item
            || typeof item !== "object"
            || typeof item.type !== "string"
            || typeof item.label !== "string"
          ) {
            return [];
          }
          return [item as unknown as CapabilityAction];
        })
      : [];
    if (!actions.length) {
      setOperatorStatus(`No replay repair actions available for ${workflow.workflowName}`);
      appendOperatorFeed(`No replay repair actions available for ${workflow.workflowName}`, "failed");
      return;
    }
    await runCapabilityActions(actions, `${workflow.workflowName} replay`, workflow);
  }

  function failedWorkflowStep(workflow: WorkflowRunRecord): WorkflowStepRecord | null {
    return (
      workflow.stepRecords?.find((step) =>
        step.status !== "succeeded" || workflow.continuedErrorSteps.includes(step.id),
      ) ?? null
    );
  }

  function workflowStepFocusRecords(workflow: WorkflowRunRecord): WorkflowStepRecord[] {
    const records = workflow.stepRecords ?? [];
    return [...records]
      .sort((left, right) => {
        const leftPriority =
          left.status !== "succeeded" || workflow.continuedErrorSteps.includes(left.id)
            ? 0
            : left.isRecoverable || (left.recoveryActions?.length ?? 0) > 0
              ? 1
              : left.artifactPaths.length > 0
                ? 2
                : 3;
        const rightPriority =
          right.status !== "succeeded" || workflow.continuedErrorSteps.includes(right.id)
            ? 0
            : right.isRecoverable || (right.recoveryActions?.length ?? 0) > 0
              ? 1
              : right.artifactPaths.length > 0
                ? 2
                : 3;
        if (leftPriority !== rightPriority) return leftPriority - rightPriority;
        return right.index - left.index;
      })
      .slice(0, 3);
  }

  function queueWorkflowStepContext(workflow: WorkflowRunRecord, step: WorkflowStepRecord) {
    const outputPath = step.artifactPaths[0];
    const parts = [
      `Review workflow "${workflow.workflowName}" step "${step.id}" (${step.tool}).`,
      outputPath ? `Latest step output: "${outputPath}".` : null,
      step.errorSummary ? `Current failure: ${step.errorSummary}.` : null,
      step.resultSummary ? `Latest result: ${step.resultSummary}.` : null,
      step.recoveryHint ? `Recovery hint: ${step.recoveryHint}.` : null,
    ].filter((part): part is string => typeof part === "string" && part.trim().length > 0);
    queueComposerDraft(parts.join(" "));
  }

  function queueWorkflowOutputContext(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const outputPath = resolved.artifacts[0]?.filePath ?? resolved.artifactPaths[0];
    if (!outputPath) return;
    queueComposerDraft(`Use the workspace file "${outputPath}" as context for the next action.`);
  }

  function workflowPrimaryOutputPath(workflow: WorkflowRunRecord | null | undefined): string | null {
    if (!workflow) return null;
    const resolved = resolveWorkflowRun(workflow);
    return resolved.artifacts[0]?.filePath ?? resolved.artifactPaths[0] ?? null;
  }

  function workflowsForArtifactRecord(artifact: ArtifactRecord): WorkflowRunRecord[] {
    const seen = new Set<string>();
    return artifactLineageRunsWithArtifacts
      .map((workflow) => resolveWorkflowRun(workflow))
      .map((workflow) => {
        const exactArtifact = workflow.artifacts.some((entry) => entry.id === artifact.id);
        const sessionPathMatch = workflow.artifacts.some((entry) => (
          entry.filePath === artifact.filePath
          && (entry.sessionId ?? workflow.sessionId ?? null) === (artifact.sessionId ?? null)
        ));
        const sessionArtifactPathMatch = workflow.artifactPaths.includes(artifact.filePath)
          && (workflow.sessionId ?? null) === (artifact.sessionId ?? null);
        const score = exactArtifact ? 3 : sessionPathMatch ? 2 : sessionArtifactPathMatch ? 1 : 0;
        return { workflow, score };
      })
      .filter((entry) => entry.score > 0)
      .filter((workflow) => {
        const key = workflow.workflow.runIdentity ?? workflow.workflow.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .sort((left, right) => right.score - left.score || compareWorkflowRunsNewestFirst(left.workflow, right.workflow))
      .map((entry) => entry.workflow);
  }

  function resolveArtifactLineage(artifact: ArtifactRecord | null | undefined): ArtifactLineageResolution {
    if (!artifact) {
      return {
        sourceWorkflow: null,
        candidateWorkflows: [],
        ambiguous: false,
        unresolvedReason: "unavailable",
      };
    }
    const candidates = workflowsForArtifactRecord(artifact);
    if (candidates.length === 0) {
      return {
        sourceWorkflow: null,
        candidateWorkflows: [],
        ambiguous: false,
        unresolvedReason: "unavailable",
      };
    }
    const candidateFamilies = new Set(candidates.map((workflow) => workflowFamilyRootIdentity(workflow)));
    if (candidateFamilies.size === 1) {
      return {
        sourceWorkflow: candidates[0] ?? null,
        candidateWorkflows: candidates,
        ambiguous: false,
        unresolvedReason: null,
      };
    }
    if (candidates.length > 1) {
      return {
        sourceWorkflow: null,
        candidateWorkflows: candidates,
        ambiguous: true,
        unresolvedReason: "ambiguous",
      };
    }
    return {
      sourceWorkflow: candidates[0] ?? null,
      candidateWorkflows: candidates,
      ambiguous: false,
      unresolvedReason: null,
    };
  }

  function artifactSourceWorkflow(artifact: ArtifactRecord | null | undefined): WorkflowRunRecord | null {
    return resolveArtifactLineage(artifact).sourceWorkflow;
  }

  function artifactSourceOutputSurfaceTypes(artifact: ArtifactRecord | null | undefined): string[] | undefined {
    const sourceWorkflow = artifactSourceWorkflow(artifact);
    if (!sourceWorkflow) return undefined;
    return workflowDefinitionByName.get(sourceWorkflow.workflowName)?.output_surface_artifact_types;
  }

  function artifactCompatibleFollowOnWorkflows(artifact: ArtifactRecord | null | undefined): WorkflowInfo[] {
    if (!artifact) return [];
    const sourceWorkflow = artifactSourceWorkflow(artifact);
    const excludeWorkflowNames = sourceWorkflow
      ? [sourceWorkflow.workflowName, sourceWorkflow.toolName]
      : [];
    return compatibleArtifactWorkflows(
      artifact.filePath,
      artifactSourceOutputSurfaceTypes(artifact),
      excludeWorkflowNames,
    );
  }

  function artifactRelatedFamilyOutputs(artifact: ArtifactRecord | null | undefined): WorkflowFamilyArtifactOutput[] {
    if (!artifact) return [];
    const sourceWorkflow = artifactSourceWorkflow(artifact);
    if (!sourceWorkflow) return [];
    return workflowFamilyArtifactOutputs(sourceWorkflow).filter((output) => output.filePath !== artifact.filePath);
  }

  function artifactPrimaryRelatedOutput(
    artifact: ArtifactRecord | null | undefined,
  ): WorkflowFamilyArtifactOutput | null {
    return artifactRelatedFamilyOutputs(artifact)[0] ?? null;
  }

  function artifactLatestFailureContext(
    artifact: ArtifactRecord | null | undefined,
  ): { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null {
    return workflowOwnFailureContext(artifactSourceWorkflow(artifact));
  }

  function artifactLineageCandidateRuns(
    artifact: ArtifactRecord | null | undefined,
  ): WorkflowRunRecord[] {
    const lineage = resolveArtifactLineage(artifact);
    if (!lineage.ambiguous) return [];
    return lineage.candidateWorkflows.slice(0, 4);
  }

  function artifactInspectorSummary(artifact: ArtifactRecord | null | undefined): string[] {
    if (!artifact) return [];
    const lineage = resolveArtifactLineage(artifact);
    const sourceWorkflow = lineage.sourceWorkflow;
    const followOnWorkflows = artifactCompatibleFollowOnWorkflows(artifact);
    const relatedOutputs = artifactRelatedFamilyOutputs(artifact);
    const summary: string[] = [];
    if (sourceWorkflow) {
      summary.push(`source ${sourceWorkflow.workflowName}`);
      summary.push(workflowSupervisionLabel(sourceWorkflow));
      if (workflowCanContinue(sourceWorkflow)) {
        summary.push("continue available");
      }
    }
    if (lineage.ambiguous) {
      summary.push(`source ambiguous (${lineage.candidateWorkflows.length} candidates)`);
    } else if (!sourceWorkflow) {
      summary.push("source unavailable");
    }
    if (followOnWorkflows.length > 0) {
      summary.push(`${followOnWorkflows.length} follow-on ${followOnWorkflows.length === 1 ? "workflow" : "workflows"}`);
    }
    if (relatedOutputs.length > 0) {
      summary.push(`${relatedOutputs.length} related ${relatedOutputs.length === 1 ? "output" : "outputs"}`);
    }
    return summary;
  }

  function queueArtifactOutputComparison(
    artifact: ArtifactRecord | null | undefined,
    relatedOutputPath: string | null | undefined,
  ) {
    if (!artifact || !relatedOutputPath || relatedOutputPath === artifact.filePath) return;
    queueComposerDraft(
      `Compare the workspace files "${artifact.filePath}" and "${relatedOutputPath}". `
      + "Summarize the key differences, what changed between these artifact outputs, and which file is the better base for the next step.",
    );
  }

  function queueArtifactFollowOnPlan(artifact: ArtifactRecord | null | undefined) {
    if (!artifact) return;
    const lineage = resolveArtifactLineage(artifact);
    const sourceWorkflow = lineage.sourceWorkflow;
    const followOnWorkflows = artifactCompatibleFollowOnWorkflows(artifact).slice(0, 4);
    const relatedOutputs = artifactRelatedFamilyOutputs(artifact).slice(0, 4);
    const latestFailure = workflowLatestFailureContext(sourceWorkflow);
    if (!sourceWorkflow && !lineage.ambiguous && followOnWorkflows.length === 0 && relatedOutputs.length === 0) {
      queueComposerDraft(`Use the workspace file "${artifact.filePath}" as context for the next action.`);
      return;
    }
    const parts = [
      `Review next steps for artifact "${artifact.filePath}".`,
      sourceWorkflow
        ? `Source workflow: "${sourceWorkflow.workflowName}" (${sourceWorkflow.summary}).`
        : null,
      lineage.ambiguous
        ? `Source workflow is ambiguous across ${lineage.candidateWorkflows.length} recent runs, so do not assume a single source run.`
        : null,
      !sourceWorkflow && !lineage.ambiguous
        ? "A verified source workflow is not available in the current lineage window."
        : null,
      sourceWorkflow && workflowCanContinue(sourceWorkflow)
        ? `The source workflow can continue from its current state.`
        : null,
      latestFailure?.step.errorSummary
        ? `Latest source failure: ${latestFailure.step.errorSummary}.`
        : null,
      followOnWorkflows.length > 0
        ? `Compatible follow-on workflows: ${followOnWorkflows.map((workflow) => `"${workflow.name}"`).join(", ")}.`
        : null,
      relatedOutputs.length > 0
        ? `Related family outputs: ${relatedOutputs.map((output) => `"${output.filePath}"`).join(", ")}.`
        : null,
      "Recommend whether to continue the source workflow, compare against a related output, or run one of the compatible follow-on workflows.",
    ].filter((part): part is string => typeof part === "string" && part.trim().length > 0);
    queueComposerDraft(parts.join(" "));
  }

  function queueArtifactTopFollowOnWorkflowDraft(artifact: ArtifactRecord | null | undefined) {
    if (!artifact) return;
    const workflow = artifactCompatibleFollowOnWorkflows(artifact)[0];
    if (!workflow) {
      queueArtifactFollowOnPlan(artifact);
      return;
    }
    queueArtifactWorkflowDraft(workflow, artifact.filePath, artifactSourceOutputSurfaceTypes(artifact));
  }

  function primaryArtifactShortcutTarget(): ArtifactRecord | null {
    if (selectedInspector?.kind === "artifact") {
      return selectedInspector.artifact;
    }
    return primaryEvidenceEntry?.artifact ?? artifacts[0] ?? null;
  }

  function openPrimaryArtifactSourceRun() {
    const artifact = primaryArtifactShortcutTarget();
    if (!artifact) return;
    inspectWorkflowRun(artifactSourceWorkflow(artifact));
  }

  function continuePrimaryArtifactSourceRun() {
    const artifact = primaryArtifactShortcutTarget();
    if (!artifact) return;
    continueWorkflowRun(artifactSourceWorkflow(artifact));
  }

  function queuePrimaryArtifactSourceFailure() {
    const artifact = primaryArtifactShortcutTarget();
    if (!artifact) return;
    const sourceFailure = artifactLatestFailureContext(artifact);
    if (!sourceFailure) return;
    queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step);
  }

  function queuePrimaryArtifactRelatedOutputComparison() {
    const artifact = primaryArtifactShortcutTarget();
    if (!artifact) return;
    queueArtifactOutputComparison(artifact, artifactPrimaryRelatedOutput(artifact)?.filePath);
  }

  function inspectPrimaryArtifactEntry() {
    const artifact = primaryArtifactShortcutTarget();
    if (!artifact) return;
    setSelectedInspector({ kind: "artifact", artifact });
  }

  function queueWorkflowOutputComparison(
    currentWorkflow: WorkflowRunRecord | null | undefined,
    relatedWorkflow: WorkflowRunRecord | null | undefined,
    relatedOutputPathOverride?: string | null,
  ) {
    const currentOutputPath = workflowPrimaryOutputPath(currentWorkflow);
    const relatedOutputPath = relatedOutputPathOverride ?? workflowPrimaryOutputPath(relatedWorkflow);
    if (!currentOutputPath || !relatedOutputPath) return;
    queueComposerDraft(
      `Compare the workspace files "${currentOutputPath}" and "${relatedOutputPath}". `
      + "Summarize the key differences, what changed between these workflow outputs, and whether the related branch improved the result.",
    );
  }

  function queueWorkflowFamilyPlan(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const currentOutputPath = workflowPrimaryOutputPath(resolved);
    const bestContinuation = workflowBestContinuationRun(resolved);
    const latestFailure = workflowFailureLineage(resolved)[0] ?? null;
    const familyOutputs = workflowFamilyArtifactOutputs(resolved).slice(0, 3);
    if (!currentOutputPath && !bestContinuation && !latestFailure && familyOutputs.length === 0) return;
    const parts = [
      `Review workflow family state for "${resolved.workflowName}".`,
      currentOutputPath ? `Current output: "${currentOutputPath}".` : null,
      bestContinuation
        ? [
            `Best continuation: "${bestContinuation.summary}"`,
            workflowPrimaryOutputPath(bestContinuation)
              ? `latest output "${workflowPrimaryOutputPath(bestContinuation)}"`
              : null,
          ].filter((part): part is string => typeof part === "string" && part.length > 0).join(" with ")
        : null,
      latestFailure ? `Latest family failure: "${latestFailure.summary}".` : null,
      familyOutputs.length > 0
        ? `Related reusable outputs: ${familyOutputs.map((output) => `"${output.filePath}"`).join(", ")}.`
        : null,
      "Recommend the best next step, whether to continue a branch, compare outputs, or reuse one of the related outputs.",
    ].filter((part): part is string => typeof part === "string" && part.trim().length > 0);
    queueComposerDraft(parts.join(" "));
  }
  function queueWorkflowLatestFailureContext(workflow: WorkflowRunRecord | null | undefined) {
    const latestFailure = workflowLatestFailureContext(workflow);
    if (!latestFailure) return;
    queueWorkflowStepContext(latestFailure.workflow, latestFailure.step);
  }
  function queueWorkflowRecoveryDraft(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const failedStep = failedWorkflowStep(resolved);
    if (resolved.retryFromStepDraft) {
      void queueLiveWorkflowResumePlan(resolved, {
        action: "retry",
        stepId: failedStep?.id ?? resolved.resumeFromStep,
        fallbackDraft: resolved.retryFromStepDraft,
        label: resolved.workflowName,
      });
      return;
    }
    if (resolved.replayAllowed !== false) {
      void queueLiveWorkflowResumePlan(resolved, {
        action: "replay",
        fallbackDraft: resolved.replayDraft ?? buildWorkflowReplayDraft(resolved),
        label: resolved.workflowName,
      });
    }
  }

  function primaryWorkflowShortcutTarget(): WorkflowRunRecord | null {
    const candidates = [
      primaryWorkflowTriageEntry?.workflow ?? null,
      ...workspaceWorkflowRunsWithArtifacts,
    ]
      .filter((workflow): workflow is WorkflowRunRecord => workflow != null)
      .map((workflow) => resolveWorkflowRun(workflow));
    return (
      candidates.find((workflow) => workflowStepFocusRecords(workflow).length > 0)
      ?? candidates.find((workflow) => (workflow.artifacts[0]?.filePath ?? workflow.artifactPaths[0]) != null)
      ?? candidates[0]
      ?? null
    );
  }

  function inspectPrimaryWorkflowEntry() {
    inspectWorkflowRun(primaryWorkflowShortcutTarget());
  }

  async function toggleWorkflow(workflow: WorkflowInfo, enabled: boolean) {
    setOperatorStatus(`${enabled ? "Enabling" : "Disabling"} ${workflow.name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/workflows/${workflow.name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!response.ok) {
        setOperatorStatus(`Failed to update ${workflow.name}`);
        appendOperatorFeed(`Failed to update workflow ${workflow.name}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${workflow.name} ${enabled ? "enabled" : "disabled"}`);
      appendOperatorFeed(`${workflow.name} ${enabled ? "enabled" : "disabled"}`, "success");
    } catch {
      setOperatorStatus(`Failed to update ${workflow.name}`);
      appendOperatorFeed(`Failed to update workflow ${workflow.name}`, "failed");
    }
  }

  async function installCatalogItem(item: CatalogItemInfo) {
    setOperatorStatus(`Installing ${item.name}...`);
    rememberDoctorPlan({
      label: item.name,
      source: `catalog ${item.type}`,
      availability: item.installed ? "installed" : "missing",
      blockingReasons: item.missing_tools?.length ? [`missing tools: ${item.missing_tools.join(", ")}`] : [],
      autorepairActions: [],
      recommendedActions: item.recommended_actions ?? [],
      manualActions: item.recommended_actions ?? [],
      appliedActions: [],
      command: null,
      riskLevel: null,
      executionBoundaries: [],
    });
    try {
      const identifier = item.catalog_id ?? item.name;
      const response = await apiFetch(`${API_URL}/api/catalog/install/${encodeURIComponent(identifier)}`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setOperatorStatus(payload?.detail || `Failed to install ${item.name}`);
        appendOperatorFeed(`Failed to install ${item.name}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${item.name} installed`);
      appendOperatorFeed(`${item.name} installed`, "success");
    } catch {
      setOperatorStatus(`Failed to install ${item.name}`);
      appendOperatorFeed(`Failed to install ${item.name}`, "failed");
    }
  }

  async function sendTestNativeNotification() {
    setOperatorStatus("Sending native notification test...");
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/test`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        setOperatorStatus(payload?.detail || "Failed to send native test notification");
        appendOperatorFeed("Failed to send native test notification", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`Queued native test: ${payload?.title ?? "Seraph test notification"}`);
      appendOperatorFeed("Queued native test notification", "success");
    } catch {
      setOperatorStatus("Failed to send native test notification");
      appendOperatorFeed("Failed to send native test notification", "failed");
    }
  }

  async function runCapabilityActions(
    actions: CapabilityAction[],
    label: string,
    workflow?: WorkflowRunRecord | null,
  ) {
    if (workflow) {
      const authority = workflowRecoveryAuthority(workflow);
      if (!authority.allowed) {
        setOperatorStatus(`Workflow repair blocked ${label}: ${authority.reason}.`);
        return;
      }
    }
    const allowedActions = actions.filter((action) => SUPPORTED_CAPABILITY_ACTION_TYPES.has(action.type));
    if (allowedActions.length === 0) {
      setOperatorStatus(`No safe repair actions available for ${label}`);
      appendOperatorFeed(`No safe repair actions available for ${label}`, "failed");
      return;
    }
    const requiresStepByStepExecution = (
      allowedActions.length > 1
      && allowedActions.some((action) => !isLowRiskBatchCapabilityAction(action))
    );
    if (requiresStepByStepExecution) {
      const actionSummary = allowedActions.map((action) => formatCapabilityAction(action)).join(" · ");
      setOperatorStatus(`${label} requires step-by-step execution`);
      appendOperatorFeed(
        `${label} requires step-by-step execution: ${actionSummary}`,
        "info",
      );
      return;
    }
    setOperatorStatus(`Repairing ${label}...`);
    let completed = true;
    for (const action of allowedActions) {
      const result = await runCapabilityAction(action);
      completed = completed && result;
    }
    if (!completed) {
      return;
    }
    setOperatorStatus(`${label} repair sequence applied`);
    appendOperatorFeed(`${label} repair sequence applied`, "success");
  }

  async function runCapabilityAction(action: CapabilityAction | null | undefined): Promise<boolean> {
    if (!action) return false;
    switch (action.type) {
      case "enable_extension":
        if (action.name) return enableExtensionPackage(action.name, typeof action.target === "string" ? action.target : undefined);
        return false;
      case "toggle_skill": {
        const skill = skills.find((item) => item.name === action.name);
        if (skill) await toggleSkill(skill);
        return true;
      }
      case "toggle_workflow": {
        const workflow = workflows.find((item) => item.name === action.name);
        if (workflow) await toggleWorkflow(workflow, Boolean(action.enabled));
        return true;
      }
      case "toggle_mcp_server": {
        const server = mcpServers.find((item) => item.name === action.name);
        if (server) await toggleMcpServer(server);
        return true;
      }
      case "test_mcp_server": {
        const server = mcpServers.find((item) => item.name === action.name);
        if (server) await testMcpServer(server);
        return true;
      }
      case "test_native_notification":
        await sendTestNativeNotification();
        return true;
      case "set_tool_policy":
        if (action.mode === "safe" || action.mode === "balanced" || action.mode === "full") {
          await updateToolPolicy(action.mode);
        }
        return true;
      case "set_mcp_policy":
        if (action.mode === "disabled" || action.mode === "approval" || action.mode === "full") {
          await updateMcpPolicy(action.mode);
        }
        return true;
      case "install_catalog_item": {
        const item = catalogItems.find((entry) => entry.name === action.name || entry.catalog_id === action.name);
        if (item) await installCatalogItem(item);
        return true;
      }
      case "activate_starter_pack": {
        const pack = starterPacks.find((entry) => entry.name === action.name);
        if (pack) await activateStarterPack(pack);
        return true;
      }
      case "draft_workflow": {
        const workflow = workflows.find((entry) => entry.name === action.name);
        if (workflow) queueComposerDraft(buildWorkflowDraft(workflow));
        return true;
      }
      case "open_settings":
        setSettingsPanelOpen(true);
        return true;
      default:
        return false;
    }
  }

  async function updateToolPolicy(mode: ToolPolicyMode) {
    if (toolPolicyMode === mode) return;
    setOperatorStatus(`Setting tool policy to ${formatOperatorMode(mode)}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/settings/tool-policy-mode`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      if (!response.ok) {
        setOperatorStatus("Failed to update tool policy");
        appendOperatorFeed("Failed to update tool policy", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`Tool policy set to ${formatOperatorMode(mode)}`);
      appendOperatorFeed(`Tool policy set to ${formatOperatorMode(mode)}`, "success");
    } catch {
      setOperatorStatus("Failed to update tool policy");
      appendOperatorFeed("Failed to update tool policy", "failed");
    }
  }

  async function updateMcpPolicy(mode: McpPolicyMode) {
    if (mcpPolicyMode === mode) return;
    setOperatorStatus(`Setting MCP policy to ${formatOperatorMode(mode)}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/settings/mcp-policy-mode`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      if (!response.ok) {
        setOperatorStatus("Failed to update MCP policy");
        appendOperatorFeed("Failed to update MCP policy", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`MCP policy set to ${formatOperatorMode(mode)}`);
      appendOperatorFeed(`MCP policy set to ${formatOperatorMode(mode)}`, "success");
    } catch {
      setOperatorStatus("Failed to update MCP policy");
      appendOperatorFeed("Failed to update MCP policy", "failed");
    }
  }

  async function toggleSkill(skill: SkillInfo) {
    setOperatorStatus(`${skill.enabled ? "Disabling" : "Enabling"} ${skill.name}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/skills/${skill.name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !skill.enabled }),
      });
      if (!response.ok) {
        setOperatorStatus(`Failed to update ${skill.name}`);
        appendOperatorFeed(`Failed to update skill ${skill.name}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${skill.name} ${skill.enabled ? "disabled" : "enabled"}`);
      appendOperatorFeed(`${skill.name} ${skill.enabled ? "disabled" : "enabled"}`, "success");
    } catch {
      setOperatorStatus(`Failed to update ${skill.name}`);
      appendOperatorFeed(`Failed to update skill ${skill.name}`, "failed");
    }
  }

  async function enableExtensionPackage(extensionId: string, displayName?: string): Promise<boolean> {
    const extensionPackage = extensionPackages.find((item) => item.id === extensionId);
    const label = displayName ?? extensionPackage?.display_name ?? extensionId;
    setOperatorStatus(`Enabling ${label}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionId)}/enable`, {
        method: "POST",
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const approvalHandled = await handleExtensionLifecycleFailure(
          payload,
          `Failed to enable ${label}`,
          setOperatorStatus,
        );
        if (!approvalHandled) {
          appendOperatorFeed(`Failed to enable extension ${label}`, "failed");
        }
        return false;
      }
      await refreshCockpit();
      setOperatorStatus(`${label} enabled`);
      appendOperatorFeed(`${label} enabled`, "success");
      return true;
    } catch {
      setOperatorStatus(`Failed to enable ${label}`);
      appendOperatorFeed(`Failed to enable extension ${label}`, "failed");
      return false;
    }
  }

  async function toggleMcpServer(server: McpServerInfo) {
    setOperatorStatus(`${server.enabled ? "Disabling" : "Enabling"} ${server.name}...`);
    try {
      const packagedServer = server.source === "extension" && !!server.extension_id && !!server.extension_reference;
      const response = await apiFetch(
        packagedServer
          ? `${API_URL}/api/extensions/${encodeURIComponent(server.extension_id ?? "")}/connectors/enabled`
          : `${API_URL}/api/mcp/servers/${server.name}`,
        packagedServer
          ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reference: server.extension_reference, enabled: !server.enabled }),
          }
          : {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: !server.enabled }),
          },
      );
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const approvalHandled = await handleExtensionLifecycleFailure(
          payload,
          `Failed to update ${server.name}`,
          setOperatorStatus,
        );
        if (!approvalHandled) {
          appendOperatorFeed(`Failed to update MCP ${server.name}`, "failed");
        }
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${server.name} ${server.enabled ? "disabled" : "enabled"}`);
      appendOperatorFeed(`${server.name} ${server.enabled ? "disabled" : "enabled"}`, "success");
    } catch {
      setOperatorStatus(`Failed to update ${server.name}`);
      appendOperatorFeed(`Failed to update MCP ${server.name}`, "failed");
    }
  }

  async function testMcpServer(server: McpServerInfo) {
    setOperatorStatus(`Testing ${server.name}...`);
    try {
      const packagedServer = server.source === "extension" && !!server.extension_id && !!server.extension_reference;
      const response = await apiFetch(
        packagedServer
          ? `${API_URL}/api/extensions/${encodeURIComponent(server.extension_id ?? "")}/connectors/test`
          : `${API_URL}/api/mcp/servers/${server.name}/test`,
        packagedServer
          ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reference: server.extension_reference }),
          }
          : { method: "POST" },
      );
      const payload = await response.json();
      if (!response.ok) {
        setOperatorStatus(payload.detail || `${server.name} test failed`);
        appendOperatorFeed(`${server.name} test failed`, "failed");
        return;
      }
      if (payload.status === "ok") {
        setOperatorStatus(`${server.name}: OK — ${payload.tool_count} tools`);
        appendOperatorFeed(`${server.name}: OK — ${payload.tool_count} tools`, "success");
      } else {
        setOperatorStatus(payload.message || `${server.name}: ${payload.status}`);
        appendOperatorFeed(`${server.name}: ${payload.status}`, "info");
      }
      await refreshCockpit();
    } catch {
      setOperatorStatus(`${server.name}: connection failed`);
      appendOperatorFeed(`${server.name}: connection failed`, "failed");
    }
  }

  function renderInspectorWindow() {
    return (
      <CockpitWorkspaceWindow
        panelId="inspector_pane"
        title="Selected item"
        meta={selectedInspector ? selectedInspector.kind : "nothing selected"}
        hint={COCKPIT_WINDOW_HINTS.inspector}
        showHint={cockpitHintsEnabled}
        minWidth={480}
        minHeight={240}
        onClose={() => closeWindowPane("inspector_pane")}
      >
        <section className="cockpit-panel cockpit-panel--embedded">
          <div className="cockpit-feed">{renderInspector()}</div>
        </section>
      </CockpitWorkspaceWindow>
    );
  }

  /**
   * In the Connections section (not the floating Windows workspace), each
   * panel below "What's connected" sits in a closed fold that mounts its
   * content on first open (#1368 slice 7). Windows mode is unchanged.
   */
  function foldInConnections(summary: string, content: ReactNode): ReactNode {
    if (!connectionsDocked) return content;
    return <Fold framed lazy summary={summary}>{content}</Fold>;
  }

  function renderInspector() {
    if (!selectedInspector) {
      return (
        <div className="cockpit-empty">
          Pick a run, approval, event or recent result and its details appear here.
        </div>
      );
    }

    let title = "";
    let meta = "";
    let body = "";
    let details: Record<string, unknown> = {};
    const selectedWorkflow = selectedInspector?.kind === "workflow"
      ? resolveWorkflowRun(selectedInspector.workflow)
      : null;
    const selectedWorkflowAuthority = selectedWorkflow ? workflowRecoveryAuthority(selectedWorkflow) : null;
    const selectedWorkflowApproval = selectedWorkflow ? approvalForWorkflow(selectedWorkflow) : null;
    const selectedWorkflowLatestBranch = selectedWorkflow ? workflowLatestBranchRun(selectedWorkflow) : null;
    const selectedWorkflowBestContinuation = selectedWorkflow ? workflowBestContinuationRun(selectedWorkflow) : null;
    const selectedWorkflowCheckpointActions = selectedWorkflow ? workflowCheckpointActions(selectedWorkflow) : [];
    const selectedWorkflowHistorySummary = selectedWorkflow ? workflowHistorySummary(selectedWorkflow) : [];
    const selectedBrowserArtifact = selectedInspector.kind === "artifact"
      ? selectedInspector.artifact
      : null;
    const selectedBrowserResult = selectedBrowserArtifact?.browserResult ?? null;
    const browserResultRequested = selectedBrowserArtifact?.browserResultRequested === true;
    const selectedCalendarResult = selectedBrowserArtifact?.calendarResult ?? null;
    const calendarResultRequested = selectedBrowserArtifact?.calendarResultRequested === true;
    const selectedWorkflowName = selectedWorkflow?.workflowName ?? "workflow";
    const selectedWorkflowCheckpointDraftByStep = new Map(
      selectedWorkflowCheckpointActions.map((action) => [action.stepId, action.draft]),
    );

    if (selectedInspector.kind === "approval") {
      const approval = selectedInspector.approval;
      const owner = displayApprovalOwnerMetadata(approval);
      const localHostApproval = isLocalHostExecutionApproval(approval);
      const approvalScope = approval.approval_scope ?? approval.approval_context;
      const approvalScopeAction = approvalScope
        && typeof approvalScope === "object"
        && !Array.isArray(approvalScope)
        && typeof approvalScope.action === "string"
        ? approvalScope.action.trim()
        : null;
      const approvalScopeDisplay = [
        approvalScopeAction ? `action ${approvalScopeAction}` : null,
        ...displayApprovalScopeTarget(approvalScope),
      ].filter((value): value is string => Boolean(value)).join(" · ") || "unavailable";
      title = approval.tool_name;
      meta = `${approval.risk_level} approval${localHostApproval ? " · host execution" : ""}`;
      body = `approval request · ${redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}`;
      details = {
        approval_id: approval.id,
        session_id: approval.session_id ?? "n/a",
        thread: approval.thread_label ?? approval.thread_id ?? approval.session_id ?? "n/a",
        status: approval.status,
        resolution: approvalState[approval.id] ?? "pending",
        resume_message: approval.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : "n/a",
        extension_id: approval.extension_id ?? "n/a",
        extension_display_name: approval.extension_display_name ?? "n/a",
        extension_action: approval.extension_action ?? "n/a",
        package_path: approval.package_path ?? "n/a",
        lifecycle_boundaries: approval.lifecycle_boundaries ?? [],
        permissions: approval.permissions ?? {},
        permission_boundary: localHostApproval
          ? "Approve local tests on this host · host-user filesystem/network/resource access is visible; no isolation guarantee"
          : "n/a",
        approval_scope: approvalScopeDisplay,
        bound_revision: approval.goal_revision ?? approval.plan_revision ?? "unavailable",
        authority: approvalActionAllowed(approval) ? "ready" : "locked",
        owner_principal: owner.principal,
        owner_session: owner.session,
        owner_source: owner.source,
        approval_expiry: owner.expiry,
        current_operator_session: redactIdentifier(operatorAuth.sessionId),
        current_operator_expiry: operatorAuth.expiresAt ?? "unavailable",
      };
    } else if (selectedInspector.kind === "workflow") {
      const workflow = selectedWorkflow!;
      const linkedInterventions = interventionsForWorkflow(workflow);
      const childRuns = workflowChildRuns(workflow);
      const peerRuns = workflowPeerRuns(workflow);
      const familyRuns = workflowFamilyRuns(workflow);
      title = workflow.workflowName;
      meta = `${workflow.status} · ${workflow.artifacts.length} artifacts`;
      body = workflow.summary;
      details = {
        tool_name: workflow.toolName,
        session_id: workflow.sessionId ?? "n/a",
        thread: workflow.threadLabel ?? workflow.threadId ?? "ambient",
        status: workflow.status,
        run_fingerprint: workflow.runFingerprint ?? "n/a",
        run_identity: workflow.runIdentity ?? "n/a",
        parent_run_identity: workflow.parentRunIdentity ?? "none",
        root_run_identity: workflow.rootRunIdentity ?? "n/a",
        branch_kind: workflow.branchKind ?? "none",
        branch_depth: workflow.branchDepth ?? 0,
        supervision_state: workflowSupervisionLabel(workflow),
        branch_child_count: childRuns.length,
        branch_peer_count: peerRuns.length,
        branch_family_size: familyRuns.length,
        risk_level: workflow.riskLevel ?? "unknown",
        execution_boundaries: workflow.executionBoundaries ?? [],
        accepts_secret_refs: workflow.acceptsSecretRefs ?? false,
        step_tools: workflow.stepTools,
        step_records: workflow.stepRecords ?? [],
        continued_error_steps: workflow.continuedErrorSteps,
        checkpoint_context_available: workflow.checkpointContextAvailable ?? false,
        artifact_paths: workflow.artifactPaths,
        pending_approval: selectedWorkflowApproval ? selectedWorkflowApproval.id : "none",
        pending_approval_count: workflow.pendingApprovalCount ?? 0,
        pending_approvals: workflow.pendingApprovals
          ?.map((item) => redactApprovalText(item.summary, item.approvalScope ?? item.approvalContext))
          .join(" | ") || "none",
        replay_allowed: workflow.replayAllowed ?? false,
        replay_block_reason: workflow.replayBlockReason ?? "none",
        availability: workflow.availability ?? "unknown",
        replay_inputs: workflow.replayInputs ?? {},
        replay_recommended_actions: workflow.replayRecommendedActions ?? [],
        resume_from_step: workflow.resumeFromStep ?? "n/a",
        resume_checkpoint_label: workflow.resumeCheckpointLabel ?? "n/a",
        retry_from_step_draft: workflow.retryFromStepDraft ?? "n/a",
        timeline: workflow.timeline ?? [],
        linked_interventions: linkedInterventions.length,
      };
    } else if (selectedInspector.kind === "intervention") {
      const intervention = selectedInspector.intervention;
      title = intervention.intervention_type;
      meta = `${formatContinuityLabel(intervention.continuity_surface)} · ${formatAge(intervention.updated_at)}`;
      body = intervention.content_excerpt;
      details = {
        intervention_id: intervention.id,
        feedback: feedbackState[intervention.id] ?? intervention.feedback_type ?? "unrated",
        policy_action: intervention.policy_action,
        policy_reason: intervention.policy_reason,
        delivery_decision: intervention.delivery_decision ?? "n/a",
        latest_outcome: intervention.latest_outcome,
        continuity_surface: intervention.continuity_surface,
        transport: intervention.transport ?? "n/a",
      };
    } else if (selectedInspector.kind === "trace") {
      const message = selectedInspector.message;
      const relatedAudit = auditEvents.find((event) => event.tool_name === message.toolUsed);
      title = message.toolUsed ?? "trace step";
      meta = `step ${message.stepNumber ?? "?"}`;
      body = message.content;
      details = {
        tool: message.toolUsed ?? "n/a",
        related_audit: relatedAudit?.summary ?? "none",
        risk_level: relatedAudit?.risk_level ?? "n/a",
      };
    } else if (selectedInspector.kind === "audit") {
      const event = selectedInspector.event;
      title = event.tool_name ?? event.event_type;
      meta = `${event.event_type} · ${event.risk_level}`;
      body = event.summary;
      details = event.details ?? {};
    } else if (selectedInspector.kind === "operator") {
      const entity = selectedInspector.entity;
      title = entity.name;
      meta = entity.meta;
      body = entity.summary;
      details = entity.details;
    } else {
      const artifact = selectedInspector.artifact;
      title = artifact.filePath;
      meta = artifact.source;
      body = artifact.summary;
      details = {
        artifact_id: artifact.id,
        artifact_type: artifact.artifactType ?? "n/a",
        content_sha256: artifact.contentSha256 ?? "n/a",
        file_path: artifact.filePath,
        session_id: artifact.sessionId ?? "n/a",
        created_at: artifact.createdAt,
        ...(artifact.browserResultRequested
          ? { browser_result_status: artifact.browserResult ? "available" : "unavailable" }
          : {}),
        ...(artifact.calendarResultRequested
          ? { calendar_result_status: artifact.calendarResult ? "available" : "unavailable" }
          : {}),
      };
    }

    return (
      <div className="cockpit-inspector">
        <div className="cockpit-inspector-title">{title}</div>
        <div className="cockpit-inspector-meta">{meta}</div>
        <div className="cockpit-inspector-body">{body}</div>
        {selectedInspector.kind === "workflow" && selectedWorkflow && (
          <div className="cockpit-feedback-row">
            {selectedWorkflow.replayAllowed !== false ? (
              <>
	                <button
	                  className="cockpit-feedback-button"
	                  disabled={!selectedWorkflowAuthority?.allowed}
	                  onClick={() => void queueLiveWorkflowResumePlan(selectedWorkflow, {
	                    action: "replay",
	                    fallbackDraft: selectedWorkflow.replayDraft ?? buildWorkflowReplayDraft(selectedWorkflow),
	                    label: selectedWorkflow.workflowName,
	                  })}
	                >
	                  {selectedWorkflow.executionBoundaries?.length
	                    ? "Plan Boundary-Aware Rerun"
	                    : "Plan Rerun"}
	                </button>
                {(() => {
                  const checkpointActions = selectedWorkflowCheckpointActions.slice(0, 2);
                  if (checkpointActions.length > 0) {
                    return checkpointActions.map((action) => (
                      <button
                        key={`${selectedWorkflow.id}:${action.stepId}`}
                        className="cockpit-feedback-button"
                        disabled={!selectedWorkflowAuthority?.allowed}
                        onClick={() => void queueLiveWorkflowResumePlan(selectedWorkflow, {
                          action: action.kind === "retry_failed_step" ? "retry" : "branch",
                          stepId: action.stepId,
                          actionHandle: action.actionHandle,
                          fallbackDraft: action.draft,
                          label: selectedWorkflow.workflowName,
                        })}
                      >
                        {action.label}
                      </button>
                    ));
                  }
                  if (!selectedWorkflow.retryFromStepDraft) {
                    return null;
                  }
                  return (
                    <button
                      className="cockpit-feedback-button"
                      disabled={!selectedWorkflowAuthority?.allowed}
                      onClick={() => void queueLiveWorkflowResumePlan(selectedWorkflow, {
                        action: "retry",
                        stepId: selectedWorkflow.resumeFromStep,
                        fallbackDraft: selectedWorkflow.retryFromStepDraft ?? buildWorkflowReplayDraft(selectedWorkflow),
                        label: selectedWorkflow.workflowName,
                      })}
                    >
                      Retry From Step
                    </button>
                  );
                })()}
                {studioEntryForWorkflowRun(selectedWorkflow) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => openExtensionStudio(studioEntryForWorkflowRun(selectedWorkflow))}
                  >
                    Open Studio
                  </button>
                )}
                {selectedWorkflowLatestBranch && (
                  <>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => inspectWorkflowRun(selectedWorkflowLatestBranch)}
                    >
                      Open Latest Branch
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => continueWorkflowRun(selectedWorkflowLatestBranch)}
                    >
                      Continue Latest Branch
                    </button>
                  </>
                )}
              </>
            ) : (
              <span className="cockpit-feedback-status">
                Replay blocked: {replayBlockCopy(selectedWorkflow.replayBlockReason)}
              </span>
            )}
            {selectedWorkflowApproval && (
              <>
                <button
                  className="cockpit-feedback-button"
                  disabled={approvalActionDisabled(selectedWorkflowApproval)}
                  onClick={() => void handleApprovalDecision(selectedWorkflowApproval, "approve")}
                >
                  {approvalActionLabel(selectedWorkflowApproval)}
                </button>
                <button
                  className="cockpit-feedback-button"
                  disabled={approvalActionDisabled(selectedWorkflowApproval)}
                  onClick={() => void handleApprovalDecision(selectedWorkflowApproval, "deny")}
                >
                  Deny
                </button>
              </>
            )}
            {selectedWorkflow.threadId && (
              <button
                className="cockpit-feedback-button"
                onClick={() => void openThread(selectedWorkflow.threadId)}
              >
                Open Thread
              </button>
            )}
            {selectedWorkflow.artifactPaths[0] && (
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  queueComposerDraft(
                    `Use the workspace file "${selectedWorkflow.artifactPaths[0]}" as context for the next action.`,
                  )
                }
              >
                Use Output
              </button>
            )}
              {selectedWorkflow.artifactPaths[0]
                && compatibleArtifactWorkflows(
                  selectedWorkflow.artifactPaths[0]!,
                  workflowDefinitionByName.get(selectedWorkflow.workflowName)?.output_surface_artifact_types,
                  [selectedWorkflow.workflowName, selectedWorkflow.toolName],
                ).slice(0, 2).map((workflow) => (
                  <button
                    key={`${selectedWorkflow.id}:${workflow.name}`}
                    className="cockpit-feedback-button"
                    onClick={() =>
                      queueArtifactWorkflowDraft(
                        workflow,
                        selectedWorkflow.artifactPaths[0]!,
                        workflowDefinitionByName.get(selectedWorkflow.workflowName)?.output_surface_artifact_types,
                      )
                    }
                  >
                    Run {workflow.name}
                  </button>
                ))}
            {selectedWorkflow.approvalRecoveryMessage && (
              <span className="cockpit-feedback-status">
                {selectedWorkflow.approvalRecoveryMessage}
              </span>
            )}
            {selectedWorkflow.continuedErrorSteps.length > 0
              && selectedWorkflow.checkpointContextAvailable === false && (
              <span className="cockpit-feedback-status">
                Checkpoint state was not persisted for this failure. Only a full rerun is currently safe.
              </span>
            )}
            {selectedWorkflow.parentRunIdentity && (
              <button
                className="cockpit-feedback-button"
                onClick={() => inspectWorkflowRun(workflowRunByIdentity.get(selectedWorkflow.parentRunIdentity ?? ""))}
              >
                Open Parent
              </button>
            )}
            {workflowPeerRuns(selectedWorkflow)[0] && (
              <button
                className="cockpit-feedback-button"
                onClick={() => inspectWorkflowRun(workflowPeerRuns(selectedWorkflow)[0])}
              >
                Open Peer Branch
              </button>
            )}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && workflowResumeDetails(selectedWorkflow).length > 0 && (
          <div className="cockpit-chip-row">
            {workflowResumeDetails(selectedWorkflow).map((detail) => (
              <span key={`${selectedWorkflow.id}:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (
          <div className="cockpit-chip-row">
            {workflowSupervisionSummary(selectedWorkflow).map((detail) => (
              <span key={`${selectedWorkflow.id}:supervision:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && workflowBranchDebugSummary(selectedWorkflow).length > 0 && (
          <div className="cockpit-chip-row">
            {workflowBranchDebugSummary(selectedWorkflow).map((detail) => (
              <span key={`${selectedWorkflow.id}:branch-debug:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && selectedWorkflowHistorySummary.length > 0 && (
          <div className="cockpit-chip-row">
            {selectedWorkflowHistorySummary.map((detail) => (
              <span key={`${selectedWorkflow.id}:history:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && selectedWorkflowApproval && (
          <div className="cockpit-inspector-stack">
            <div className="cockpit-inspector-stack-row">
              <div className="cockpit-key">pending approval</div>
              <div className="cockpit-value">
                approval context · {redactApprovalText(selectedWorkflowApproval.summary, selectedWorkflowApproval.approval_scope ?? selectedWorkflowApproval.approval_context)}
                {selectedWorkflowApproval.thread_label
                  ? ` · ${selectedWorkflowApproval.thread_label}`
                  : selectedWorkflowApproval.thread_id
                    ? ` · thread ${selectedWorkflowApproval.thread_id.slice(0, 6)}`
                    : ""}
                {` · ${selectedWorkflowApproval.risk_level} risk`}
              </div>
	              {selectedWorkflowApproval.resume_message && (
	                <button
	                  className="cockpit-feedback-button"
	                  aria-label={`Continue approval context for ${selectedWorkflowName}`}
	                  onClick={() => void queueLiveWorkflowResumePlan(selectedWorkflow, {
	                    action: "resume",
                    fallbackDraft: redactApprovalText(
                      selectedWorkflowApproval.resume_message,
                      selectedWorkflowApproval.approval_scope ?? selectedWorkflowApproval.approval_context,
                    ),
	                    fallbackThreadId: selectedWorkflowApproval.thread_id ?? selectedWorkflowApproval.session_id,
	                    label: selectedWorkflowName,
	                  })}
	                >
	                  Continue
	                </button>
              )}
              {(() => {
                const threadTarget = selectedWorkflowApproval.thread_id ?? selectedWorkflowApproval.session_id;
                if (!threadTarget) return null;
                return (
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open approval thread for ${selectedWorkflowName}`}
                    onClick={() => void openThread(threadTarget)}
                  >
                    Open Thread
                  </button>
                );
              })()}
              <button
                className="cockpit-feedback-button"
                aria-label={`${approvalActionLabel(selectedWorkflowApproval)} approval context for ${selectedWorkflowName}`}
                disabled={approvalActionDisabled(selectedWorkflowApproval)}
                onClick={() => void handleApprovalDecision(selectedWorkflowApproval, "approve")}
              >
                {approvalActionLabel(selectedWorkflowApproval)}
              </button>
              <button
                className="cockpit-feedback-button"
                aria-label={`Deny approval context for ${selectedWorkflowName}`}
                disabled={approvalActionDisabled(selectedWorkflowApproval)}
                onClick={() => void handleApprovalDecision(selectedWorkflowApproval, "deny")}
              >
                Deny
              </button>
            </div>
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && selectedWorkflow.artifacts.length > 0 && (
          <div className="cockpit-inspector-stack">
            {selectedWorkflow.artifacts.slice(0, 3).map((artifact) => {
              const compatible = compatibleArtifactWorkflows(
                artifact.filePath,
                workflowDefinitionByName.get(selectedWorkflow.workflowName)?.output_surface_artifact_types,
                [selectedWorkflow.workflowName, selectedWorkflow.toolName],
              ).slice(0, 1);
              return (
                <div key={`${selectedWorkflow.id}:artifact:${artifact.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">artifact output</div>
                  <div className="cockpit-value">
                    artifact output · {artifact.filePath} · {artifact.source} · {formatAge(artifact.createdAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Inspect artifact output ${artifact.filePath}`}
                    onClick={() => setSelectedInspector({ kind: "artifact", artifact })}
                  >
                    Inspect
                  </button>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Use artifact output ${artifact.filePath}`}
                    onClick={() =>
                      queueComposerDraft(
                        `Use the workspace file "${artifact.filePath}" as context for the next action.`,
                      )
                    }
                  >
                    Use
                  </button>
                  {compatible.map((workflow) => (
                    <button
                      key={`${selectedWorkflow.id}:${artifact.id}:${workflow.name}`}
                      className="cockpit-feedback-button"
                      aria-label={`Run ${workflow.name} from artifact output ${artifact.filePath}`}
                      onClick={() => queueArtifactWorkflowDraft(workflow, artifact.filePath)}
                    >
                      Run {workflow.name}
                    </button>
                  ))}
                </div>
              );
            })}
            {selectedWorkflow.artifacts.length > 3 && (
              <div className="cockpit-inspector-stack-row">
                <div className="cockpit-key">artifact output</div>
                <div className="cockpit-value">
                  {selectedWorkflow.artifacts.length - 3} more artifact outputs remain available in Recent outputs.
                </div>
              </div>
            )}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && Boolean(selectedWorkflow.effectReceipts?.length) && (
          <div className="cockpit-inspector-stack" aria-label="Workflow effect and readback receipts">
            {selectedWorkflow.effectReceipts?.map((receipt, index) => (
              <div key={`${selectedWorkflow.id}:effect:${receipt.effectIdDigest ?? index}`} className="cockpit-inspector-stack-row">
                <div className="cockpit-key">{receipt.receiptKind === "readback" ? "readback receipt" : "effect receipt"}</div>
                <div className="cockpit-value">
                  {receipt.effectType ?? "workflow effect"} · {receipt.status ?? "status unavailable"}
                  {receipt.reconciliationStatus ? ` · reconciliation ${receipt.reconciliationStatus}` : ""}
                  {receipt.reconciled === true ? " · reconciled" : ""}
                  {receipt.exists === true ? " · target exists" : receipt.exists === false ? " · target missing" : ""}
                </div>
                {receipt.effectIdDigest && <div className="cockpit-value">effect reference digest {receipt.effectIdDigest}</div>}
                {receipt.artifactId && <div className="cockpit-value">artifact {receipt.artifactId}</div>}
                {receipt.childJobId && <div className="cockpit-value">child workflow run {receipt.childJobId}</div>}
                {receipt.targetPath && <div className="cockpit-value">readback path {receipt.targetPath}</div>}
                {receipt.targetDigest && <div className="cockpit-value">target SHA-256 {receipt.targetDigest}</div>}
                {receipt.contentSha256 && <div className="cockpit-value">artifact SHA-256 {receipt.contentSha256}</div>}
                {receipt.readbackDigest && <div className="cockpit-value">readback SHA-256 {receipt.readbackDigest}</div>}
                {receipt.recordedAt && <div className="cockpit-value">recorded {formatAge(receipt.recordedAt)}</div>}
              </div>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && workflowStepFocusRecords(selectedWorkflow).length > 0 && (
          <div className="cockpit-inspector-stack">
            {workflowStepFocusRecords(selectedWorkflow).map((step) => {
              const checkpointDraft = selectedWorkflowCheckpointDraftByStep.get(step.id) ?? null;
              const outputPath = step.artifactPaths[0] ?? null;
              const compatible = outputPath
                ? compatibleArtifactWorkflows(
                    outputPath,
                    workflowDefinitionByName.get(selectedWorkflow.workflowName)?.output_surface_artifact_types,
                    [selectedWorkflow.workflowName, selectedWorkflow.toolName],
                  ).slice(0, 1)
                : [];
              return (
                <div key={`${selectedWorkflow.id}:step-focus:${step.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{`step ${step.index + 1}`}</div>
                  <div className="cockpit-value">
                    {step.tool} · {workflowStepSummary(step)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Use step context ${step.id} for ${selectedWorkflowName}`}
                    onClick={() => queueWorkflowStepContext(selectedWorkflow, step)}
                  >
                    Use Context
                  </button>
	                  {checkpointDraft && (
	                    <button
	                      className="cockpit-feedback-button"
	                      aria-label={`Plan retry for step ${step.id} in ${selectedWorkflowName}`}
	                      onClick={() => void queueLiveWorkflowResumePlan(selectedWorkflow, {
	                        action: "retry",
	                        stepId: step.id,
	                        fallbackDraft: checkpointDraft,
	                        label: selectedWorkflowName,
	                      })}
	                    >
	                      Plan Retry
	                    </button>
	                  )}
                  {step.recoveryActions?.length ? (
                    <button
                      className="cockpit-feedback-button"
                      disabled={!selectedWorkflowAuthority?.allowed}
                      aria-label={`Repair step ${step.id} in ${selectedWorkflowName}`}
                      onClick={() => void runCapabilityActions(readActionList(step.recoveryActions), `${selectedWorkflow.workflowName} ${step.id}`, selectedWorkflow)}
                    >
                      Repair
                    </button>
                  ) : null}
                  {outputPath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use step output ${outputPath}`}
                      onClick={() => queueComposerDraft(`Use the workspace file "${outputPath}" as context for the next action.`)}
                    >
                      Use Output
                    </button>
                  )}
                  {outputPath && compatible.map((workflow) => (
                    <button
                      key={`${selectedWorkflow.id}:${step.id}:${workflow.name}`}
                      className="cockpit-feedback-button"
                      aria-label={`Run ${workflow.name} from step output ${outputPath}`}
                      onClick={() => queueArtifactWorkflowDraft(workflow, outputPath)}
                    >
                      Run {workflow.name}
                    </button>
                  ))}
                </div>
              );
            })}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (() => {
          const ancestors = workflowAncestorRuns(selectedWorkflow);
          const childRuns = workflowChildRuns(selectedWorkflow);
          const peerRuns = workflowPeerRuns(selectedWorkflow);
          const branchOriginSummary = workflowBranchOriginSummary(selectedWorkflow);
          const failureLineage = workflowFailureLineage(selectedWorkflow).slice(0, 3);
          const familyOutputs = workflowFamilyArtifactOutputs(selectedWorkflow);
          const selectedWorkflowOutputPath = workflowPrimaryOutputPath(selectedWorkflow);
          if (
            ancestors.length === 0
            && childRuns.length === 0
            && peerRuns.length === 0
            && branchOriginSummary.length === 0
            && !selectedWorkflowBestContinuation
            && failureLineage.length === 0
            && familyOutputs.length === 0
          ) {
            return null;
          }
          return (
            <div className="cockpit-inspector-stack">
              {branchOriginSummary.length > 0 && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">branch origin</div>
                  <div className="cockpit-value">{branchOriginSummary.join(" · ")}</div>
                  {selectedWorkflow.parentRunIdentity && (
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => inspectWorkflowRun(workflowRunByIdentity.get(selectedWorkflow.parentRunIdentity ?? ""))}
                    >
                      Open Parent
                    </button>
                  )}
                </div>
              )}
              {selectedWorkflowBestContinuation && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">best continuation</div>
                  <div className="cockpit-value">
                    {selectedWorkflowBestContinuation.workflowName}
                    {" · "}
                    {selectedWorkflowBestContinuation.summary}
                    {" · "}
                    {workflowSupervisionLabel(selectedWorkflowBestContinuation)}
                    {" · "}
                    {formatAge(selectedWorkflowBestContinuation.updatedAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open best continuation for ${selectedWorkflowName}`}
                    onClick={() => inspectWorkflowRun(selectedWorkflowBestContinuation)}
                  >
                    Open
                  </button>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Continue best continuation for ${selectedWorkflowName}`}
                    onClick={() => continueWorkflowRun(selectedWorkflowBestContinuation)}
                  >
                    Continue
                  </button>
                  {(selectedWorkflowBestContinuation.artifacts[0]?.filePath ?? selectedWorkflowBestContinuation.artifactPaths[0]) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use latest output from best continuation for ${selectedWorkflowName}`}
                      onClick={() => queueWorkflowOutputContext(selectedWorkflowBestContinuation)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && workflowPrimaryOutputPath(selectedWorkflowBestContinuation) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare best continuation output for ${selectedWorkflowName}`}
                      onClick={() => queueWorkflowOutputComparison(selectedWorkflow, selectedWorkflowBestContinuation)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    selectedWorkflowBestContinuation,
                    "best continuation",
                    `${selectedWorkflow.id}:best-continuation`,
                  )}
                  {renderWorkflowRecoveryControls(
                    selectedWorkflowBestContinuation,
                    "best continuation",
                    `${selectedWorkflow.id}:best-continuation`,
                  )}
                </div>
              )}
              {(selectedWorkflowOutputPath || selectedWorkflowBestContinuation || failureLineage.length > 0 || familyOutputs.length > 0) && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">next step</div>
                  <div className="cockpit-value">Bundle current workflow-family state into one continuation-planning draft.</div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Draft next step from workflow family for ${selectedWorkflowName}`}
                    onClick={() => queueWorkflowFamilyPlan(selectedWorkflow)}
                  >
                    Draft Next Step
                  </button>
                </div>
              )}
              {failureLineage.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:failure-lineage:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "failure lineage" : "failure branch"}</div>
                  <div className="cockpit-value">
                    {entry.workflowName} · {entry.summary} · {workflowSupervisionLabel(entry)} · {formatAge(entry.updatedAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open failure lineage branch ${entry.workflowName}`}
                    onClick={() => inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  {workflowCanContinue(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue failure lineage branch ${entry.workflowName}`}
                      onClick={() => continueWorkflowRun(entry)}
                    >
                      Continue
                    </button>
                  )}
                  {workflowLatestFailureContext(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use failure context from ${entry.workflowName} failure lineage`}
                      onClick={() => queueWorkflowLatestFailureContext(entry)}
                    >
                      Use Failure
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    index === 0 ? "failure lineage branch" : "failure branch",
                    `${selectedWorkflow.id}:failure-lineage-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    index === 0 ? "failure lineage branch" : "failure branch",
                    `${selectedWorkflow.id}:failure-lineage-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
              {familyOutputs.map((output) => (
                <div key={`${selectedWorkflow.id}:family-output:${output.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">family output</div>
                  <div className="cockpit-value">
                    {output.filePath}
                    {" · "}
                    {output.sourceWorkflow.workflowName}
                    {" · "}
                    {output.sourceLabel}
                    {" · "}
                    {formatAge(output.createdAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open workflow for family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                    onClick={() => inspectWorkflowRun(output.sourceWorkflow)}
                  >
                    Open Run
                  </button>
                  {workflowCanContinue(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue workflow for family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                      onClick={() => continueWorkflowRun(output.sourceWorkflow)}
                    >
                      Continue
                    </button>
                  )}
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Use family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                    onClick={() => queueComposerDraft(`Use the workspace file "${output.filePath}" as context for the next action.`)}
                  >
                    Use Output
                  </button>
                  {workflowOwnFailureContext(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use family output failure from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                      onClick={() => queueWorkflowStepContext(output.sourceWorkflow, failedWorkflowStep(output.sourceWorkflow)!)}
                    >
                      Use Failure
                    </button>
                  )}
                  {selectedWorkflowOutputPath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                      onClick={() => queueWorkflowOutputComparison(selectedWorkflow, output.sourceWorkflow, output.filePath)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    output.sourceWorkflow,
                    `family output ${output.filePath}`,
                    `${selectedWorkflow.id}:family-output-controls:${output.key}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    output.sourceWorkflow,
                    `family output ${output.filePath}`,
                    `${selectedWorkflow.id}:family-output-controls:${output.key}`,
                  )}
                </div>
              ))}
              {ancestors.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:ancestor:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "parent run" : "ancestor run"}</div>
                  <div className="cockpit-value">
                    {[
                      entry.workflowName,
                      entry.status,
                      workflowSupervisionLabel(entry),
                      ...workflowComparisonSummary(selectedWorkflow, entry),
                      formatAge(entry.updatedAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  {workflowCanContinue(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue ancestor run ${entry.workflowName}`}
                      onClick={() => continueWorkflowRun(entry)}
                    >
                      Continue
                    </button>
                  )}
                  {workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use ancestor output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => queueWorkflowOutputContext(entry)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare ancestor output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => queueWorkflowOutputComparison(selectedWorkflow, entry)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    index === 0 ? "parent run" : "ancestor run",
                    `${selectedWorkflow.id}:ancestor-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    index === 0 ? "parent run" : "ancestor run",
                    `${selectedWorkflow.id}:ancestor-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
              {childRuns.map((entry) => (
                <div key={`${selectedWorkflow.id}:child:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">child branch</div>
                  <div className="cockpit-value">
                    {[
                      entry.workflowName,
                      entry.status,
                      workflowSupervisionLabel(entry),
                      entry.resumeCheckpointLabel ?? entry.branchKind ?? "branch",
                      ...workflowComparisonSummary(selectedWorkflow, entry),
                      formatAge(entry.updatedAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => continueWorkflowRun(entry)}
                  >
                    Continue
                  </button>
                  {(entry.artifacts[0]?.filePath ?? entry.artifactPaths[0]) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use child branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => queueWorkflowOutputContext(entry)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare child branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => queueWorkflowOutputComparison(selectedWorkflow, entry)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    "child branch",
                    `${selectedWorkflow.id}:child-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    "child branch",
                    `${selectedWorkflow.id}:child-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
              {peerRuns.map((entry) => (
                <div key={`${selectedWorkflow.id}:peer:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">peer branch</div>
                  <div className="cockpit-value">
                    {[
                      entry.workflowName,
                      entry.status,
                      workflowSupervisionLabel(entry),
                      entry.resumeCheckpointLabel ?? entry.branchKind ?? "branch",
                      ...workflowComparisonSummary(selectedWorkflow, entry),
                      formatAge(entry.updatedAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  {workflowCanContinue(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue peer branch ${entry.workflowName}`}
                      onClick={() => continueWorkflowRun(entry)}
                    >
                      Continue
                    </button>
                  )}
                  {(entry.artifacts[0]?.filePath ?? entry.artifactPaths[0]) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use peer branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => queueWorkflowOutputContext(entry)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare peer branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => queueWorkflowOutputComparison(selectedWorkflow, entry)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    "peer branch",
                    `${selectedWorkflow.id}:peer-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    "peer branch",
                    `${selectedWorkflow.id}:peer-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
            </div>
          );
        })()}
        {selectedInspector.kind === "workflow" && selectedWorkflow?.timeline?.length && (
          <div className="cockpit-inspector-stack">
            {selectedWorkflow.timeline.map((entry) => (
              (() => {
                const checkpointStepId = entry.stepId ?? null;
                const checkpointDraft = checkpointStepId
                  ? selectedWorkflowCheckpointDraftByStep.get(checkpointStepId) ?? null
                  : null;
                return (
                  <div key={`${selectedWorkflow.id}:${entry.kind}:${entry.at}`} className="cockpit-inspector-stack-row">
                    <div className="cockpit-key">{entry.kind.replace(/_/g, " ")}</div>
                    <div className="cockpit-value">
                      {entry.summary}
                      {entry.stepId ? ` · ${entry.stepId}` : ""}
                      {entry.durationMs ? ` · ${entry.durationMs}ms` : ""}
                    </div>
	                    {checkpointDraft && (
	                      <button
	                        className="cockpit-feedback-button"
	                        aria-label={`Plan retry from ${checkpointStepId} for ${selectedWorkflowName}`}
	                        onClick={() => void queueLiveWorkflowResumePlan(selectedWorkflow, {
	                          action: "retry",
	                          stepId: checkpointStepId,
                          actionHandle: selectedWorkflowCheckpointActions.find(
                            (action) => action.stepId === checkpointStepId,
                          )?.actionHandle,
	                          fallbackDraft: checkpointDraft,
	                          label: selectedWorkflowName,
	                        })}
	                      >
	                        Plan Retry
	                      </button>
	                    )}
                  </div>
                );
              })()
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (() => {
          const artifactHistory = workflowHistoryArtifactEntries(selectedWorkflow);
          const checkpointHistory = workflowCheckpointHistoryEntries(selectedWorkflow);
          const lineageEvents = workflowLineageEventEntries(selectedWorkflow);
          const selectedWorkflowOutputPath = workflowPrimaryOutputPath(selectedWorkflow);
          if (artifactHistory.length === 0 && checkpointHistory.length === 0 && lineageEvents.length === 0) {
            return null;
          }
          return (
            <div className="cockpit-inspector-stack">
              {artifactHistory.map((output, index) => (
                <div key={`${selectedWorkflow.id}:artifact-history:${output.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "output history" : "history output"}</div>
                  <div className="cockpit-value">
                    {[
                      output.filePath,
                      output.scopeLabel,
                      output.sourceWorkflow.workflowName,
                      output.summary,
                      formatAge(output.createdAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open ${output.scopeLabel} for output history ${output.filePath}`}
                    onClick={() => inspectWorkflowRun(output.sourceWorkflow)}
                  >
                    Open
                  </button>
                  {workflowCanContinue(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue ${output.scopeLabel} for output history ${output.filePath}`}
                      onClick={() => continueWorkflowRun(output.sourceWorkflow)}
                    >
                      Continue
                    </button>
                  )}
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Use ${output.scopeLabel} for output history ${output.filePath}`}
                    onClick={() => queueComposerDraft(`Use the workspace file "${output.filePath}" as context for the next action.`)}
                  >
                    Use Output
                  </button>
                  {selectedWorkflowOutputPath && workflowPrimaryOutputPath(output.sourceWorkflow) && selectedWorkflowOutputPath !== output.filePath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare ${output.scopeLabel} for output history ${output.filePath}`}
                      onClick={() => queueWorkflowOutputComparison(selectedWorkflow, output.sourceWorkflow, output.filePath)}
                    >
                      Compare
                    </button>
                  )}
                  {workflowOwnFailureContext(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use failure from ${output.scopeLabel} for output history ${output.filePath}`}
                      onClick={() => queueWorkflowStepContext(output.sourceWorkflow, failedWorkflowStep(output.sourceWorkflow)!)}
                    >
                      Use Failure
                    </button>
                  )}
                </div>
              ))}
              {checkpointHistory.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:checkpoint-history:${entry.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "checkpoint history" : "checkpoint branch"}</div>
                  <div className="cockpit-value">
                    {[
                      entry.actionLabel,
                      entry.stepId,
                      entry.scopeLabel,
                      entry.sourceWorkflow.workflowName,
                      entry.sourceWorkflow.summary,
                      formatAge(entry.createdAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open ${entry.scopeLabel} for checkpoint history ${entry.stepId}`}
                    onClick={() => inspectWorkflowRun(entry.sourceWorkflow)}
                  >
                    Open
                  </button>
                  {workflowCanContinue(entry.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue ${entry.scopeLabel} for checkpoint history ${entry.stepId}`}
                      onClick={() => continueWorkflowRun(entry.sourceWorkflow)}
                    >
                      Continue
                    </button>
                  )}
	                  <button
	                    className="cockpit-feedback-button"
	                    aria-label={`${entry.actionLabel} from ${entry.scopeLabel} for checkpoint history ${entry.stepId}`}
	                    onClick={() => void queueLiveWorkflowResumePlan(entry.sourceWorkflow, {
                      action: entry.kind === "retry_failed_step" ? "retry" : "branch",
                      stepId: entry.stepId,
                      actionHandle: entry.actionHandle,
                      fallbackDraft: entry.draft,
	                      label: `${entry.scopeLabel} ${entry.sourceWorkflow.workflowName}`,
	                    })}
	                  >
	                    {entry.actionLabel}
	                  </button>
                </div>
              ))}
              {lineageEvents.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:lineage-event:${entry.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "lineage event" : "history event"}</div>
                  <div className="cockpit-value">
                    {[
                      entry.timelineEntry.kind.replace(/_/g, " "),
                      entry.scopeLabel,
                      entry.sourceWorkflow.workflowName,
                      entry.timelineEntry.summary,
                      entry.timelineEntry.stepId,
                      entry.timelineEntry.durationMs ? `${entry.timelineEntry.durationMs}ms` : null,
                      formatAge(entry.createdAt),
                    ].filter(Boolean).join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open ${entry.scopeLabel} for lineage event ${entry.timelineEntry.kind}`}
                    onClick={() => inspectWorkflowRun(entry.sourceWorkflow)}
                  >
                    Open
                  </button>
                  {entry.outputPath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use output from ${entry.scopeLabel} lineage event ${entry.timelineEntry.kind}`}
                      onClick={() => queueComposerDraft(`Use the workspace file "${entry.outputPath}" as context for the next action.`)}
                    >
                      Use Output
                    </button>
                  )}
                  {entry.failureStep && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use failure from ${entry.scopeLabel} lineage event ${entry.timelineEntry.kind}`}
                      onClick={() => queueWorkflowStepContext(entry.sourceWorkflow, entry.failureStep!)}
                    >
                      Use Failure
                    </button>
                  )}
	                  {entry.checkpointDraft && (
	                    <button
	                      className="cockpit-feedback-button"
	                      aria-label={`Plan retry from ${entry.scopeLabel} lineage event ${entry.timelineEntry.kind}`}
	                      onClick={() => void queueLiveWorkflowResumePlan(entry.sourceWorkflow, {
	                        action: "retry",
	                        stepId: entry.timelineEntry.stepId,
	                        fallbackDraft: entry.checkpointDraft,
	                        label: `${entry.scopeLabel} ${entry.sourceWorkflow.workflowName}`,
	                      })}
	                    >
	                      Plan Retry
	                    </button>
	                  )}
                  {entry.failureStep?.recoveryActions?.length ? (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Repair ${entry.scopeLabel} lineage event ${entry.failureStep.id}`}
                      onClick={() => void runCapabilityActions(readActionList(entry.failureStep?.recoveryActions), `${entry.sourceWorkflow.workflowName} ${entry.failureStep?.id}`, entry.sourceWorkflow)}
                    >
                      Repair
                    </button>
                  ) : null}
                </div>
              ))}
            </div>
          );
        })()}
        {selectedInspector.kind === "operator" && (
          <div className="cockpit-feedback-row">
            {(selectedInspector.entity.entityType === "workflow_definition"
              || selectedInspector.entity.entityType === "skill"
              || selectedInspector.entity.entityType === "mcp") && (
              <button
                className="cockpit-feedback-button"
                onClick={() => openExtensionStudioForEntity(selectedInspector.entity)}
              >
                Open Studio
              </button>
            )}
            {typeof selectedInspector.entity.details.file_path === "string" && (
              <>
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Use the definition at "${String(selectedInspector.entity.details.file_path)}" as context for the next editing step.`,
                    )
                  }
                >
                  Use Path
                </button>
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Open "${String(selectedInspector.entity.details.file_path)}" and update the ${selectedInspector.entity.entityType.replace("_", " ")} "${selectedInspector.entity.name}" based on the current blocker state.`,
                    )
                  }
                >
                  Draft Authoring
                </button>
              </>
            )}
            {Array.isArray(selectedInspector.entity.details.recommended_actions)
              && selectedInspector.entity.details.recommended_actions.length > 0 && (
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  void runCapabilityActions(
                    selectedInspector.entity.details.recommended_actions as CapabilityAction[],
                    selectedInspector.entity.name,
                  )
                }
              >
                Repair
              </button>
            )}
            {selectedInspector.entity.entityType === "workflow_definition" && (
              <button
                className="cockpit-feedback-button"
                onClick={() => void refreshStudioValidation()}
                disabled={studioBusy === "validation"}
              >
                Validate
              </button>
            )}
            {selectedInspector.entity.entityType === "mcp"
              && Boolean(selectedInspector.entity.details.auth_hint || selectedInspector.entity.details.status_message) && (
              <button
                className="cockpit-feedback-button"
                onClick={() => setSettingsPanelOpen(true)}
              >
                Open Settings
              </button>
            )}
          </div>
        )}
        {selectedInspector.kind === "artifact" && (() => {
          const artifact = selectedInspector.artifact;
          const lineage = resolveArtifactLineage(artifact);
          const sourceWorkflow = lineage.sourceWorkflow;
          const sourceFailure = artifactLatestFailureContext(artifact);
          const relatedOutputs = artifactRelatedFamilyOutputs(artifact).slice(0, 3);
          const primaryRelatedOutput = relatedOutputs[0] ?? null;
          const candidateRuns = artifactLineageCandidateRuns(artifact);
          const compatibleWorkflows = artifactCompatibleFollowOnWorkflows(artifact).slice(0, 3);
          return (
            <>
              {(artifact as BoardArtifactRecord).partialReceiptBinding && <div ref={partialReceiptElement}
                data-partial-receipt={partialInspectionKey((artifact as BoardArtifactRecord).partialReceiptBinding!)}
                aria-label="Authenticated partial artifact receipt">
                <p>Artifact receipt {artifact.id} · {artifact.sizeBytes} bytes · SHA-256 {artifact.contentSha256}</p>
                <p>Owner {(artifact as BoardArtifactRecord).partialReceiptBinding!.ownerSessionId} · child {artifact.runId} · delegation {(artifact as BoardArtifactRecord).partialReceiptBinding!.output.delegation_invocation_id}</p>
                <p>Metadata only. File content is not previewed; the server physically verifies it when accepting the partial decision.</p>
              </div>}
              <div className="cockpit-feedback-row">
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Use the workspace file "${artifact.filePath}" as context for the next action.`,
                    )
                  }
                >
                  Use In Command Bar
                </button>
                <button
                  className="cockpit-feedback-button"
                  onClick={() => queueArtifactFollowOnPlan(artifact)}
                >
                  Draft Next Step
                </button>
                {sourceWorkflow && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => inspectWorkflowRun(sourceWorkflow)}
                  >
                    Open Source Run
                  </button>
                )}
                {sourceWorkflow && workflowCanContinue(sourceWorkflow) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => continueWorkflowRun(sourceWorkflow)}
                  >
                    Continue Source Run
                  </button>
                )}
                {sourceFailure && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step)}
                  >
                    Use Source Failure
                  </button>
                )}
                {primaryRelatedOutput && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => queueArtifactOutputComparison(artifact, primaryRelatedOutput.filePath)}
                  >
                    Compare Related Output
                  </button>
                )}
                {compatibleWorkflows.map((workflow) => (
                  <button
                    key={`${artifact.id}:${workflow.name}`}
                    className="cockpit-feedback-button"
                    onClick={() =>
                      queueArtifactWorkflowDraft(
                        workflow,
                        artifact.filePath,
                        artifactSourceOutputSurfaceTypes(artifact),
                      )
                    }
                  >
                    Run {workflow.name}
                  </button>
                ))}
              </div>
              {artifactInspectorSummary(artifact).length > 0 && (
                <div className="cockpit-chip-row">
                  {artifactInspectorSummary(artifact).map((detail) => (
                    <span key={`${artifact.id}:artifact-summary:${detail}`} className="cockpit-chip">
                      {detail}
                    </span>
                  ))}
                </div>
              )}
              {(sourceWorkflow || compatibleWorkflows.length > 0 || relatedOutputs.length > 0 || !sourceWorkflow) && (
                <div className="cockpit-inspector-stack">
                  {!sourceWorkflow && (
                    <div className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">source run</div>
                      <div className="cockpit-value">
                        {lineage.ambiguous
                          ? `unresolved · ${lineage.candidateWorkflows.length} recent runs wrote ${artifact.filePath}`
                          : "unresolved · source run not visible in the current lineage window"}
                      </div>
                    </div>
                  )}
                  {sourceWorkflow && (
                    <div className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">source run</div>
                      <div className="cockpit-value">
                        {[
                          sourceWorkflow.workflowName,
                          sourceWorkflow.summary,
                          workflowSupervisionLabel(sourceWorkflow),
                          formatAge(sourceWorkflow.updatedAt),
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Open source run for artifact ${artifact.filePath}`}
                        onClick={() => inspectWorkflowRun(sourceWorkflow)}
                      >
                        Open
                      </button>
                      {workflowCanContinue(sourceWorkflow) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Continue source run for artifact ${artifact.filePath}`}
                          onClick={() => continueWorkflowRun(sourceWorkflow)}
                        >
                          Continue
                        </button>
                      )}
                      {sourceFailure && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Use source failure for artifact ${artifact.filePath}`}
                          onClick={() => queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step)}
                        >
                          Use Failure
                        </button>
                      )}
                      {primaryRelatedOutput && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Compare related output for artifact ${artifact.filePath}`}
                          onClick={() => queueArtifactOutputComparison(artifact, primaryRelatedOutput.filePath)}
                        >
                          Compare
                        </button>
                      )}
                      {renderWorkflowCheckpointControls(
                        sourceWorkflow,
                        `artifact source ${artifact.filePath}`,
                        `${artifact.id}:source-run`,
                      )}
                      {renderWorkflowRecoveryControls(
                        sourceWorkflow,
                        `artifact source ${artifact.filePath}`,
                        `${artifact.id}:source-run`,
                      )}
                    </div>
                  )}
                  {!sourceWorkflow && candidateRuns.map((candidate, index) => (
                    <div key={`${artifact.id}:candidate-source:${candidate.runIdentity ?? candidate.id}`} className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">{index === 0 ? "candidate source" : "candidate branch"}</div>
                      <div className="cockpit-value">
                        {[
                          candidate.workflowName,
                          candidate.summary,
                          workflowSupervisionLabel(candidate),
                          formatAge(candidate.updatedAt),
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Open candidate source run ${candidate.workflowName} for artifact ${artifact.filePath}`}
                        onClick={() => inspectWorkflowRun(candidate)}
                      >
                        Open
                      </button>
                      {workflowOwnFailureContext(candidate) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Use candidate failure ${candidate.workflowName} for artifact ${artifact.filePath}`}
                          onClick={() => queueWorkflowStepContext(candidate, failedWorkflowStep(candidate)!)}
                        >
                          Use Failure
                        </button>
                      )}
                    </div>
                  ))}
                  {compatibleWorkflows.map((workflow) => (
                    <div key={`${artifact.id}:follow-on:${workflow.name}`} className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">follow-on</div>
                      <div className="cockpit-value">
                        {[
                          workflow.name,
                          workflow.description,
                          workflow.risk_level,
                          workflow.availability ?? "ready",
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Run ${workflow.name} from artifact ${artifact.filePath}`}
                        onClick={() =>
                          queueArtifactWorkflowDraft(
                            workflow,
                            artifact.filePath,
                            artifactSourceOutputSurfaceTypes(artifact),
                          )
                        }
                      >
                        Run
                      </button>
                    </div>
                  ))}
                  {relatedOutputs.map((output) => (
                    <div key={`${artifact.id}:related-output:${output.key}`} className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">related output</div>
                      <div className="cockpit-value">
                        {[
                          output.filePath,
                          output.sourceWorkflow.workflowName,
                          output.sourceLabel,
                          formatAge(output.createdAt),
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Open related output run ${output.filePath}`}
                        onClick={() => inspectWorkflowRun(output.sourceWorkflow)}
                      >
                        Open Run
                      </button>
                      {workflowCanContinue(output.sourceWorkflow) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Continue related output run ${output.filePath}`}
                          onClick={() => continueWorkflowRun(output.sourceWorkflow)}
                        >
                          Continue
                        </button>
                      )}
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Use related output ${output.filePath}`}
                        onClick={() => queueComposerDraft(`Use the workspace file "${output.filePath}" as context for the next action.`)}
                      >
                        Use Output
                      </button>
                      {workflowOwnFailureContext(output.sourceWorkflow) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Use related output failure ${output.filePath}`}
                          onClick={() => queueWorkflowStepContext(output.sourceWorkflow, failedWorkflowStep(output.sourceWorkflow)!)}
                        >
                          Use Failure
                        </button>
                      )}
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Compare related output ${output.filePath} with artifact ${artifact.filePath}`}
                        onClick={() => queueArtifactOutputComparison(artifact, output.filePath)}
                      >
                        Compare
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </>
          );
        })()}
        {selectedInspector.kind === "artifact" && browserResultRequested && (
          <section className="cockpit-inspector-stack" aria-label="Verified browser result preview">
            {selectedBrowserResult ? (
              <>
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">browser result</div>
                  <div className="cockpit-value">verified extraction readback</div>
                  <div className="cockpit-value">
                    requests {selectedBrowserResult.request_count ?? "unavailable"}
                  </div>
                </div>
                <section className="cockpit-inspector-stack-row" aria-label="Verified browser result extracts">
                  <div className="cockpit-key">extracts</div>
                  {selectedBrowserResult.extracts.length > 0 ? selectedBrowserResult.extracts.map((extract, index) => (
                    <div key={`browser-extract:${index}:${extract.action_index}`} className="cockpit-inspector-detail">
                      <div className="cockpit-value">
                        extract {index + 1} · action {extract.action_index + 1}
                        {extract.attribute ? ` · attribute ${extract.attribute}` : " · page text"}
                      </div>
                      <pre className="cockpit-inspector-value">{extract.value}</pre>
                    </div>
                  )) : (
                    <div className="cockpit-value">No extracted values.</div>
                  )}
                </section>
                <section className="cockpit-inspector-stack-row" aria-label="Verified browser result checks">
                  <div className="cockpit-key">checks</div>
                  {selectedBrowserResult.checks.length > 0 ? selectedBrowserResult.checks.map((check, index) => (
                    <div key={`browser-check:${index}:${check.kind}`} className="cockpit-value">
                      check {index + 1} · {check.kind} · {check.passed ? "passed" : "failed"}
                      {check.actual_digest ? ` · actual ${check.actual_digest}` : ""}
                    </div>
                  )) : (
                    <div className="cockpit-value">No checks recorded.</div>
                  )}
                </section>
              </>
            ) : (
              <div
                className="cockpit-feedback-status"
                role="status"
                aria-label="Browser result preview unavailable; verified artifact metadata remains available."
              >
                Browser result preview unavailable; verified artifact metadata remains available. Refresh task evidence and retry.
              </div>
            )}
          </section>
        )}
        {selectedInspector.kind === "artifact" && calendarResultRequested && (
          <section className="cockpit-inspector-stack" aria-label="Verified calendar preparation result">
            {selectedCalendarResult ? (
              <>
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">calendar result</div>
                  <div className="cockpit-value">verified preparation readback</div>
                  <div className="cockpit-value">event binding {selectedCalendarResult.event_key} · revision {selectedCalendarResult.event_revision}</div>
                </div>
                <section className="cockpit-inspector-stack-row" aria-label="Verified calendar preparation text">
                  <div className="cockpit-key">summary</div>
                  <pre className="cockpit-inspector-value whitespace-pre-wrap">{selectedCalendarResult.summary}</pre>
                  {selectedCalendarResult.related_sources && <RelatedSourcesReview related={selectedCalendarResult.related_sources} ownerPrincipalId={operatorAuth.principalId} ownerSessionId={operatorAuth.sessionId} />}
                  {(["agenda", "questions", "risks", "preparation_steps"] as const).map((field) => (
                    <div key={field} className="cockpit-inspector-detail">
                      <div className="cockpit-key">{field.replace(/_/g, " ")}</div>
                      {selectedCalendarResult[field].length > 0 ? selectedCalendarResult[field].map((item, index) => <pre key={`${field}:${index}`} className="cockpit-inspector-value whitespace-pre-wrap">{item}</pre>) : <div className="cockpit-value">None recorded.</div>}
                    </div>
                  ))}
                </section>
              </>
            ) : (
              <div className="cockpit-feedback-status" role="status" aria-label="Calendar result preview unavailable; verified artifact metadata remains available.">
                Calendar preparation preview unavailable; verified artifact metadata remains available. Refresh task evidence and retry.
              </div>
            )}
          </section>
        )}
        <div className="cockpit-inspector-details">
          {Object.entries(details).map(([key, value]) => (
            <div key={key} className="cockpit-inspector-detail">
              <div className="cockpit-key">{key.replace(/_/g, " ")}</div>
              <pre className="cockpit-inspector-value">{formatInspectorValue(value)}</pre>
            </div>
          ))}
        </div>
      </div>
    );
  }

  function renderDeepLoadButton(pane: DeepPaneKey, label: string, onClick: () => void) {
    const state = deepPaneLoadState[pane];
    const buttonLabel = state === "loading" ? "loading" : state === "loaded" ? "refresh" : "load";
    return (
      <button
        type="button"
        className="cockpit-operator-button"
        aria-label={`${buttonLabel} ${label}`}
        disabled={state === "loading"}
        onClick={onClick}
      >
        {buttonLabel}
      </button>
    );
  }

  function renderDeepLoadState(pane: DeepPaneKey) {
    const state = deepPaneLoadState[pane];
    if (state === "idle") return "not loaded";
    if (state === "loading") return "loading";
    if (state === "loaded") return "loaded";
    if (state === "stale") return "stale";
    return "unavailable";
  }

  // OperatorSurfacePane is memoized (#1368). Event callbacks reach it through stable
  // wrappers; the helpers it calls while rendering keep their identity until the data
  // they read changes, so the pane re-renders exactly then.
  const operatorSurfaceActions = useLatestCallbacks({
    activateStarterPack,
    appendOperatorFeed,
    approveOperatorTriageEntry,
    bootstrapCapability,
    buildWorkflowRedirectDraft,
    continueOperatorTriageEntry,
    continueOperatorWorkflowEntry,
    continueWorkflowBestContinuation,
    continueWorkflowRun,
    executeRunbook,
    fetchCockpitBatch,
    fetchCockpitJson,
    handleApprovalDecision,
    handleExtensionLifecycleFailure,
    inspectLatestWorkflowBranch,
    inspectOperatorEvidenceEntry,
    inspectOperatorTriageEntry,
    inspectOperatorWorkflowEntry,
    inspectWorkflowBestContinuation,
    inspectWorkflowRun,
    installCatalogItem,
    loadBenchmarkProof,
    loadGuardianMemory,
    markDeepPaneLoaded,
    openExtensionStudio,
    openOperatorTriageThread,
    openOperatorWorkflowThread,
    openThread,
    preflightCapability,
    queueArtifactFollowOnPlan,
    queueComposerDraft,
    queueLiveWorkflowResumePlan,
    queueThreadDraft,
    queueWorkflowBestContinuationComparison,
    queueWorkflowFamilyPlan,
    queueWorkflowLatestFailureContext,
    queueWorkflowOutputComparison,
    queueWorkflowOutputContext,
    queueWorkflowStepContext,
    refreshCockpit,
    repairWorkflowReplay,
    runCapabilityAction,
    runCapabilityActions,
    sendTestNativeNotification,
    testMcpServer,
    toggleMcpServer,
    toggleSkill,
    updateDeepPaneState,
    updateMcpPolicy,
    updateToolPolicy,
  });
  const operatorSurfaceApprovalActionDisabled = useCallback(approvalActionDisabled, [approvalLoadState, approvalState, operatorAuth]);
  const operatorSurfaceFailedWorkflowStep = useCallback(failedWorkflowStep, []);
  const operatorSurfaceRenderDeepLoadButton = useCallback(renderDeepLoadButton, [deepPaneLoadState]);
  const operatorSurfaceRenderDeepLoadState = useCallback(renderDeepLoadState, [deepPaneLoadState]);
  const operatorSurfaceWorkflowBestContinuationRun = useCallback(workflowBestContinuationRun, [operatorAuth, pendingApprovals, sessionId, workflowFamilyByRootIdentity, workflowRunById, workflowRunByIdentity]);
  const operatorSurfaceWorkflowCanContinue = useCallback(workflowCanContinue, [operatorAuth, pendingApprovals, sessionId]);
  const operatorSurfaceWorkflowLatestBranchRun = useCallback(workflowLatestBranchRun, [workflowChildrenByParentIdentity, workflowFamilyByRootIdentity, workflowRunByIdentity]);
  const operatorSurfaceWorkflowLatestFailureContext = useCallback(workflowLatestFailureContext, [workflowFamilyByRootIdentity, workflowRunById, workflowRunByIdentity]);
  const operatorSurfaceWorkflowPrimaryOutputPath = useCallback(workflowPrimaryOutputPath, [workflowRunById, workflowRunByIdentity]);

  return (
    <div className="cockpit-shell">
      <ChannelTaskReview handle={channelReviewHandle} ownerPrincipalId={operatorAuth.principalId}
        ownerSessionId={operatorAuth.sessionId}
        goalScope={JSON.stringify(activeGoalsForCockpit.map(goal => [goal.id, goal.revision, goal.owner_session_id, goal.status]))}
        onVerified={receipt => {
          setDiscardChannelReviewTaskId(null);
          channelReviewTaskRef.current = receipt.taskId;
          setFocusTaskId(receipt.taskId); selectCockpitSection("work");
        }}
        onDiscard={() => {
          const prior = channelReviewTaskRef.current;
          if (prior) {
            setDiscardChannelReviewTaskId(prior);
            setFocusTaskId(current => current === prior ? null : current);
          }
          channelReviewTaskRef.current = null;
        }} />
      <ChannelOutputReview handle={channelOutputHandle} ownerPrincipalId={operatorAuth.principalId}
        ownerSessionId={operatorAuth.sessionId}
        goalScope={JSON.stringify(activeGoalsForCockpit.map(goal => [goal.id, goal.revision, goal.owner_session_id, goal.status]))}
        onVerified={receipt => {
          setFocusTaskId(receipt.taskId); selectCockpitSection("work");
          inspectWorkBoardArtifact({ reference: receipt.reference, ownerSessionId: receipt.ownerSessionId,
            workflowRunId: receipt.workflowRunId, parentWorkflowRunId: null });
          channelOutputInspectionRef.current = { generation: workBoardInspectionGenerationRef.current, taskId: receipt.taskId };
        }}
        onDiscard={() => {
          const prior = channelOutputInspectionRef.current;
          if (prior && prior.generation === workBoardInspectionGenerationRef.current) {
            workBoardInspectionGenerationRef.current += 1;
            setSelectedInspector(null);
            setFocusTaskId(current => current === prior.taskId ? null : current);
          }
          channelOutputInspectionRef.current = null;
        }} />
      <header className="cockpit-topbar cockpit-shell-header">
        <div className="cockpit-brand">
          <span className="cockpit-brandmark">SERAPH</span>
          <span className="cockpit-brand-divider" aria-hidden="true">/</span>
          <span className="cockpit-brand-section">{COCKPIT_SECTION_LABELS[activeSection]}</span>
        </div>

        <div className="cockpit-shell-header-actions">
          {approvalLoadState === "ready" && pendingApprovals.length > 0 ? (
            <button
              type="button"
              className="cockpit-attention-pill"
              onClick={() => openApprovalsPane()}
              title="Review approvals that are blocking Seraph"
            >
              {pendingApprovalCountLabel(pendingApprovals.length)} approval{pendingApprovals.length === 1 ? "" : "s"} waiting
            </button>
          ) : null}
          <CockpitStatusMenu
            items={shellStatusItems}
            summary={shellStatusSummary}
            headline={chatRuntimeIdentity.model ?? chatRuntimeIdentity.label}
            onAction={handleShellStatusAction}
          />
          <button
            type="button"
            className="cockpit-shell-button"
            onClick={() => setPaletteOpen(true)}
            aria-label="Command palette"
            title="Command palette: capabilities, workflows and repair actions (Ctrl+K or ⌘K)"
          >
            <span className="cockpit-shell-button-label">Commands</span>
            <kbd className="cockpit-kbd" aria-hidden="true">⌘K</kbd>
          </button>
          <button
            type="button"
            className="cockpit-shell-button"
            onClick={() => setSettingsPanelOpen(true)}
            title="Settings (Shift+S)"
          >
            Settings
          </button>
          <CockpitMoreMenu items={moreMenuItems} />
        </div>

        <div className="cockpit-menu-anchor" ref={windowsMenuRef}>
            {windowsMenuOpen && (
              <div role="dialog" aria-label="Workspace windows" className="cockpit-windows-menu cockpit-windows-menu--brand cockpit-window-launcher-drawer retro-scrollbar">
                <div className="cockpit-window-launcher-header">
                  <div className="cockpit-window-launcher-title">Workspace windows</div>
                  <div className="cockpit-window-launcher-meta">{visiblePaneCount}/{COCKPIT_PANES.length} visible</div>
                  <button
                    type="button"
                    className="cockpit-windows-menu-action"
                    aria-label="Close windows menu"
                    onClick={() => setWindowsMenuOpen(false)}
                  >
                    Close
                  </button>
                </div>
                <div className="cockpit-windows-menu-group" role="group" aria-label="Layout">
                  <div className="cockpit-windows-menu-group-title">Layout</div>
            <div className="cockpit-layout-row">
              {Object.values(COCKPIT_LAYOUTS).map((layout) => (
                <button
                  key={layout.id}
                  className={`cockpit-action cockpit-action--ghost ${
                    activeLayoutId === layout.id ? "cockpit-action--active" : ""
                  }`}
                  onClick={() => handleSelectLayout(layout.id)}
                  title={layout.description}
                >
                  {layout.label}
                </button>
              ))}
              <button className="cockpit-action cockpit-action--ghost" onClick={handleResetWorkspace}>
                Reset view
              </button>
              <button className="cockpit-action cockpit-action--ghost" onClick={handleSaveWorkspace}>
                Save view
              </button>
            </div>
                </div>
                <div className="cockpit-windows-menu-toolbar">
                  <button
                    className="cockpit-windows-menu-action"
                    onClick={() => {
                      setAdvancedWorkspaceOpen(true);
                      showAllPanes();
                    }}
                  >
                    Show all
                  </button>
                  <button className="cockpit-windows-menu-action" onClick={() => hideNonCorePanes()}>
                    Hide non-core
                  </button>
                  <button className="cockpit-windows-menu-action" onClick={handleResetWorkspace}>
                    Reset workspace
                  </button>
                </div>
                {panesByGroup.map(([group, panes]) => (
                  <div key={group} className="cockpit-windows-menu-group">
                    <div className="cockpit-windows-menu-group-title">{group}</div>
                    {panes.map((pane) => {
                      const isCorePane = CORE_PANE_IDS.includes(pane.id);
                      return (
                        <div key={pane.id} className="cockpit-windows-menu-row">
                          <button
                            className={`cockpit-windows-menu-toggle ${paneVisibility[pane.id] ? "active" : ""}`}
                            onClick={() => togglePaneVisible(pane.id)}
                          >
                            <span className="cockpit-windows-menu-check">{paneVisibility[pane.id] ? "■" : "□"}</span>
                            <span>{pane.label}</span>
                            {isCorePane ? <span className="cockpit-windows-menu-core">core</span> : null}
                          </button>
                          <button
                            className="cockpit-windows-menu-focus"
                            onClick={() => focusPane(pane.id)}
                          >
                            Focus
                          </button>
                        </div>
                      );
                    })}
                  </div>
                ))}
              </div>
            )}
        </div>
      </header>

      <RuntimeOwnerBanner guardian={runtimeOwners.guardian} domains={runtimeOwners.domains} lifecycle={runtimeOwners.lifecycle} />

      <div className={`cockpit-main-stage ${chatDockOpen ? "cockpit-main-stage--dock-open" : "cockpit-main-stage--dock-closed"}`}>
        <CockpitSectionNav
          activeSection={activeSection}
          onSelect={selectCockpitSection}
          attention={(
            <section className="cockpit-attention" aria-label="Needs you" data-testid="cockpit-attention">
              <h2 className="cockpit-attention-title">Needs you</h2>
              {approvalLoadState === "ready" ? (
                pendingApprovals.length > 0 ? (
                  <button type="button" className="cockpit-attention-row cockpit-attention-row--warning" onClick={() => openApprovalsPane()}>
                    <span className="cockpit-attention-count">{pendingApprovalCountLabel(pendingApprovals.length)}</span>
                    <span>approval{pendingApprovals.length === 1 ? "" : "s"} waiting</span>
                  </button>
                ) : (
                  <p className="cockpit-attention-row cockpit-attention-row--clear">No approvals waiting</p>
                )
              ) : (
                <button type="button" className="cockpit-attention-row" onClick={() => handleShellStatusAction({ kind: "refresh", label: "Check again" })}>
                  <span>{approvalLoadState === "loading" ? "Checking approvals…" : "Approvals not confirmed · check again"}</span>
                </button>
              )}
              {daemonPresence && daemonPresence.pending_notification_count > 0 ? (
                <button type="button" className="cockpit-attention-row" onClick={() => openSettingsSection("native")}>
                  <span className="cockpit-attention-count">{daemonPresence.pending_notification_count}</span>
                  <span>desktop notification{daemonPresence.pending_notification_count === 1 ? "" : "s"} queued</span>
                </button>
              ) : null}
              <button type="button" className="cockpit-attention-link" onClick={() => selectCockpitSection("home")}>
                Next steps, Inbox decisions and blocked work are on Home
              </button>
            </section>
          )}
        />
        <main className="cockpit-section-content" id="cockpit-main" tabIndex={-1}>
      {advancedWorkspaceOpen ? (
        <div className="cockpit-advanced-banner" role="status">
          <span>Workspace windows are open: drag pane headers to arrange them.</span>
          <button type="button" className="cockpit-shell-button cockpit-shell-button--compact" onClick={() => { setAdvancedWorkspaceOpen(false); setWindowsMenuOpen(false); }}>
            Close windows
          </button>
        </div>
      ) : null}
      {activeSection === "goals" ? <div className="cockpit-goals-host" ref={setGoalsInlineHost} /> : null}

      {currentHomeInspection && activeSection !== "home" ? <button type="button" onClick={() => selectCockpitSection("home")}>Return to Home snapshot</button> : null}
      <div hidden={activeSection !== "home"}>
        <CockpitHome
          active={activeSection === "home"}
          authenticated={Boolean(attentionOwner)}
          shellPendingApprovals={approvalLoadState === "ready" ? pendingApprovals.length : null}
          owner={attentionOwner}
          focusAttentionId={currentHomeInspection?.focusId ?? attentionNavigation.homeFocusId}
          onAttentionFocused={() => {
            // A focus request is used once; later Home re-reads must not move focus again (#1368).
            setHomeInspection(current => current && current.focusId !== null ? { ...current, focusId: null } : current);
            attentionNavigation.clearFocus();
          }}
          onOpenContinuation={(target, item, focusId) => {
            if (!attentionOwner || !attentionOwnerKey) return;
            setHomeInspection({ ownerKey: attentionOwnerKey, target, focusId });
            if (target.kind === "task" || target.kind === "output") {
              attentionNavigation.fromHome({ id: focusId, kind: "task", taskId: target.task_id, title: target.task_id, reason: "Inspect owning metadata", updatedAt: item.source_at, goalId: "goal_id" in item ? item.goal_id : null, threadId: null, recoveryAction: null, readOnly: item.ownership_access === "recovered_read_only", metadataConfirmed: true, priority: 0 });
              setFocusTaskId(target.task_id); selectCockpitSection("work");
            } else if (target.kind === "inbox") {
              setSelectedGuardianCandidate(null);
              attentionNavigation.focusInbox(target.inbox_id);
              selectCockpitSection("inbox");
            } else if (target.kind === "approval") openApprovalsPane(target.approval_id);
            else if (target.kind === "method") selectCockpitSection("library");
            else { selectCockpitSection("goals"); appEventBus.emit("attention:inspect-goal", { ...attentionOwner, goalId: target.goal_id, goalRevision: target.goal_revision, programmeId: target.kind === "programme" ? target.programme_id : null }); }
          }}
          onOpenAttention={(item) => {
            if (item.taskId && attentionNavigation.fromHome(item)) {
              setFocusTaskId(item.taskId);
              selectCockpitSection("work");
            } else if (item.inboxId) {
              setSelectedGuardianCandidate(null);
              attentionNavigation.focusInbox(item.inboxId);
              selectCockpitSection("inbox");
            }
          }}
          onOpenSection={selectCockpitSection}
          onOpenApprovals={openApprovalsPane}
          goalSummary={currentGoal ? {
            goalId: currentGoal.id,
            goalRevision: currentGoal.revision ?? 0,
            ownerSessionId: currentGoal.owner_session_id ?? "",
            title: currentGoal.title,
            status: currentGoal.status,
            criterion: currentGoalLoop?.goal.id===currentGoal.id && currentGoalLoop.goal.revision===currentGoal.revision
              ? currentGoalLoop.criterion?.description ?? null : currentGoal.success_criterion?.description ?? null,
          } : null}
          onOpenTask={(taskId) => {
            setFocusTaskId(taskId);
            selectCockpitSection("work");
          }}
        />
      </div>

      {activeSection === "reports" ? (
        <ReportsPanel
          key={attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : "unconfirmed"}
          active
          authenticated={Boolean(attentionOwner)}
        />
      ) : null}

      {activeSection === "inbox" ? (
        <section className="cockpit-section-surface cockpit-inbox-surface" data-testid="cockpit-inbox-section">
          <div className="cockpit-section-header">
            <div>
              <div className="cockpit-eyebrow">INBOX</div>
              <h2>Decisions</h2>
              <p>Things Seraph noticed that need a decision from you.</p>
            </div>
          </div>
          <div className="cockpit-inbox-layout">
            <GuardianInboxPanel
              key={attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : "unconfirmed"}
              ref={guardianInboxRef}
              currentOwnerPrincipalId={attentionOwner?.principalId ?? null}
              currentRootId={attentionOwner?.sessionId ?? null}
              active
              pageSize={20}
              pollIntervalMs={0}
              focusItemId={attentionNavigation.inboxFocusId}
              autoFocusAcceptedTask
              onSelectItem={setSelectedGuardianCandidate}
              selectedItemId={selectedGuardianCandidate?.id ?? null}
              onRefreshSelectedItem={refreshSelectedGuardianCandidate}
              onOpenTask={(taskId, item) => {
                attentionNavigation.fromInbox(taskId, item);
                setFocusTaskId(taskId);
                selectCockpitSection("work");
              }}
              onOpenGoals={() => selectCockpitSection("goals")}
              onOpenWork={() => selectCockpitSection("work")}
              onInspectArtifact={inspectGuardianInboxArtifact}
            />
            <GuardianCandidateInspector
              item={selectedGuardianCandidate}
              onClose={() => {
                const itemId = selectedGuardianCandidate?.id;
                setSelectedGuardianCandidate(null);
                if (itemId) window.setTimeout(() => {
                  const testId = `guardian-inbox-row-${itemId}`;
                  Array.from(document.querySelectorAll<HTMLElement>("[data-testid^=\"guardian-inbox-row-\"]"))
                    .find((row) => row.dataset.testid === testId)
                    ?.focus();
                }, 0);
              }}
              onOpenTask={(taskId) => {
                attentionNavigation.fromInbox(taskId, selectedGuardianCandidate);
                setFocusTaskId(taskId);
                selectCockpitSection("work");
              }}
              onInspectArtifact={inspectGuardianInboxArtifact}
            />
          </div>
        </section>
      ) : null}

      {activeSection === "library" ? (
        <>
          {currentHomeInspection?.target.kind === "method" && attentionOwner ? <HomeMethodInspection key={`${attentionOwnerKey}:${currentHomeInspection.target.proposal_id}`} target={currentHomeInspection.target} owner={attentionOwner} /> : null}
          <ProcedureV2Review
            active
            ownerPrincipalId={operatorAuth.principalId}
            ownerSessionId={operatorAuth.sessionId}
            selectedSourceTask={selectedProcedureSourceTask}
            goals={activeGoalsForCockpit}
            pendingApprovals={pendingApprovals.map((approval) => ({
              id: approval.id,
              status: approval.status,
              tool_name: approval.tool_name,
              summary: redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context),
              expires_at: approval.expires_at,
            }))}
            onOpenApprovals={openApprovalsPane}
            onOpenTask={(taskId) => {
              setFocusTaskId(taskId);
              selectCockpitSection("work");
            }}
          />
          <CanonicalMemoryPanel
            active
            onOpenTask={(taskId) => {
              setFocusTaskId(taskId);
              selectCockpitSection("work");
            }}
            onOpenMemoryControls={() => {
              setAdvancedWorkspaceOpen(true);
              focusPane("operator_surface_pane");
              void loadGuardianMemory();
            }}
            onOpenCapabilities={() => {
              setLibraryCapabilitiesOpen(true);
              setPaneVisible("operator_surface_pane", true);
              focusPane("operator_surface_pane");
            }}
            onInspectLink={(link: CanonicalMemoryLink) => {
              const id = link.id;
              if (!id || !operatorAuth.sessionId) {
                setOperatorStatus("Memory evidence is unavailable because its owner-bound reference is incomplete.");
                return;
              }
              if (link.kind.includes("artifact")) {
                setLibraryInspectorOpen(true);
                inspectWorkBoardArtifact({
                  reference: { artifact_id: id },
                  ownerSessionId: operatorAuth.sessionId,
                  workflowRunId: null,
                  parentWorkflowRunId: null,
                });
                return;
              }
              setOperatorStatus(`Memory ${link.kind} ${id} is an opaque reference without an owner task link. It remains unavailable in this surface.`);
            }}
          />
        </>
      ) : null}

      {legacyWorkspaceVisible ? (
      <WorkspaceDockedContext.Provider value={!advancedWorkspaceOpen}>
      <div className={`cockpit-workspace ${advancedWorkspaceOpen ? "cockpit-workspace--floating" : "cockpit-workspace--docked"}`}>
        {visibleSections.rail && (
          <>
            {advancedWorkspaceOpen && paneVisibility.sessions_pane && (
              <CockpitWorkspaceWindow
                panelId="sessions_pane"
                title="Sessions"
                meta={activeSession ? activeSession.title : "fresh thread"}
                hint={COCKPIT_WINDOW_HINTS.sessions}
                showHint={cockpitHintsEnabled}
                minWidth={260}
                minHeight={180}
                onClose={() => closeWindowPane("sessions_pane")}
              >
                <section className="cockpit-panel cockpit-panel--embedded">
                  <div className="cockpit-session-helper">
                    <div className="cockpit-key">thread control</div>
                    <div className="cockpit-session-helper-row">
                      <div className="cockpit-session-helper-text">
                        Start fresh opens a blank thread and keeps earlier sessions in the list. Seraph names it after the first completed reply.
                      </div>
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        onClick={() => newSession()}
                      >
                        Start fresh
                      </button>
                    </div>
                  </div>
                  <div className="cockpit-list">
                    {sessions.slice(0, 8).map((session) => (
                      <button
                        key={session.id}
                        className={`cockpit-session ${session.id === sessionId ? "active" : ""}`}
                        onClick={() => {
                          clearSessionContinuity(session.id);
                          switchSession(session.id, "live");
                        }}
                      >
                        <span className="cockpit-session-title">
                          {session.title}
                          {sessionContinuity[session.id] && (
                            <span className="cockpit-session-badge">
                              {sessionContinuity[session.id] === "new_activity"
                                ? "new activity"
                                : sessionContinuity[session.id]}
                            </span>
                          )}
                        </span>
                        <span className="cockpit-session-meta">{formatAge(session.updated_at)}</span>
                      </button>
                    ))}
                    {sessions.length === 0 && (
                      <div className="cockpit-empty">No saved sessions yet.</div>
                    )}
                  </div>
                </section>
              </CockpitWorkspaceWindow>
            )}

            {advancedWorkspaceOpen && paneVisibility.goals_pane && (
              <CockpitWorkspaceWindow
                panelId="goals_pane"
                title="Priorities"
                meta={loadingGoals ? "refreshing" : `${dashboard?.active_count ?? 0} active`}
                hint={COCKPIT_WINDOW_HINTS.goals}
                showHint={cockpitHintsEnabled}
                minWidth={280}
                minHeight={220}
                onClose={() => closeWindowPane("goals_pane")}
              >
                <section className="cockpit-panel cockpit-panel--embedded">
                  {dashboard ? (
                    <div className="cockpit-domain-stack">
                      {Object.entries(dashboard.domains).map(([domain, stat]) => (
                        <div key={domain} className="cockpit-domain-row">
                          <div className="cockpit-domain-label">{domain.replace("_", " ")}</div>
                          <div className="cockpit-domain-bar">
                            <div
                              className="cockpit-domain-fill"
                              style={{ width: `${stat.progress}%` }}
                            />
                          </div>
                          <div className="cockpit-domain-value">{stat.progress}%</div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="cockpit-empty">Priority board unavailable.</div>
                  )}
                  <div className="cockpit-sublist">
                    {topGoals.map((goal) => (
                      <div key={goal} className="cockpit-sublist-item">
                        {goal}
                      </div>
                    ))}
                    {topGoals.length === 0 && <div className="cockpit-empty">No active priorities yet.</div>}
                  </div>
                </section>
              </CockpitWorkspaceWindow>
            )}

            {advancedWorkspaceOpen && paneVisibility.outputs_pane && (
              <CockpitWorkspaceWindow
                panelId="outputs_pane"
                title="Recent outputs"
                meta={`${artifacts.length} files`}
                hint={COCKPIT_WINDOW_HINTS.outputs}
                showHint={cockpitHintsEnabled}
                minWidth={280}
                minHeight={180}
                onClose={() => closeWindowPane("outputs_pane")}
              >
                <section className="cockpit-panel cockpit-panel--embedded">
                  <DocumentReader
                    goals={activeGoalsForCockpit}
                    ownerPrincipalId={operatorAuth.principalId}
                    ownerSessionId={operatorAuth.sessionId}
                    onOpenTask={(taskId) => {
                      setFocusTaskId(taskId);
                      selectCockpitSection("work");
                    }}
                  />
                  <div className="cockpit-list">
                    {artifacts.map((artifact) => {
                      const lineage = resolveArtifactLineage(artifact);
                      const sourceWorkflow = lineage.sourceWorkflow;
                      const sourceFailure = artifactLatestFailureContext(artifact);
                      const primaryRelatedOutput = artifactPrimaryRelatedOutput(artifact);
                      const compatibleWorkflows = artifactCompatibleFollowOnWorkflows(artifact).slice(0, 1);
                      return (
                        <div key={artifact.id} className="cockpit-row">
                          <button
                            className={`cockpit-row-button ${
                              selectedInspector?.kind === "artifact" && selectedInspector.artifact.id === artifact.id
                                ? "active"
                                : ""
                            }`}
                            onClick={() => setSelectedInspector({ kind: "artifact", artifact })}
                          >
                            <div className="cockpit-row-header">
                              <span className="cockpit-role">{artifact.filePath}</span>
                              <span className="cockpit-row-age">{formatAge(artifact.createdAt)}</span>
                            </div>
                            <div className="cockpit-row-body">{artifact.summary}</div>
                            <div className="cockpit-row-meta">
                              {artifact.source}
                              {sourceWorkflow ? ` · ${sourceWorkflow.workflowName} · ${workflowSupervisionLabel(sourceWorkflow)}` : ""}
                              {lineage.ambiguous ? ` · source ambiguous` : !sourceWorkflow ? ` · source unresolved` : ""}
                              {sourceFailure ? ` · failure context ready` : ""}
                              {primaryRelatedOutput ? ` · related ${primaryRelatedOutput.filePath}` : ""}
                              {compatibleWorkflows.length > 0 ? ` · ${compatibleWorkflows.length} follow-on ready` : ""}
                            </div>
                          </button>
                          <div className="cockpit-feedback-row">
                            <button
                              className="cockpit-feedback-button"
                              onClick={() =>
                                queueComposerDraft(
                                  `Use the workspace file "${artifact.filePath}" as context for the next action.`,
                                )
                              }
                            >
                              Use
                            </button>
                            <button
                              className="cockpit-feedback-button"
                              onClick={() => queueArtifactFollowOnPlan(artifact)}
                            >
                              Draft Next Step
                            </button>
                            {sourceWorkflow && (
                              <button
                                className="cockpit-feedback-button"
                                onClick={() => inspectWorkflowRun(sourceWorkflow)}
                              >
                                Open Source
                              </button>
                            )}
                            {sourceWorkflow && workflowCanContinue(sourceWorkflow) && (
                              <button
                                className="cockpit-feedback-button"
                                onClick={() => continueWorkflowRun(sourceWorkflow)}
                              >
                                Continue Source
                              </button>
                            )}
                            {sourceFailure && (
                              <button
                                className="cockpit-feedback-button"
                                onClick={() => queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step)}
                              >
                                Use Source Failure
                              </button>
                            )}
                            {primaryRelatedOutput && (
                              <button
                                className="cockpit-feedback-button"
                                onClick={() => queueArtifactOutputComparison(artifact, primaryRelatedOutput.filePath)}
                              >
                                Compare Related
                              </button>
                            )}
                            {compatibleWorkflows.map((workflow) => (
                              <button
                                key={`${artifact.id}:outputs-pane:${workflow.name}`}
                                className="cockpit-feedback-button"
                                onClick={() =>
                                  queueArtifactWorkflowDraft(
                                    workflow,
                                    artifact.filePath,
                                    artifactSourceOutputSurfaceTypes(artifact),
                                  )
                                }
                              >
                                Run {workflow.name}
                              </button>
                            ))}
                          </div>
                        </div>
                      );
                    })}
                    {artifacts.length === 0 && (
                      <div className="cockpit-empty">No recent file outputs in the current audit window.</div>
                    )}
                  </div>
                </section>
              </CockpitWorkspaceWindow>
            )}

            {advancedWorkspaceOpen && paneVisibility.approvals_pane && (
              <CockpitWorkspaceWindow
                panelId="approvals_pane"
                title="Pending approvals"
                meta={approvalLoadState === "loading"
                  ? "refreshing"
                  : approvalLoadState === "stale"
                    ? "unavailable"
                    : `${pendingApprovals.length} waiting`}
                hint={COCKPIT_WINDOW_HINTS.approvals}
                showHint={cockpitHintsEnabled}
                minWidth={300}
                minHeight={220}
                onClose={() => closeWindowPane("approvals_pane")}
              >
                <section className="cockpit-panel cockpit-panel--embedded">
                  {approvalLoadState === "loading" && (
                    <div className="cockpit-sublist-item" role="status" aria-live="polite">
                      Refreshing the authoritative approval list…
                    </div>
                  )}
                  {approvalLoadState === "stale" && (
                    <div className="cockpit-sublist-item" role="alert">
                      The approval list could not be refreshed. Existing approval actions remain unavailable until the owner-bound list is read successfully.
                    </div>
                  )}
                  {pendingLifecycleApprovalId && exactApprovalLoadState === "loading" && (
                    <div className="cockpit-sublist-item" role="status" aria-live="polite">
                      Reading the exact server-owned approval before selecting it…
                    </div>
                  )}
                  {pendingLifecycleApprovalId && exactApprovalLoadState === "unavailable" && (
                    <div className="cockpit-sublist-item" role="alert">
                      The exact approval <span className="font-mono">{pendingLifecycleApprovalId}</span> could not be read for this owner session. No other approval was selected; retry from the procedure card.
                    </div>
                  )}
                  {pendingLifecycleApprovalId && exactApprovalLoadState === "missing" && (
                    <div className="cockpit-sublist-item" role="status" aria-live="polite">
                      Exact approval <span className="font-mono">{pendingLifecycleApprovalId}</span> is unavailable for this owner session. No other pending approval was selected; refresh the procedure card to reconcile its server-owned receipt.
                    </div>
                  )}
                  <div className="cockpit-list">
                    {pendingApprovals.map((approval) => (
                      <div key={approval.id} className="cockpit-row">
                      <button
                        className={`cockpit-row-button ${
                          selectedInspector?.kind === "approval" && selectedInspector.approval.id === approval.id
                            ? "active"
                            : ""
                        }`}
                        onClick={() => setSelectedInspector({ kind: "approval", approval })}
                      >
                        <div className="cockpit-row-header">
                          <span className="cockpit-role">{approval.tool_name}</span>
                          <span className="cockpit-row-age">{formatAge(approval.created_at)}</span>
                        </div>
                        <div className="cockpit-row-body">{redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}</div>
                        <div className="cockpit-row-meta">
                          {approval.risk_level} risk
                          {approval.thread_label
                            ? ` · ${approval.thread_label}`
                            : approval.thread_id
                              ? ` · thread ${approval.thread_id.slice(0, 6)}`
                              : ""}
                        </div>
                        {isLocalHostExecutionApproval(approval) && (
                          <div className="cockpit-row-meta text-amber-200">Host permission · no isolation guarantee · review the exact host scope</div>
                        )}
                      </button>
                      <div className="cockpit-feedback-row">
                        {approval.resume_message && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() =>
                              void queueThreadDraft(
                                redactApprovalText(
                                  approval.resume_message,
                                  approval.approval_scope ?? approval.approval_context,
                                ),
                                approval.thread_id ?? approval.session_id,
                              )
                            }
                          >
                            Continue
                          </button>
                        )}
                        {(approval.thread_id || approval.session_id) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(approval.thread_id ?? approval.session_id)}
                          >
                            Open Thread
                          </button>
                        )}
                        <button
                          className="cockpit-feedback-button"
                          disabled={approvalActionDisabled(approval)}
                          onClick={() => void handleApprovalDecision(approval, "approve")}
                        >
                          {approvalActionLabel(approval)}
                        </button>
                        <button
                          className="cockpit-feedback-button"
                          disabled={approvalActionDisabled(approval)}
                          onClick={() => void handleApprovalDecision(approval, "deny")}
                        >
                          Deny
                        </button>
                        <span className="cockpit-feedback-status">
                          {approvalState[approval.id] ?? "pending"}
                        </span>
                      </div>
                      </div>
                    ))}
                    {pendingApprovals.length === 0 && approvalLoadState === "ready" && !pendingLifecycleApprovalId && (
                      <div className="cockpit-empty">No pending approvals.</div>
                    )}
                  </div>
                </section>
              </CockpitWorkspaceWindow>
            )}
          </>
        )}

        {advancedWorkspaceOpen && paneVisibility.response_pane && (latestResponse || isAgentBusy) && (
          <CockpitWorkspaceWindow
            panelId="response_pane"
            title="Latest response"
            meta={
              latestResponse
                ? `${labelForRole(latestResponse)} · ${formatAge(latestResponse.timestamp)}`
                : "awaiting first reply"
            }
            hint="The newest assistant output stays pinned here while you keep the rest of the workspace visible."
            showHint={cockpitHintsEnabled}
            minWidth={420}
            minHeight={160}
            onClose={() => closeWindowPane("response_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded cockpit-panel--response">
              {isAgentBusy && (
                <div className="cockpit-pending-response" aria-live="polite">
                  <div className="cockpit-row-header">
                    <span className="cockpit-role">status</span>
                    <span className="cockpit-row-meta">agent responding</span>
                  </div>
                  <div className="cockpit-pending-copy">
                    Seraph is responding
                    <span className="cockpit-thinking-inline" aria-hidden="true">
                      <span className="thinking-dot">.</span>
                      <span className="thinking-dot">.</span>
                      <span className="thinking-dot">.</span>
                    </span>
                  </div>
                </div>
              )}
              {latestResponse ? (
                <div className="cockpit-response-body">{latestResponse.content}</div>
              ) : (
                <div className="cockpit-empty cockpit-response-empty">
                  No response yet. Send a message below to begin this thread.
                </div>
              )}
            </section>
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.guardianState && (
          <CockpitWorkspaceWindow
            panelId="guardian_state_pane"
            title="Guardian state"
            meta={
              operatorGuardianState
                ? `${operatorGuardianState.summary.overall_confidence} · ${operatorGuardianState.summary.action_posture.replace(/_/g, " ")}`
                : `${observerState?.time_of_day ?? "pending"} · ${observerState?.day_of_week ?? "today"}`
            }
            hint={COCKPIT_WINDOW_HINTS.guardianState}
            showHint={cockpitHintsEnabled}
            minWidth={420}
            minHeight={260}
            onClose={() => closeWindowPane("guardian_state_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded">
              <OutcomeCockpitPanel
                goal={outcomeGoal}
                work={outcomeWork}
                approval={outcomeApprovalSummary}
                route={outcomeRoute}
                evidence={outcomeEvidence}
                result={outcomeResult}
                workLoadState={workflowLoadState === "failed"
                  ? "degraded"
                  : workflowLoadState === "idle"
                    ? "partial_metadata"
                    : workflowLoadState === "loaded"
                      ? "active"
                      : workflowLoadState}
                approvalLoadState={approvalLoadState}
                recoveryAuthorized={recoveryAuthorityReady}
                sourceWatchGoal={outcomeGoal}
                githubConnectionReady={githubConnectionReady}
                githubConnectionLoaded={githubConnectionLoaded}
                githubFollowthrough={githubFollowthrough}
                onPrepareGitHubIssue={() => void prepareGitHubFollowthrough("create_issue")}
                onPrepareGitHubComment={() => void prepareGitHubFollowthrough("create_comment")}
                onExecuteGitHubFollowthrough={() => void executeGitHubFollowthrough()}
                onCancelGitHubFollowthrough={() => void cancelGitHubFollowthrough()}
                onReconcileGitHubFollowthrough={() => void reconcileGitHubFollowthrough()}
                githubCapacityAcknowledgmentScope={operatorAuth.status === "authenticated" ? capacityScope : null}
                onCloseGitHubCapacity={acknowledged => { void closeGitHubCapacity(acknowledged); }}
                githubCapacityCloseInspection={capacityInspection?.scope === capacityScope ? capacityInspection.result : null}
                onInspectGitHubCapacity={() => { void inspectGitHubCapacity(); }}
                onDiscardRejectedGitHubCapacity={() => { void inspectGitHubCapacity(true); }}
                onOpenPriorities={() => setQuestPanelOpen(true)}
                onLoadWork={() => void loadWorkflowRuns()}
                onInspectWork={() => inspectWorkflowRun(outcomeWorkflow)}
                onOpenThread={() => {
                  const threadId = outcomeApproval?.thread_id
                    ?? outcomeApproval?.session_id
                    ?? outcomeWorkflow?.threadId
                    ?? outcomeWorkflow?.sessionId;
                  if (threadId) void openThread(threadId);
                }}
                onApprove={() => {
                  if (outcomeApproval && approvalAuthorityReady) void handleApprovalDecision(outcomeApproval, "approve");
                }}
                onDeny={() => {
                  if (outcomeApproval && approvalAuthorityReady) void handleApprovalDecision(outcomeApproval, "deny");
                }}
                onInspectEvidence={() => {
                  if (latestArtifact) setSelectedInspector({ kind: "artifact", artifact: latestArtifact });
                }}
                onInspectOutcome={() => setQuestPanelOpen(true)}
                onContinue={() => continueWorkflowRun(outcomeWorkflow)}
                onRetry={() => {
                  if (outcomeWorkflow?.retryFromStepDraft) {
                    void queueLiveWorkflowResumePlan(outcomeWorkflow, {
                      action: "retry",
                      stepId: outcomeFailedStep?.id ?? outcomeWorkflow.resumeFromStep,
                      fallbackDraft: outcomeWorkflow.retryFromStepDraft,
                      label: outcomeWorkflow.workflowName,
                    });
                  }
                }}
                onBranch={() => {
                  if (outcomeWorkflow && outcomeCheckpoint) {
                    void queueLiveWorkflowResumePlan(outcomeWorkflow, {
                      action: "branch",
                      stepId: outcomeCheckpoint.stepId,
                      actionHandle: outcomeCheckpoint.actionHandle,
                      fallbackDraft: outcomeCheckpoint.draft,
                      label: outcomeWorkflow.workflowName,
                    });
                  }
                }}
              />
              {activeSection !== "inbox" ? (
                <GuardianInboxPanel
                  key={attentionOwnerKey ?? "unconfirmed"}
                  currentOwnerPrincipalId={attentionOwner?.principalId ?? null}
                  currentRootId={attentionOwner?.sessionId ?? null}
                  active={advancedWorkspaceOpen}
                  pageSize={20}
                  onSelectItem={setSelectedGuardianCandidate}
                  selectedItemId={selectedGuardianCandidate?.id ?? null}
                  onRefreshSelectedItem={refreshSelectedGuardianCandidate}
                  onOpenTask={(taskId) => {
                    setFocusTaskId(taskId);
                    selectCockpitSection("work");
                  }}
                  onInspectArtifact={inspectGuardianInboxArtifact}
                />
              ) : null}
              <div className="cockpit-operator-row">
                <span className="cockpit-key">proof controls</span>
                <span className="cockpit-operator-link">{renderDeepLoadState("benchmark")} · {renderDeepLoadState("m8")}</span>
                <div className="cockpit-operator-actions">
                  {renderDeepLoadButton("benchmark", "guardian proof", () => void loadBenchmarkProof())}
                  {renderDeepLoadButton("m8", "M8 guardian brain", () => void loadM8GuardianBrain())}
                </div>
              </div>
              <div className="cockpit-state-grid">
                <div>
                  <div className="cockpit-key">overall confidence</div>
                  <div className="cockpit-value">
                    {operatorGuardianState?.summary.overall_confidence ?? "pending"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">intent resolution</div>
                  <div className="cockpit-value">
                    {operatorGuardianState
                      ? operatorGuardianState.summary.intent_resolution.replace(/_/g, " ")
                      : "unknown"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">action posture</div>
                  <div className="cockpit-value">
                    {operatorGuardianState
                      ? operatorGuardianState.summary.action_posture.replace(/_/g, " ")
                      : "unknown"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">world confidence</div>
                  <div className="cockpit-value">
                    {operatorGuardianState?.summary.world_model_confidence ?? "unknown"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">user-model confidence</div>
                  <div className="cockpit-value">
                    {operatorGuardianState?.summary.user_model_confidence ?? "unknown"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">user state</div>
                  <div className="cockpit-value">
                    {operatorGuardianState?.observer.user_state ?? observerState?.user_state ?? "unknown"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">interrupt mode</div>
                  <div className="cockpit-value">
                    {operatorGuardianState?.observer.interruption_mode ?? observerState?.interruption_mode ?? "unknown"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">active window</div>
                  <div className="cockpit-value">
                    {operatorGuardianState?.observer.active_window ?? observerState?.active_window ?? "not observed"}
                  </div>
                </div>
                <div>
                  <div className="cockpit-key">work hours</div>
                  <div className="cockpit-value">
                    {(operatorGuardianState?.observer.is_working_hours ?? observerState?.is_working_hours)
                      ? "within window"
                      : "outside window"}
                  </div>
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">current focus</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.summary.current_focus ?? "No guardian focus synthesized yet."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">judgment proof</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.explanation.judgment_proof_lines.length
                    ? operatorGuardianState.explanation.judgment_proof_lines.join(" • ")
                    : "No explicit proof lines surfaced yet."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">M8 guardian brain</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorM8GuardianBrain
                    ? [
                      `${operatorM8GuardianBrain.summary.decision_count} decisions`,
                      `${operatorM8GuardianBrain.summary.capability_choice_count} capability choices`,
                      `${operatorM8GuardianBrain.summary.restraint_count} restraint receipts`,
                      `${operatorM8GuardianBrain.summary.approval_preservation_count} approval-preserving paths`,
                      operatorM8GuardianBrain.summary.receipt_source?.replace(/_/g, " "),
                    ].filter(Boolean).join(" • ")
                    : "M8 guardian-brain receipts pending."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">M8 action split</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorM8GuardianBrain?.decision_receipts.length
                    ? operatorM8GuardianBrain.decision_receipts
                      .map((receipt) => `${receipt.action.replace(/_/g, " ")}: ${receipt.reason.replace(/_/g, " ")}`)
                      .join(" • ")
                    : "No M8 action receipts surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">M8 capability choice</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorM8GuardianBrain?.capability_choices.length
                    ? operatorM8GuardianBrain.capability_choices
                      .slice(0, 4)
                      .map((capability) => [
                        capability.label,
                        capability.lane.replace(/_/g, " "),
                        capability.risk_level.replace(/_/g, " "),
                        capability.requires_approval ? "approval required" : null,
                      ].filter(Boolean).join(" · "))
                      .join(" • ")
                    : "No M8 capability-choice receipts surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">M8 quality scores</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorM8GuardianBrain?.decision_receipts.length
                    ? operatorM8GuardianBrain.decision_receipts
                      .slice(0, 3)
                      .map((receipt) => [
                        receipt.scenario_id.replace(/_/g, " "),
                        receipt.scores.timing ? `timing ${receipt.scores.timing}` : null,
                        receipt.scores.usefulness ? `usefulness ${receipt.scores.usefulness}` : null,
                        receipt.scores.trust_preservation ? `trust ${receipt.scores.trust_preservation}` : null,
                        receipt.scores.recovery ? `recovery ${receipt.scores.recovery}` : null,
                      ].filter(Boolean).join(" · "))
                      .join(" • ")
                    : "No M8 quality-score receipts surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">user-model restraint</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState
                    ? [
                      operatorGuardianState.user_model.restraint_posture.replace(/_/g, " "),
                      operatorGuardianState.user_model.continuity_strategy.replace(/_/g, " "),
                    ].join(" • ")
                    : "User-model restraint unavailable."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">clarification watchpoints</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.user_model.clarification_watchpoints.length
                    ? operatorGuardianState.user_model.clarification_watchpoints.join(" • ")
                    : "No explicit watchpoints surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">restraint reasons</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.explanation.restraint_reasons.length
                    ? operatorGuardianState.explanation.restraint_reasons.join(" • ")
                    : "No explicit restraint reasons surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">user-model evidence</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.user_model.evidence_store.length
                    ? operatorGuardianState.user_model.evidence_store.slice(0, 3).join(" • ")
                    : "No explicit user-model evidence surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">user-model facets</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.user_model.facets.length
                    ? operatorGuardianState.user_model.facets
                      .slice(0, 3)
                      .map((facet) => [
                        facet.label,
                        facet.value,
                        facet.confidence.replace(/_/g, " "),
                        facet.evidence_lines[0] ?? facet.evidence_sources[0] ?? null,
                      ].filter(Boolean).join(" · "))
                      .join(" • ")
                    : "No explicit user-model facets surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">judgment risks</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.explanation.judgment_risks.length
                    ? operatorGuardianState.explanation.judgment_risks.join(" • ")
                    : "No elevated judgment risks."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">next up</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.operator_guidance.next_up.length
                    ? operatorGuardianState.operator_guidance.next_up.join(" • ")
                    : "No immediate next step surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">screen context</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.observer.screen_context ?? observerState?.screen_context ?? "No screen context ingested yet."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">active goals</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.observer.active_goals_summary ?? observerState?.active_goals_summary ?? "Goal summary unavailable."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">learning guidance</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.operator_guidance.learning_guidance ?? "No explicit learning guidance yet."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">user-model benchmark</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {operatorGuardianState?.explanation.user_model_benchmark_diagnostics.length
                    ? operatorGuardianState.explanation.user_model_benchmark_diagnostics.join(" • ")
                    : "No user-model benchmark diagnostics surfaced."}
                </div>
              </div>
              <div className="cockpit-context-block">
                <div className="cockpit-key">upcoming events</div>
                <div className="cockpit-value cockpit-value--multiline">
                  {observerState?.upcoming_events?.length
                    ? observerState.upcoming_events
                      .slice(0, 3)
                      .map((event) => event.summary || "Untitled event")
                      .join(" • ")
                    : "No upcoming events loaded."}
                </div>
              </div>
            </section>
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.timeline && (
          <CockpitWorkspaceWindow
            panelId="operator_timeline_pane"
            title="Activity ledger"
            meta={`${visibleActivityGroups.length} groups · ${activitySummary?.llm_call_count ?? 0} llm`}
            hint={COCKPIT_WINDOW_HINTS.operatorTimeline}
            showHint={cockpitHintsEnabled}
            minWidth={360}
            minHeight={220}
            onClose={() => closeWindowPane("operator_timeline_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded">
              <div className="cockpit-ledger-toolbar">
                <div className="cockpit-ledger-summary">
                  {renderDeepLoadButton("activity", "activity ledger", () => void loadActivityLedger())}
                  <span className="cockpit-ledger-badge">{renderDeepLoadState("activity")}</span>
                  <span className="cockpit-ledger-badge">
                    spend {formatUsd(activitySummary?.llm_cost_usd ?? 0) ?? "$0.0000"}
                  </span>
                  <span className="cockpit-ledger-badge">
                    {activitySummary?.user_triggered_llm_calls ?? 0} user llm
                  </span>
                  <span className="cockpit-ledger-badge">
                    {activitySummary?.autonomous_llm_calls ?? 0} auto llm
                  </span>
                  <span className="cockpit-ledger-badge">
                    {activitySummary?.failure_count ?? 0} failures
                  </span>
                  {activitySummary?.is_partial ? (
                    <span className="cockpit-ledger-badge">
                      partial {activitySummary.partial_sources?.join(", ") || "window"}
                    </span>
                  ) : null}
                </div>
                {activitySpendByCapabilityFamily.length > 0 ? (
                  <div className="cockpit-ledger-summary">
                    {activitySpendByCapabilityFamily.map((bucket) => (
                      <span key={`family:${bucket.key}`} className="cockpit-ledger-badge">
                        {activitySpendBucketLabel(bucket.key)} {formatUsd(bucket.cost_usd) ?? "$0.0000"} · {bucket.calls}x
                      </span>
                    ))}
                  </div>
                ) : null}
                {activitySpendByRuntimePath.length > 0 ? (
                  <div className="cockpit-ledger-summary">
                    {activitySpendByRuntimePath.map((bucket) => (
                      <span key={`runtime:${bucket.key}`} className="cockpit-ledger-badge">
                        {bucket.key} {formatUsd(bucket.cost_usd) ?? "$0.0000"}
                      </span>
                    ))}
                  </div>
                ) : null}
                <div className="cockpit-ledger-filter-row">
                  {ACTIVITY_LEDGER_FILTERS.map((filter) => (
                    <button
                      key={filter}
                      className={`cockpit-ledger-filter ${activityFilter === filter ? "active" : ""}`}
                      onClick={() => setActivityFilter(filter)}
                    >
                      {activityCategoryLabel(filter)}
                    </button>
                  ))}
                </div>
              </div>
              <div className="cockpit-list">
	                {visibleActivityGroups.map((group) => {
	                  const actionTarget = activityGroupActionTarget(group);
	                  const actionTargetWorkflow = workflowRuns.find((item) => item.threadId === actionTarget.thread_id);
	                  return (
                    <div key={group.key} className="cockpit-row cockpit-ledger-group">
                      <button
                        className="cockpit-row-button cockpit-ledger-parent"
                        onClick={() =>
                          setSelectedInspector({
                            kind: "operator",
                            entity: activityInspectorEntity(group.lead),
                          })
                        }
                      >
                        <div className="cockpit-ledger-line cockpit-ledger-line--primary">
                          <span className="cockpit-ledger-icon">{group.icon}</span>
                          <span className="cockpit-role">{group.title}</span>
                          <span className="cockpit-row-age">{formatAge(group.updatedAt)}</span>
                        </div>
                        <div className="cockpit-ledger-line cockpit-ledger-line--summary">{group.summary}</div>
                        {group.detail ? (
                          <div className="cockpit-ledger-line cockpit-ledger-line--summary">{group.detail}</div>
                        ) : null}
                        <div className="cockpit-row-meta">{group.meta}</div>
                      </button>
                      {group.children.length > 0 && (
                        <div className="cockpit-ledger-children">
                          {group.children.map((child) => {
                            const childItem = child.item;
                            return childItem ? (
                              <button
                                key={child.key}
                                className="cockpit-ledger-child"
                                onClick={() =>
                                  setSelectedInspector({
                                    kind: "operator",
                                    entity: activityInspectorEntity(childItem),
                                  })
                                }
                              >
                                <span className="cockpit-ledger-icon">{child.icon}</span>
                                <span className="cockpit-ledger-child-label">{child.label}</span>
                                <span className="cockpit-ledger-child-summary">{child.summary}</span>
                                <span className="cockpit-ledger-child-meta">{child.meta}</span>
                              </button>
                            ) : (
                              <div key={child.key} className="cockpit-ledger-child cockpit-ledger-child--static">
                                <span className="cockpit-ledger-icon">{child.icon}</span>
                                <span className="cockpit-ledger-child-label">{child.label}</span>
                                <span className="cockpit-ledger-child-summary">{child.summary}</span>
                                <span className="cockpit-ledger-child-meta">{child.meta}</span>
                              </div>
                            );
                          })}
                          {group.footer ? (
                            <div className="cockpit-ledger-footer">{group.footer}</div>
                          ) : null}
                        </div>
                      )}
	                      <div className="cockpit-feedback-row">
	                        {actionTarget.continue_message && (
	                          <button
	                            className="cockpit-feedback-button"
	                            onClick={() => {
	                              if (actionTargetWorkflow) {
	                                continueWorkflowRun(actionTargetWorkflow);
	                                return;
	                              }
	                              void queueThreadDraft(actionTarget.continue_message ?? "", actionTarget.thread_id);
	                            }}
	                          >
	                            Continue
	                          </button>
	                        )}
                        {canOpenLedgerThread(actionTarget.thread_id, sessionId, knownSessionIds) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(actionTarget.thread_id)}
                          >
                            Open Thread
                          </button>
                        )}
	                        {actionTarget.replay_draft && actionTarget.replay_allowed !== false && actionTargetWorkflow && (
	                          <button
	                            className="cockpit-feedback-button"
	                            onClick={() => void queueLiveWorkflowResumePlan(actionTargetWorkflow, {
	                              action: "replay",
	                              fallbackDraft: actionTarget.replay_draft,
	                              label: actionTargetWorkflow.workflowName,
	                            })}
	                          >
	                            Replay
                          </button>
                        )}
                        {actionTarget.recommended_actions?.length ? (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void runCapabilityActions(actionTarget.recommended_actions ?? [], actionTarget.title, actionTargetWorkflow)}
                          >
                            Repair
                          </button>
                        ) : null}
                      </div>
                    </div>
                  );
                })}
                {visibleActivityGroups.length === 0 && (
                  <div className="cockpit-empty">No recent activity ledger entries for this filter.</div>
                )}
              </div>
            </section>
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.workBoard && (
          <CockpitWorkspaceWindow
            panelId="work_board_pane"
            title="Tasks"
            meta="your tasks"
            hint={COCKPIT_WINDOW_HINTS.workBoard}
            showHint={cockpitHintsEnabled}
            minWidth={640}
            minHeight={360}
            onClose={() => closeWindowPane("work_board_pane")}
          >
            {workBoardEvidenceStatus && (
              <div className="cockpit-sublist-item" role="status" aria-label={workBoardEvidenceStatus} aria-live="polite">
                {workBoardEvidenceStatus}
              </div>
            )}
            <WorkBoardPanel
              key={attentionOwner ? `${attentionOwner.principalId}:${attentionOwner.sessionId}` : "unconfirmed"}
              continuationOutput={currentHomeInspection?.target.kind === "output" ? currentHomeInspection.target : null}
              attentionContext={attentionNavigation.origin}
              onReturnAttention={() => {
                const section = attentionNavigation.returnContext();
                if (section) selectCockpitSection(section);
              }}
              onOpenAttentionGoal={() => {
                if (!attentionOwner || !attentionNavigation.origin?.goalId) return;
                selectCockpitSection("goals");
                appEventBus.emit("attention:inspect-goal", { ...attentionOwner, goalId: attentionNavigation.origin.goalId });
              }}
              onOpenAttentionThread={() => {
                if (!attentionOwner || !attentionNavigation.origin?.threadId) return;
                const ownerKey = attentionNavigation.origin.ownerKey;
                void openThread(attentionNavigation.origin.threadId).then((opened) => { if (opened && attentionNavigation.isCurrent(ownerKey)) selectCockpitSection("home"); });
              }}
              onOpenAccounting={() => {
                if (attentionOwner) appEventBus.emit("settings:inspect-accounting", attentionOwner);
              }}
              ownerPrincipalId={attentionOwner?.principalId ?? null}
              ownerSessionId={attentionOwner?.sessionId ?? null}
              focusTaskId={focusTaskId}
              discardFocusedTaskId={discardChannelReviewTaskId}
              onFocusTaskHandled={() => setFocusTaskId(null)}
              onSelectedTaskChange={setSelectedProcedureSourceTask}
              onOpenApprovals={() => focusPane("approvals_pane")}
              onOpenInboxCandidate={(item) => {
                setSelectedGuardianCandidate(item);
                selectCockpitSection("inbox");
              }}
              onInspectArtifact={inspectWorkBoardArtifact}
              onInspectPartialArtifact={inspectPartialArtifactReceipt}
              onInspectWorkflowRun={inspectWorkBoardWorkflowRun}
            />
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.workflows && (
          <CockpitWorkspaceWindow
            panelId="workflows_pane"
            title="Workflow timeline"
            meta={`${workflowRunsWithArtifacts.length} recent`}
            hint={COCKPIT_WINDOW_HINTS.workflowTimeline}
            showHint={cockpitHintsEnabled}
            minWidth={380}
            minHeight={220}
            onClose={() => closeWindowPane("workflows_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded">
              <div className="cockpit-operator-row">
                <span className="cockpit-key">workflow run data</span>
                <span className="cockpit-operator-link">{renderDeepLoadState("workflows")}</span>
                <div className="cockpit-operator-actions">
                  {renderDeepLoadButton("workflows", "workflow runs", () => void loadWorkflowRuns())}
                </div>
              </div>
              <div className="cockpit-list">
                {workflowRunsWithArtifacts.map((workflow) => {
                  const approval = approvalForWorkflow(workflow);
                  const recoveryAuthority = workflowRecoveryAuthority(workflow);
                  const linkedInterventions = interventionsForWorkflow(workflow);
                  const failedStep = failedWorkflowStep(workflow);
                  return (
                    <div key={workflow.id} className="cockpit-row">
                      <button
                        className={`cockpit-row-button ${
                          selectedInspector?.kind === "workflow" && selectedInspector.workflow.id === workflow.id
                            ? "active"
                            : ""
                        }`}
                        onClick={() => inspectWorkflowRun(workflow)}
                      >
                        <div className="cockpit-row-header">
                          <span className="cockpit-role">{workflow.workflowName}</span>
                          <span className="cockpit-row-age">{formatAge(workflow.updatedAt)}</span>
                        </div>
                        <div className="cockpit-row-body">{workflow.summary}</div>
                        <div className="cockpit-row-meta">
                          {workflow.status} · {workflow.artifactPaths.length} artifacts ·{" "}
                          {workflow.riskLevel ?? "unknown"} risk ·{" "}
                          {approval ? "approval waiting" : "no approval"} · {linkedInterventions.length} interventions
                          {(workflow.threadLabel ?? (workflow.threadId ? sessionTitleById[workflow.threadId] : null))
                            ? ` · ${workflow.threadLabel ?? sessionTitleById[workflow.threadId ?? ""]}`
                            : ""}
                          {workflow.availability ? ` · ${workflow.availability}` : ""}
                          {workflow.replayAllowed === false ? ` · replay blocked` : ""}
                          {` · supervision ${workflowSupervisionLabel(workflow)}`}
                          {workflowChildRuns(workflow).length > 0 ? ` · ${workflowChildRuns(workflow).length} branches` : ""}
                        </div>
                        {workflow.stepRecords?.length ? (
                          <div className="cockpit-row-meta">
                            {workflow.stepRecords
                              .slice(0, 3)
                              .map((step) => `${step.id} ${step.status}${step.durationMs ? ` · ${step.durationMs}ms` : ""}${step.resultSummary ? ` · ${step.resultSummary}` : ""}${step.errorSummary ? ` · ${step.errorSummary}` : ""}`)
                              .join(" · ")}
                          </div>
                        ) : null}
                        {workflow.timeline?.length ? (
                          <div className="cockpit-row-meta">
                            {workflow.timeline.map((entry) => `${entry.kind.replace(/_/g, " ")}: ${entry.summary}`).join(" · ")}
                          </div>
                        ) : null}
                        {workflowResumeDetails(workflow).length > 0 ? (
                          <div className="cockpit-row-meta">
                            {workflowResumeDetails(workflow).join(" · ")}
                          </div>
                        ) : null}
                        {workflowStepFocusRecords(workflow).length > 0 ? (
                          <div className="cockpit-row-meta">
                            {workflowStepFocusRecords(workflow)
                              .map((step) => `focus ${workflowStepSummary(step)}`)
                              .join(" · ")}
                          </div>
                        ) : null}
                        {workflowSupervisionSummary(workflow).length > 0 ? (
                          <div className="cockpit-row-meta">
                            {workflowSupervisionSummary(workflow).join(" · ")}
                          </div>
                        ) : null}
                        {approval && isLocalHostExecutionApproval(approval) && (
                          <div className="cockpit-row-meta text-amber-200">Host permission · no isolation guarantee · review the exact host scope</div>
                        )}
                        {workflowBranchDebugSummary(workflow).length > 0 ? (
                          <div className="cockpit-row-meta">
                            {workflowBranchDebugSummary(workflow).join(" · ")}
                          </div>
                        ) : null}
                        {workflowHistorySummary(workflow).length > 0 ? (
                          <div className="cockpit-row-meta">
                            {workflowHistorySummary(workflow).join(" · ")}
                          </div>
                        ) : null}
                      </button>
                      <div className="cockpit-feedback-row">
	                        {(approval?.resume_message || workflow.threadContinueMessage) && (
	                          <button
	                            className="cockpit-feedback-button"
	                            onClick={() => continueWorkflowRun(workflow)}
	                          >
	                            Continue
	                          </button>
                        )}
                        {approval && (
                          <>
                            <button
                              className="cockpit-feedback-button"
                              disabled={approvalActionDisabled(approval)}
                              onClick={() => void handleApprovalDecision(approval, "approve")}
                            >
                              {approvalActionLabel(approval)}
                            </button>
                            <button
                              className="cockpit-feedback-button"
                              disabled={approvalActionDisabled(approval)}
                              onClick={() => void handleApprovalDecision(approval, "deny")}
                            >
                              Deny
                            </button>
                          </>
                        )}
                        {(workflow.threadId || workflow.sessionId) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(workflow.threadId ?? workflow.sessionId)}
                          >
                            Open Thread
                          </button>
                        )}
                        {workflow.replayAllowed !== false ? (
                          <>
                            <button
                              className="cockpit-feedback-button"
                              disabled={!recoveryAuthority.allowed}
                              onClick={() => void queueLiveWorkflowResumePlan(workflow, {
                                action: "replay",
                                fallbackDraft: workflow.replayDraft ?? buildWorkflowReplayDraft(workflow),
                                label: workflow.workflowName,
                              })}
                            >
                              Plan rerun
                            </button>
                            {workflow.retryFromStepDraft && (
                              <button
                                className="cockpit-feedback-button"
                                disabled={!recoveryAuthority.allowed}
                                onClick={() => void queueLiveWorkflowResumePlan(workflow, {
                                  action: "retry",
                                  stepId: workflow.resumeFromStep,
                                  fallbackDraft: workflow.retryFromStepDraft ?? buildWorkflowReplayDraft(workflow),
                                  label: workflow.workflowName,
                                })}
                              >
                                Retry step
                              </button>
                            )}
                          </>
                        ) : (
                          <>
                            <span className="cockpit-feedback-status">
                              Replay blocked: {replayBlockCopy(workflow.replayBlockReason)}
                            </span>
                            {workflow.replayRecommendedActions?.length ? (
                              <button
                                className="cockpit-feedback-button"
                                disabled={!recoveryAuthority.allowed}
                                onClick={() => void repairWorkflowReplay(workflow)}
                              >
                                Repair replay
                              </button>
                            ) : null}
                          </>
                        )}
                        {failedStep?.recoveryActions?.length ? (
                          <button
                            className="cockpit-feedback-button"
                            disabled={!recoveryAuthority.allowed}
                            onClick={() => void runCapabilityActions(
                              readActionList(failedStep.recoveryActions),
                              `${workflow.workflowName} ${failedStep.id}`,
                              workflow,
                            )}
                          >
                            Repair step
                          </button>
                        ) : null}
                        {failedStep ? (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => queueWorkflowStepContext(workflow, failedStep)}
                          >
                            Use failure context
                          </button>
                        ) : null}
                        {(workflow.artifacts[0]?.filePath ?? workflow.artifactPaths[0]) ? (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => queueWorkflowOutputContext(workflow)}
                          >
                            Use latest output
                          </button>
                        ) : null}
                        {studioEntryForWorkflowRun(workflow) ? (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => openExtensionStudio(studioEntryForWorkflowRun(workflow))}
                          >
                            Studio
                          </button>
                        ) : null}
                        {workflowLatestBranchRun(workflow) ? (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => inspectWorkflowRun(workflowLatestBranchRun(workflow))}
                          >
                            Open Latest Branch
                          </button>
                        ) : null}
                      </div>
                    </div>
                  );
                })}
                {workflowRunsWithArtifacts.length === 0 && (
                  <div className="cockpit-empty">No recent workflow executions in the current audit window.</div>
                )}
              </div>
            </section>
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.interventions && (
          <CockpitWorkspaceWindow
            panelId="interventions_pane"
            title="Interventions"
            meta={`${recentInterventions.length} recent`}
            hint={COCKPIT_WINDOW_HINTS.interventions}
            showHint={cockpitHintsEnabled}
            minWidth={380}
            minHeight={220}
            onClose={() => closeWindowPane("interventions_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded">
              <div className="cockpit-list">
                {recentInterventions.map((message) => (
                  <div key={message.id} className="cockpit-row">
                    <button
                      className={`cockpit-row-button ${
                        selectedInspector?.kind === "intervention" && selectedInspector.intervention.id === message.id
                          ? "active"
                          : ""
                      }`}
                      onClick={() => setSelectedInspector({ kind: "intervention", intervention: message })}
                    >
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">{message.intervention_type}</span>
                        <span className="cockpit-row-age">{formatAge(message.updated_at)}</span>
                      </div>
                      <div className="cockpit-row-body">{message.content_excerpt}</div>
                      <div className="cockpit-row-meta">
                        {formatContinuityLabel(message.continuity_surface)} · {formatContinuityLabel(message.latest_outcome)}
                        {message.thread_label
                          ? ` · ${message.thread_label}`
                          : message.thread_id
                            ? ` · thread ${message.thread_id.slice(0, 6)}`
                            : ""}
                      </div>
                    </button>
                    {message.id && (
                      <div className="cockpit-feedback-row">
                        {(message.thread_id || message.session_id) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(message.thread_id ?? message.session_id)}
                          >
                            Open Thread
                          </button>
                        )}
                        <button
                          className="cockpit-feedback-button"
                          onClick={() => sendFeedback(message.id, "helpful")}
                        >
                          Helpful
                        </button>
                        <button
                          className="cockpit-feedback-button"
                          onClick={() => sendFeedback(message.id, "not_helpful")}
                        >
                          Not helpful
                        </button>
                        <span className="cockpit-feedback-status">
                          {feedbackState[message.id] ?? message.feedback_type ?? "unrated"}
                        </span>
                      </div>
                    )}
                  </div>
                ))}
                {recentInterventions.length === 0 && (
                  <div className="cockpit-empty">No proactive interventions yet.</div>
                )}
              </div>
            </section>
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.audit && (
          <CockpitWorkspaceWindow
            panelId="audit_pane"
            title="Audit surface"
            meta={`${auditEvents.length} events`}
            hint={COCKPIT_WINDOW_HINTS.audit}
            showHint={cockpitHintsEnabled}
            minWidth={340}
            minHeight={220}
            onClose={() => closeWindowPane("audit_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded">
              <div className="cockpit-list">
                {auditEvents.map((event) => (
                  <button
                    key={event.id}
                    className={`cockpit-row-button ${
                      selectedInspector?.kind === "audit" && selectedInspector.event.id === event.id
                        ? "active"
                        : ""
                    }`}
                    onClick={() => setSelectedInspector({ kind: "audit", event })}
                  >
                    <div className="cockpit-row-header">
                      <span className="cockpit-role">{event.tool_name ?? event.event_type}</span>
                      <span className="cockpit-row-age">{formatAge(event.created_at)}</span>
                    </div>
                    <div className="cockpit-row-body">{event.summary}</div>
                    <div className="cockpit-row-meta">
                      {event.event_type} · {event.risk_level} · {event.policy_mode}
                    </div>
                  </button>
                ))}
                {auditEvents.length === 0 && (
                  <div className="cockpit-empty">No audit events available.</div>
                )}
              </div>
            </section>
          </CockpitWorkspaceWindow>
        )}

        {visibleSections.trace && (
          <CockpitWorkspaceWindow
            panelId="trace_pane"
            title="Live trace"
            meta={isAgentBusy ? "agent active" : "idle"}
            hint={COCKPIT_WINDOW_HINTS.trace}
            showHint={cockpitHintsEnabled}
            minWidth={320}
            minHeight={180}
            onClose={() => closeWindowPane("trace_pane")}
          >
            <section className="cockpit-panel cockpit-panel--embedded">
              <div className="cockpit-list">
                {recentTrace.map((message) => (
                  <button
                    key={message.id}
                    className={`cockpit-row-button ${
                      selectedInspector?.kind === "trace" && selectedInspector.message.id === message.id
                        ? "active"
                        : ""
                    }`}
                    onClick={() => setSelectedInspector({ kind: "trace", message })}
                  >
                    <div className="cockpit-row-header">
                      <span className="cockpit-role">{labelForRole(message)}</span>
                      <span className="cockpit-row-age">{formatAge(message.timestamp)}</span>
                    </div>
                    <div className="cockpit-row-body">{message.content}</div>
                  </button>
                ))}
                {recentTrace.length === 0 && (
                  <div className="cockpit-empty">No live tool or error trace yet.</div>
                )}
              </div>
            </section>
          </CockpitWorkspaceWindow>
        )}

        {/* Connections opens on what's connected (#1368 slice 7); the rest is folded below it. */}
        {/* Not shown when signed out (the account endpoints would only answer 401). While the
            sign-in check runs, its place is held and nothing is read; a degraded check (5xx,
            network, timeout) still shows the list. */}
        {connectionsDocked && operatorAuth.status !== "unauthorized" && (
          <ConnectionsOverview
            waiting={operatorAuth.status === "loading"}
            desktop={connectionsDesktop}
            onRefresh={() => void loadPresenceContinuity(isConnectionsCurrent)}
          />
        )}

        {visibleSections.inspector && !connectionsDocked && renderInspectorWindow()}

        {activeSection === "connections" && operatorAuth.status === "authenticated" && foldInConnections(
          "Permissions: what Seraph is allowed to do",
          <EffectiveGrantsPanel key={operatorAuth.sessionId ?? "none"} sessionId={operatorAuth.sessionId} />,
        )}

        {visibleSections.conversation && (
          <>
            {(advancedWorkspaceOpen ? paneVisibility.presence_pane : activeSection === "connections") && foldInConnections(
              "Seraph's presence",
              <CockpitWorkspaceWindow
                panelId="presence_pane"
                title="Seraph presence"
                meta={effectiveConnectionStatus === "connected" ? "live link" : "direct fallback"}
                hint={COCKPIT_WINDOW_HINTS.presence}
                showHint={false}
                minWidth={368}
                minHeight={256}
                onClose={() => closeWindowPane("presence_pane")}
              >
                {({ isFront }) => <SeraphPresencePane snapshot={seraphPresenceSnapshot} isSelected={isFront} />}
              </CockpitWorkspaceWindow>,
            )}

            {advancedWorkspaceOpen && paneVisibility.conversation_pane && (
              <CockpitWorkspaceWindow
                panelId="conversation_pane"
                title="Conversation"
                meta={conversationWindowMeta(activeSession)}
                hint={COCKPIT_WINDOW_HINTS.conversation}
                showHint={cockpitHintsEnabled}
                minWidth={360}
                minHeight={260}
                onClose={() => closeWindowPane("conversation_pane")}
              >
              <section className="cockpit-panel cockpit-panel--embedded cockpit-chat-panel">
                <div className="cockpit-feed">
                  {recentConversation.map((message) => (
                    <CockpitPaneMessage key={message.id} message={message} label={labelForRole(message)} age={formatAge(message.timestamp)} />
                  ))}
                  {isAgentBusy && (
                    <div className="cockpit-message cockpit-message--pending" aria-live="polite">
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">status</span>
                        <span className="cockpit-row-age">working</span>
                      </div>
                      <div className="cockpit-message-body cockpit-pending-copy">
                        Seraph is responding
                        <span className="cockpit-thinking-inline" aria-hidden="true">
                          <span className="thinking-dot">.</span>
                          <span className="thinking-dot">.</span>
                          <span className="thinking-dot">.</span>
                        </span>
                      </div>
                    </div>
                  )}
                  {recentConversation.length === 0 && (
                    <div className="cockpit-empty">
                      Fresh thread. Send a message below to start a new saved session.
                    </div>
                  )}
                </div>
              </section>
              </CockpitWorkspaceWindow>
            )}

            {(advancedWorkspaceOpen ? paneVisibility.desktop_shell_pane : activeSection === "connections") && foldInConnections(
              "Desktop app and Telegram capture",
              <CockpitWorkspaceWindow
                panelId="desktop_shell_pane"
                title="Desktop shell"
                meta={desktopShellMeta}
                hint={COCKPIT_WINDOW_HINTS.desktopShell}
                showHint={cockpitHintsEnabled}
                minWidth={340}
                minHeight={220}
                onClose={() => closeWindowPane("desktop_shell_pane")}
              >
              <section className="cockpit-panel cockpit-panel--embedded">
                <div className="cockpit-sublist">
                  <TelegramCaptureControl ownerPrincipalId={operatorAuth.principalId} ownerSessionId={operatorAuth.sessionId} goals={activeGoalsForCockpit} />
                  <div className="cockpit-operator-row">
                    <span className="cockpit-key">continuity details</span>
                    <span className="cockpit-operator-link">{renderDeepLoadState("presence")}</span>
                    <div className="cockpit-operator-actions">
                      {renderDeepLoadButton("presence", "presence continuity", () => void loadPresenceContinuity())}
                    </div>
                  </div>
                  <div className="cockpit-sublist-item">
                    {desktopContinuitySummary}
                  </div>
                  {continuitySummary && (
                    <>
                      <div className="cockpit-sublist-item">
                        continuity {formatContinuityLabel(continuitySummary.continuity_health)} · threads {continuitySummary.actionable_thread_count} · ambient {continuitySummary.ambient_item_count}
                      </div>
                      <div className="cockpit-sublist-item">
                        alerts {continuitySummary.pending_notification_count} · queued {continuitySummary.queued_insight_count} · degraded routes {continuitySummary.degraded_route_count}
                        {continuitySummary.degraded_source_adapter_count ? ` · adapters ${continuitySummary.degraded_source_adapter_count} degraded` : ""}
                        {continuitySummary.attention_presence_surface_count ? ` · presence ${continuitySummary.attention_presence_surface_count} attention` : ""}
                        {continuitySummary.attention_family_count ? ` · imported ${continuitySummary.attention_family_count} attention` : ""}
                        {continuitySummary.recommended_focus ? ` · focus ${continuitySummary.recommended_focus}` : ""}
                      </div>
                    </>
                  )}
                  {continuitySourceAdapters?.summary && (
                    <div className="cockpit-sublist-item">
                      typed adapters {continuitySourceAdapters.summary.ready_adapter_count}/{continuitySourceAdapters.summary.adapter_count} ready
                      {continuitySourceAdapters.summary.authenticated_adapter_count
                        ? ` · authenticated ${continuitySourceAdapters.summary.authenticated_ready_adapter_count}/${continuitySourceAdapters.summary.authenticated_adapter_count}`
                        : ""}
                    </div>
                  )}
                  {continuityImportedReach?.summary && (
                    <div className="cockpit-sublist-item">
                      imported reach {continuityImportedReach.summary.active_family_count}/{continuityImportedReach.summary.family_count} active
                      {continuityImportedReach.summary.attention_family_count
                        ? ` · ${continuityImportedReach.summary.attention_family_count} attention`
                        : ""}
                    </div>
                  )}
                  {continuityPresenceSurfaces?.summary && (
                    <div className="cockpit-sublist-item">
                      presence {continuityPresenceSurfaces.summary.ready_surface_count}/{continuityPresenceSurfaces.summary.surface_count} ready
                      {continuityPresenceSurfaces.summary.attention_surface_count
                        ? ` · ${continuityPresenceSurfaces.summary.attention_surface_count} attention`
                        : ""}
                      {continuityPresenceSurfaces.summary.paired_surface_count
                        ? ` · ${continuityPresenceSurfaces.summary.paired_surface_count} paired`
                        : ""}
                      {continuityPresenceSurfaces.summary.unpaired_surface_count
                        ? ` · ${continuityPresenceSurfaces.summary.unpaired_surface_count} unpaired`
                        : ""}
                      {continuityPresenceSurfaces.summary.revoked_surface_count
                        ? ` · ${continuityPresenceSurfaces.summary.revoked_surface_count} revoked`
                        : ""}
                      {continuityPresenceSurfaces.summary.blocked_device_surface_count
                        ? ` · ${continuityPresenceSurfaces.summary.blocked_device_surface_count} blocked reach`
                        : ""}
                    </div>
                  )}
                  {continuityPresenceSurfaces?.surfaces.slice(0, 2).map((surface) => (
                    <div key={surface.id} className="cockpit-sublist-item">
                      {surface.label}: {formatContinuityLabel(surface.status)}
                      {surface.package_label ? ` · ${surface.package_label}` : ""}
                      {continuityBoundaryParts(surface).length ? ` · ${continuityBoundaryParts(surface).join(" · ")}` : ""}
                      {surface.last_seen_at ? ` · last seen ${surface.last_seen_at}` : ""}
                      {surface.spool_count ? ` · spool ${surface.spool_count}` : ""}
                      {surface.recovery_state ? ` · recovery ${formatContinuityLabel(surface.recovery_state)}` : ""}
                      {surface.repair_hint ? ` · ${surface.repair_hint}` : surface.follow_up_hint ? ` · ${surface.follow_up_hint}` : ""}
                    </div>
                  ))}
                  {desktopRouteStatuses.map((route) => (
                    <div key={route.route} className="cockpit-sublist-item">
                      {route.label}: {formatContinuityLabel(route.status)}
                      {route.selected_transport ? ` via ${formatContinuityLabel(route.selected_transport)}` : ""}
                      {route.repair_hint ? ` · ${route.repair_hint}` : ""}
                    </div>
                  ))}
                </div>
                <div className="cockpit-list">
                  {continuityRecoveryActions.slice(0, 8).map((action) => (
                    <div key={action.id} className="cockpit-row">
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">{action.label}</span>
                        <span className="cockpit-row-age">{formatContinuityLabel(action.status)}</span>
                      </div>
                      <div className="cockpit-row-body">{action.detail}</div>
                      <div className="cockpit-row-meta">
                        {formatContinuityLabel(action.surface)}
                        {continuityBoundaryParts(action).length ? ` · ${continuityBoundaryParts(action).join(" · ")}` : ""}
                        {action.repair_hint ? ` · ${action.repair_hint}` : ""}
                      </div>
                      <div className="cockpit-feedback-row">
                        {action.continue_message && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void queueThreadDraft(action.continue_message ?? action.detail, action.thread_id ?? undefined)}
                          >
                            Continue
                          </button>
                        )}
                        {action.open_thread_available && action.thread_id && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(action.thread_id)}
                          >
                            Open Thread
                          </button>
                        )}
                        {action.kind === "reach_repair" && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => queueComposerDraft(`Review ${action.label.toLowerCase()}: ${action.detail}${action.repair_hint ? ` Repair hint: ${action.repair_hint}` : ""}`)}
                          >
                            Draft repair
                          </button>
                        )}
                        {(action.kind === "source_adapter_repair" || action.kind === "imported_reach_attention" || action.kind === "presence_repair") && (
                          <>
                            <button
                              className="cockpit-feedback-button"
                              onClick={() => queueComposerDraft(`Review ${action.label.toLowerCase()}: ${action.detail}${action.repair_hint ? ` Repair hint: ${action.repair_hint}` : ""}`)}
                            >
                              Draft repair
                            </button>
                            <button
                              className="cockpit-feedback-button"
                              onClick={() => focusPane("operator_surface_pane")}
                            >
                              Operator
                            </button>
                          </>
                        )}
                        {action.kind === "presence_follow_up" && (
                          <>
                            {isPresenceReachBlocked(action) ? (
                              <span className="cockpit-feedback-status">follow-up blocked</span>
                            ) : (
                              <button
                                className="cockpit-feedback-button"
                                onClick={() => queueComposerDraft(action.continue_message ?? `Plan follow-up for ${action.label.toLowerCase()}: ${action.detail}`)}
                              >
                                Draft follow-up
                              </button>
                            )}
                            <button
                              className="cockpit-feedback-button"
                              onClick={() => focusPane("operator_surface_pane")}
                            >
                              Operator
                            </button>
                          </>
                        )}
                      </div>
                    </div>
                  ))}
                  {continuityThreads.slice(0, 3).map((thread) => (
                    <div key={thread.id} className="cockpit-row">
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">{thread.thread_label ?? (thread.thread_id ? `thread ${thread.thread_id.slice(0, 6)}` : "ambient follow-up")}</span>
                        <span className="cockpit-row-age">{thread.latest_updated_at ? formatAge(thread.latest_updated_at) : formatContinuityLabel(thread.primary_surface)}</span>
                      </div>
                      <div className="cockpit-row-body">{thread.summary}</div>
                      <div className="cockpit-row-meta">
                        {thread.surfaces.map((surface) => formatContinuityLabel(surface)).join(" · ")}
                        {thread.continuation_mode ? ` · ${formatContinuityLabel(thread.continuation_mode)}` : ""}
                      </div>
                      <div className="cockpit-feedback-row">
                        {thread.continue_message && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void queueThreadDraft(thread.continue_message ?? thread.summary, thread.thread_id ?? undefined)}
                          >
                            Continue
                          </button>
                        )}
                        {thread.open_thread_available && thread.thread_id && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(thread.thread_id)}
                          >
                            Open Thread
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                  {desktopNotifications.slice(0, 3).map((notification) => (
                    <div key={notification.id} className="cockpit-row">
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">{notification.title}</span>
                        <span className="cockpit-row-age">{formatAge(notification.created_at)}</span>
                      </div>
                      <div className="cockpit-row-body">{notification.body}</div>
                      <div className="cockpit-row-meta">
                        {notification.surface ?? "notification"}
                        {notification.continuation_mode ? ` · ${notification.continuation_mode.replace(/_/g, " ")}` : ""}
                        {(notification.thread_label ?? (notification.thread_id ? sessionTitleById[notification.thread_id] : null))
                          ? ` · ${notification.thread_label ?? sessionTitleById[notification.thread_id ?? ""]}`
                          : notification.thread_id
                            ? ` · thread ${notification.thread_id.slice(0, 6)}`
                            : ""}
                      </div>
                      <div className="cockpit-feedback-row">
                        <button
                          className="cockpit-feedback-button"
                          onClick={() =>
                            void queueThreadDraft(
                              notification.resume_message
                                || `Follow up on this desktop alert: ${notification.body}`,
                              notification.thread_id ?? notification.session_id,
                            )
                          }
                        >
                          Continue
                        </button>
                        {(notification.thread_id || notification.session_id) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(notification.thread_id ?? notification.session_id)}
                          >
                            Open Thread
                          </button>
                        )}
                        <button
                          className="cockpit-feedback-button"
                          onClick={() => void dismissDesktopNotification(notification.id)}
                        >
                          Dismiss
                        </button>
                      </div>
                    </div>
                  ))}
                  {desktopNotifications.length > 1 && (
                    <button className="cockpit-feedback-button" onClick={() => void dismissAllDesktopNotifications()}>
                      Dismiss All Alerts
                    </button>
                  )}
                  {queuedInsights.slice(0, 2).map((item) => (
                    <div key={item.id} className="cockpit-row">
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">{item.intervention_type}</span>
                        <span className="cockpit-row-age">{formatAge(item.created_at)}</span>
                      </div>
                      <div className="cockpit-row-body">{item.content_excerpt}</div>
                      <div className="cockpit-row-meta">
                        {item.continuation_mode ? `${formatContinuityLabel(item.continuation_mode)} · ` : ""}
                        {item.thread_label
                          ?? (item.thread_id ? sessionTitleById[item.thread_id] ?? `thread ${item.thread_id.slice(0, 6)}` : "ambient queue")}
                      </div>
                      <div className="cockpit-feedback-row">
                        <button
                          className="cockpit-feedback-button"
                          onClick={() =>
                            void queueThreadDraft(
                              item.resume_message ?? `Follow up on this deferred guardian item: ${item.content_excerpt}`,
                              item.thread_id ?? item.session_id,
                            )
                          }
                        >
                          Draft Follow-up
                        </button>
                        {(item.thread_id || item.session_id) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(item.thread_id ?? item.session_id)}
                          >
                            Open Thread
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                  {recentInterventions.slice(0, 2).map((item) => (
                    <div key={`desktop-${item.id}`} className="cockpit-row">
                      <div className="cockpit-row-header">
                        <span className="cockpit-role">{item.intervention_type}</span>
                        <span className="cockpit-row-age">{formatAge(item.updated_at)}</span>
                      </div>
                      <div className="cockpit-row-body">{item.content_excerpt}</div>
                      <div className="cockpit-row-meta">
                        {formatContinuityLabel(item.continuity_surface)} · {formatContinuityLabel(item.latest_outcome)}
                        {item.continuation_mode ? ` · ${formatContinuityLabel(item.continuation_mode)}` : ""}
                      </div>
                      <div className="cockpit-feedback-row">
                        <button
                          className="cockpit-feedback-button"
                          onClick={() =>
                            void queueThreadDraft(
                              item.resume_message ?? `Continue from this guardian intervention: ${item.content_excerpt}`,
                              item.thread_id ?? item.session_id,
                            )
                          }
                        >
                          Continue
                        </button>
                        {(item.thread_id || item.session_id) && (
                          <button
                            className="cockpit-feedback-button"
                            onClick={() => void openThread(item.thread_id ?? item.session_id)}
                          >
                            Open Thread
                          </button>
                        )}
                        <button
                          className="cockpit-feedback-button"
                          onClick={() => sendFeedback(item.id, "helpful")}
                        >
                          Helpful
                        </button>
                      </div>
                    </div>
                  ))}
                  {presenceMetadataUnavailable && (
                    <div className="cockpit-empty">Desktop continuity items unknown. Load presence continuity to confirm.</div>
                  )}
                  {!presenceMetadataUnavailable && desktopNotifications.length === 0 && queuedInsights.length === 0 && recentInterventions.length === 0 && (
                    <div className="cockpit-empty">
                      {presenceMetadataStale ? "No desktop continuity items in the last confirmed snapshot." : "No desktop continuity items yet."}
                    </div>
                  )}
                </div>
              </section>
              </CockpitWorkspaceWindow>,
            )}

            {/* Nothing in docked Connections selects an item, so this only shows what was selected
                elsewhere; it stays a closed fold. The window inside keeps its "Selected item" title. */}
            {connectionsDocked && visibleSections.inspector && foldInConnections(
              "Last item you selected elsewhere",
              renderInspectorWindow(),
            )}

            {(advancedWorkspaceOpen ? paneVisibility.operator_surface_pane : activeSection === "library" && libraryCapabilitiesOpen) && (
              <CockpitWorkspaceWindow
                panelId="operator_surface_pane"
                title="Operator terminal"
                meta={`tool ${toolPolicyMode} · mcp ${mcpPolicyMode}`}
                hint={COCKPIT_WINDOW_HINTS.operatorTerminal}
                showHint={cockpitHintsEnabled}
                minWidth={360}
                minHeight={260}
                onClose={() => closeWindowPane("operator_surface_pane")}
              >
                <OperatorSurfacePane
                  surfaceState={operatorSurfaceState}
                  actions={operatorSurfaceActions}
                  approvalActionDisabled={operatorSurfaceApprovalActionDisabled}
                  failedWorkflowStep={operatorSurfaceFailedWorkflowStep}
                  renderDeepLoadButton={operatorSurfaceRenderDeepLoadButton}
                  renderDeepLoadState={operatorSurfaceRenderDeepLoadState}
                  workflowBestContinuationRun={operatorSurfaceWorkflowBestContinuationRun}
                  workflowCanContinue={operatorSurfaceWorkflowCanContinue}
                  workflowLatestBranchRun={operatorSurfaceWorkflowLatestBranchRun}
                  workflowLatestFailureContext={operatorSurfaceWorkflowLatestFailureContext}
                  workflowPrimaryOutputPath={operatorSurfaceWorkflowPrimaryOutputPath}
                  activitySummary={activitySummary}
                  approvalMode={approvalMode}
                  artifacts={artifacts}
                  auditEvents={auditEvents}
                  browserJournal={browserJournal}
                  browserProviders={browserProviders}
                  browserSessions={browserSessions}
                  capabilityPackReadback={capabilityPackReadback}
                  capabilityPackReadbackError={capabilityPackReadbackError}
                  capabilityRecommendations={capabilityRecommendations}
                  catalogItems={catalogItems}
                  continuityPresenceSurfaces={continuityPresenceSurfaces}
                  doctorPlans={doctorPlans}
                  extensionPackages={extensionPackages}
                  guardianMemoryLiveControl={guardianMemoryLiveControl}
                  knownSessionIds={knownSessionIds}
                  m7PrimaryWorkflow={m7PrimaryWorkflow}
                  marketplaceFlows={marketplaceFlows}
                  mcpPolicyMode={mcpPolicyMode}
                  mcpServers={mcpServers}
                  operatorBenchmarkProof={operatorBenchmarkProof}
                  operatorEvidenceEntries={operatorEvidenceEntries}
                  operatorMacros={operatorMacros}
                  operatorRunbooks={operatorRunbooks}
                  operatorStatus={operatorStatus}
                  operatorTriageEntries={operatorTriageEntries}
                  operatorWorkflowEntries={operatorWorkflowEntries}
                  pendingApprovals={pendingApprovals}
                  primaryApprovalTriageEntry={primaryApprovalTriageEntry}
                  primaryEvidenceEntry={primaryEvidenceEntry}
                  primaryWorkflowTriageEntry={primaryWorkflowTriageEntry}
                  runtimeReceipt={runtimeReceipt}
                  savedRunbooks={savedRunbooks}
                  setOperatorStatus={setOperatorStatus}
                  setPaletteOpen={setPaletteOpen}
                  setRuntimeReceipt={setRuntimeReceipt}
                  setSavedRunbooks={setSavedRunbooks}
                  setSelectedInspector={setSelectedInspector}
                  setStudioOpen={setStudioOpen}
                  setStudioSelectedId={setStudioSelectedId}
                  skills={skills}
                  starterPacks={starterPacks}
                  studioEntries={studioEntries}
                  toolPolicyMode={toolPolicyMode}
                  tools={tools}
                  workflowRunByIdentity={workflowRunByIdentity}
                  workflowRunsWithArtifacts={workflowRunsWithArtifacts}
                  workflows={workflows}
                />
              </CockpitWorkspaceWindow>
            )}
          </>
        )}
      </div>
      </WorkspaceDockedContext.Provider>
      ) : null}
        </main>
        <CockpitConversationDock
          open={chatDockOpen}
          onToggle={() => setChatDockOpen(!chatDockOpen)}
          sessionTitle={activeSession?.title ?? "New chat"}
          sessions={sessions}
          currentSessionId={sessionId}
          onSwitchSession={(id) => {
            clearSessionContinuity(id);
            switchSession(id, "live");
          }}
          onNewSession={() => newSession()}
          messages={conversationMessages}
          isAgentBusy={isAgentBusy}
          activity={seraphActivity}
          roleLabel={labelForRole}
          ageLabel={formatAge}
          onOpenApprovals={openApprovalsPane}
          onboarding={onboardingCompleted === false && onSkipOnboarding && !onboardingNoticeDismissed ? (
            <div className="cockpit-dock-banner" role="group" aria-label="Onboarding actions">
              <span className="cockpit-dock-banner-text">Seraph is asking a few questions to get to know you.</span>
              <Button size="compact" onClick={() => void handleSkipOnboarding()}>
                Skip onboarding
              </Button>
              <Button
                variant="quiet"
                size="compact"
                iconOnly
                className="cockpit-dock-banner-dismiss"
                aria-label="Dismiss onboarding notice"
                title="Hide this notice. Skip onboarding stays in the More menu."
                onClick={() => setOnboardingNoticeDismissed(true)}
              >
                ×
              </Button>
              {onboardingActionStatus && <span className="cockpit-onboarding-status" role="status">{onboardingActionStatus}</span>}
            </div>
          ) : onboardingActionStatus ? (
            <div className="cockpit-dock-banner" role="status">{onboardingActionStatus}</div>
          ) : null}
          composerValue={composer}
          onComposerChange={setComposer}
          onSubmit={handleSubmit}
          inputRef={inputRef}
          placeholder={
            effectiveConnectionStatus === "connected"
              ? "Message Seraph…"
              : "Live link offline: messages use the direct chat fallback."
          }
          submitDisabled={submitDisabled}
        />
      </div>

      {studioOpen && (
        <div className="cockpit-overlay-backdrop" onClick={() => setStudioOpen(false)}>
          <section
            className="cockpit-palette cockpit-studio"
            onClick={(event) => event.stopPropagation()}
            aria-label="Extension studio"
          >
            <div className="cockpit-window-header">
              <div className="cockpit-window-header-main">
                <div className="cockpit-window-title">Extension studio</div>
                <div className="cockpit-window-meta">
                  validate, repair, and author extension packages, workflows, skills, and MCP config from one workspace
                </div>
              </div>
              <div className="cockpit-window-controls">
                <div className="cockpit-window-meta">
                  {selectedStudioEntry
                    ? `${selectedStudioEntry.entityType.replace(/_/g, " ")} · ${selectedStudioEntry.availability}`
                    : "package lifecycle · install / validate"}
                </div>
                <button
                  type="button"
                  className="cockpit-window-control cockpit-window-control--close"
                  title="Close extension studio"
                  aria-label="Close extension studio"
                  onClick={() => setStudioOpen(false)}
                >
                  x
                </button>
              </div>
            </div>
            <div className="cockpit-studio-shell">
              <aside className="cockpit-studio-sidebar">
                <div className="cockpit-operator-row">
                  <span className="cockpit-key">extensions</span>
                  <span className="cockpit-operator-link">{studioEntries.length} loaded</span>
                </div>
                <div className="cockpit-studio-sidebar-group">
                  <div className="cockpit-operator-row">
                    <span className="cockpit-key">new skill pack</span>
                    <span className="cockpit-row-age">workspace scaffold</span>
                  </div>
                  <input
                    className="cockpit-input"
                    aria-label="New extension package name"
                    value={studioScaffoldName}
                    onChange={(event) => setStudioScaffoldName(event.target.value)}
                    placeholder="research-pack"
                  />
                  <input
                    className="cockpit-input"
                    aria-label="New extension display name"
                    value={studioScaffoldDisplayName}
                    onChange={(event) => setStudioScaffoldDisplayName(event.target.value)}
                    placeholder="Research Pack"
                  />
                  <div className="cockpit-feedback-row">
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void scaffoldStudioSkillPack()}
                      disabled={
                        !studioScaffoldName.trim()
                        || studioBusy === "extension-scaffold"
                        || studioBusy === "extension-install"
                        || studioBusy === "extension-validate"
                        || studioBusy === "extension-update"
                      }
                    >
                      Scaffold skill pack
                    </button>
                  </div>
                </div>
                <div className="cockpit-studio-sidebar-group">
                  <div className="cockpit-operator-row">
                    <span className="cockpit-key">package path</span>
                    <span className="cockpit-row-age">install / validate</span>
                  </div>
                  <input
                    className="cockpit-input"
                    aria-label="Extension package path"
                    value={studioExtensionPath}
                    onChange={(event) => {
                      setStudioExtensionPath(event.target.value);
                      setStudioPackagePreview(null);
                      setStudioPackageStatus(null);
                    }}
                    placeholder="/path/to/extension-pack"
                  />
                  <div className="cockpit-feedback-row">
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void validateStudioExtensionPath()}
                      disabled={
                        studioBusy === "extension-validate"
                        || studioBusy === "extension-install"
                        || studioBusy === "extension-update"
                      }
                    >
                      Validate path
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void (
                        studioPackageAction.key === "update"
                          ? updateStudioExtensionPath()
                          : installStudioExtensionPath()
                      )}
                      disabled={
                        studioPackageAction.disabled
                        || studioBusy === "extension-install"
                        || studioBusy === "extension-validate"
                        || studioBusy === "extension-update"
                      }
                    >
                      {studioPackageAction.label}
                    </button>
                  </div>
                  {studioPackageStatus ? (
                    <div className="cockpit-sublist-item">{studioPackageStatus}</div>
                  ) : null}
                  {studioPackagePreview ? (
                    <>
                      <div className="cockpit-sublist-item">
                        {formatLifecyclePlanSummary(studioPackagePreview)
                          ?? `${studioPackagePreview.display_name} · ${studioPackagePreview.version ?? "unknown version"}`}
                      </div>
                      {formatExtensionCompatibilityLabel(studioPackagePreview.compatibility) ? (
                        <div className="cockpit-sublist-item">
                          {formatExtensionCompatibilityLabel(studioPackagePreview.compatibility)}
                        </div>
                      ) : null}
                      {formatExtensionDiagnosticsSummary(studioPackagePreview.diagnostics_summary) ? (
                        <div className="cockpit-sublist-item">
                          {formatExtensionDiagnosticsSummary(studioPackagePreview.diagnostics_summary)}
                        </div>
                      ) : null}
                    </>
                  ) : null}
                </div>
                {studioSidebarSections.packages.map((group) => (
                  <div key={group.extension.id} className="cockpit-studio-sidebar-group">
                    <div className="cockpit-operator-row">
                      <span className="cockpit-key">{group.extension.display_name}</span>
                      <span className="cockpit-row-age">{group.extension.location}</span>
                    </div>
                    <div className="cockpit-list cockpit-list--palette">
                      {group.entries.map((entry) => (
                        <button
                          key={entry.id}
                          type="button"
                          className={`cockpit-sublist-button ${selectedStudioEntry?.id === entry.id ? "active" : ""}`}
                          onClick={() => setStudioSelectedId(entry.id)}
                        >
                          <span>{entry.entityType === "extension_manifest" ? "manifest.yaml" : entry.name}</span>
                          <span className="cockpit-row-age">
                            {entry.entityType === "workflow_definition"
                              ? "workflow"
                              : entry.entityType === "extension_manifest"
                                ? "manifest"
                                : entry.entityType}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                ))}
                {studioSidebarSections.standalone.length ? (
                  <div className="cockpit-studio-sidebar-group">
                    <div className="cockpit-operator-row">
                      <span className="cockpit-key">standalone</span>
                      <span className="cockpit-row-age">{studioSidebarSections.standalone.length}</span>
                    </div>
                    <div className="cockpit-list cockpit-list--palette">
                      {studioSidebarSections.standalone.map((entry) => (
                        <button
                          key={entry.id}
                          type="button"
                          className={`cockpit-sublist-button ${selectedStudioEntry?.id === entry.id ? "active" : ""}`}
                          onClick={() => setStudioSelectedId(entry.id)}
                        >
                          <span>{entry.name}</span>
                          <span className="cockpit-row-age">{entry.entityType === "workflow_definition" ? "workflow" : entry.entityType}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}
              </aside>
              <div className="cockpit-studio-main">
                {selectedStudioEntry ? (
                <div className="cockpit-inspector">
                  <div className="cockpit-inspector-title">{selectedStudioEntry.name}</div>
                  <div className="cockpit-inspector-meta">{selectedStudioEntry.meta}</div>
                  <div className="cockpit-inspector-body">{selectedStudioEntry.summary}</div>
                  <div className="cockpit-chip-row">
                    <span className="cockpit-chip">{selectedStudioEntry.availability}</span>
                    {selectedStudioEntry.packageDisplayName ? (
                      <span className="cockpit-chip">
                        {selectedStudioEntry.packageDisplayName}
                        {selectedStudioEntry.packageVersion ? ` · ${selectedStudioEntry.packageVersion}` : ""}
                      </span>
                    ) : null}
                    {selectedStudioEntry.packageLocation ? (
                      <span className="cockpit-chip">
                        {selectedStudioEntry.packageLocation}
                        {selectedStudioEntry.packageTrust ? ` · ${selectedStudioEntry.packageTrust}` : ""}
                      </span>
                    ) : null}
                    {typeof selectedStudioEntry.entity.details.file_path === "string" && selectedStudioEntry.entity.details.file_path
                      ? <span className="cockpit-chip">{String(selectedStudioEntry.entity.details.file_path)}</span>
                      : null}
                    {typeof selectedStudioEntry.entity.details.url === "string" && selectedStudioEntry.entity.details.url
                      ? <span className="cockpit-chip">{String(selectedStudioEntry.entity.details.url)}</span>
                      : null}
                  </div>
                  <div className="cockpit-feedback-row">
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void refreshStudioValidation()}
                      disabled={studioBusy === "validation" || selectedStudioEntry.validationSupported === false}
                    >
                      {selectedStudioEntry.entityType === "mcp"
                        ? "Validate config"
                        : selectedStudioEntry.entityType === "extension_manifest"
                          ? "Validate manifest"
                          : "Refresh validation"}
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => void saveStudioDraft()}
                      disabled={studioBusy === "save" || selectedStudioEntry.saveSupported === false}
                    >
                      {selectedStudioEntry.entityType === "mcp"
                        ? "Save config"
                        : selectedStudioEntry.entityType === "extension_manifest"
                          ? "Save manifest"
                          : "Save draft"}
                    </button>
                    {selectedStudioEntry.entityType !== "mcp" && selectedStudioEntry.entityType !== "extension_manifest" ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => queueComposerDraft(studioDraft)}
                      >
                        Queue authoring draft
                      </button>
                    ) : null}
                    {studioRecommendedActions.length ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void runCapabilityActions(studioRecommendedActions, selectedStudioEntry.name)}
                      >
                        Run repairs
                      </button>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionToggleAction ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void setSelectedExtensionEnabled(selectedExtensionToggleAction.nextEnabled)}
                        disabled={studioBusy === "extension-enable" || studioBusy === "extension-disable"}
                      >
                        {selectedExtensionToggleAction.label}
                      </button>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.metadata_supported ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void saveSelectedExtensionMetadata()}
                        disabled={studioBusy === "extension-configure"}
                      >
                        Save metadata
                      </button>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.removable ? (
                      <button
                        className="cockpit-feedback-button"
                        onClick={() => void removeSelectedExtension()}
                        disabled={studioBusy === "extension-remove"}
                      >
                        Remove package
                      </button>
                    ) : null}
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => setStudioOpen(false)}
                    >
                      Close
                    </button>
                  </div>
                  {studioStatus && (
                    <div className="cockpit-sublist-item">{studioStatus}</div>
                  )}
                  <div className="cockpit-inspector-stack">
                    <div className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">doctor plan</div>
                      <div className="cockpit-value">
                        {studioPreflight
                          ? `${studioPreflight.ready ? "ready" : "blocked"} · ${studioPreflight.blocking_reasons.join(" · ") || "no blockers"}`
                          : selectedStudioEntry.entityType === "extension_manifest"
                            ? "Manage install state, metadata, and manifest integrity from one package surface."
                            : selectedStudioEntry.entityType === "skill"
                              ? "Use validation to check draft syntax and current runtime blockers."
                            : "Run validation to capture a current plan."}
                      </div>
                    </div>
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">package state</div>
                        <div className="cockpit-value">
                          {selectedExtensionPackage.status}
                          {selectedExtensionPackage.version ? ` · ${selectedExtensionPackage.version}` : ""}
                          {selectedExtensionPackage.version_line ? ` · line ${selectedExtensionPackage.version_line}` : ""}
                          {selectedExtensionPackage.enabled_scope !== "none"
                            ? ` · ${selectedExtensionPackage.enabled === false ? "disabled" : "enabled"}`
                            : ""}
                          {selectedExtensionPackage.toggleable_contribution_types.length
                            ? ` · toggles ${selectedExtensionPackage.toggleable_contribution_types.join(", ")}`
                            : ""}
                          {selectedExtensionPackage.passive_contribution_types.length
                            ? ` · passive ${selectedExtensionPackage.passive_contribution_types.join(", ")}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.compatibility ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">compatibility</div>
                        <div className="cockpit-value">
                          {formatExtensionCompatibilityLabel(selectedExtensionPackage.compatibility)}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.diagnostics_summary ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">diagnostics</div>
                        <div className="cockpit-value">
                          {formatExtensionDiagnosticsSummary(selectedExtensionPackage.diagnostics_summary)}
                          {selectedExtensionPackage.diagnostics_summary.highlighted_messages.length
                            ? ` · ${selectedExtensionPackage.diagnostics_summary.highlighted_messages.join(" · ")}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.issues.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">doctor issues</div>
                        <div className="cockpit-value">
                          {selectedExtensionPackage.issues.map((issue) => issue.message).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.load_errors.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">load errors</div>
                        <div className="cockpit-value">
                          {selectedExtensionPackage.load_errors.map((error) => error.message).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.toggle_targets.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">toggle targets</div>
                        <div className="cockpit-value">
                          {selectedExtensionPackage.toggle_targets
                            .map((target) => `${target.type.replace(/_/g, " ")} ${target.name}`)
                            .join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.metadata_supported ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">metadata scope</div>
                        <div className="cockpit-value">
                          {selectedExtensionPackage.config_scope.replace(/_/g, " ")}
                          {selectedExtensionPackage.publisher?.name
                            ? ` · publisher ${selectedExtensionPackage.publisher.name}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {studioDraftValidation ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">draft status</div>
                        <div className="cockpit-value">
                          {"valid" in studioDraftValidation
                            ? studioDraftValidation.valid === false
                              ? "invalid"
                              : "valid"
                            : "captured"}
                          {Array.isArray(studioDraftValidation.missing_tools) && studioDraftValidation.missing_tools.length
                            ? ` · tools ${studioDraftValidation.missing_tools.join(", ")}`
                            : ""}
                          {Array.isArray(studioDraftValidation.missing_skills) && studioDraftValidation.missing_skills.length
                            ? ` · skills ${studioDraftValidation.missing_skills.join(", ")}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                    {studioDraftValidation && Array.isArray(studioDraftValidation.errors) && studioDraftValidation.errors.length > 0 ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">draft errors</div>
                        <div className="cockpit-value">
                          {studioDraftValidation.errors.map((entry) => {
                            if (!entry || typeof entry !== "object" || Array.isArray(entry)) return "";
                            const record = entry as Record<string, unknown>;
                            return typeof record.message === "string" ? record.message : JSON.stringify(record);
                          }).filter(Boolean).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studioPreflight?.autorepair_actions?.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">safe actions</div>
                        <div className="cockpit-value">
                          {studioPreflight.autorepair_actions.map((action) => formatCapabilityAction(action)).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studioPreflight?.recommended_actions?.length ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">manual actions</div>
                        <div className="cockpit-value">
                          {studioPreflight.recommended_actions.map((action) => formatCapabilityAction(action)).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studioWorkflowErrors.length > 0 ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">load errors</div>
                        <div className="cockpit-value">
                          {studioWorkflowErrors.map((entry) => entry.message).join(" · ")}
                        </div>
                      </div>
                    ) : null}
                    {studioMcpTestResult ? (
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">mcp test</div>
                        <div className="cockpit-value">
                          {typeof studioMcpTestResult.status === "string" ? studioMcpTestResult.status : "result"}
                          {typeof studioMcpTestResult.tool_count === "number"
                            ? ` · ${studioMcpTestResult.tool_count} tools`
                            : ""}
                          {typeof studioMcpTestResult.message === "string"
                            ? ` · ${studioMcpTestResult.message}`
                            : ""}
                        </div>
                      </div>
                    ) : null}
                  </div>
                  {selectedStudioEntry.entityType === "mcp" ? (
                    <div className="cockpit-studio-form">
                      <label className="cockpit-key" htmlFor="studio-mcp-url">mcp url</label>
                      <input
                        id="studio-mcp-url"
                        className="cockpit-input"
                        value={studioMcpUrl}
                        onChange={(event) => setStudioMcpUrl(event.target.value)}
                        placeholder="http://host.docker.internal:9001/mcp"
                        disabled={studioMcpReadOnly}
                      />
                      <label className="cockpit-key" htmlFor="studio-mcp-description">description</label>
                      <input
                        id="studio-mcp-description"
                        className="cockpit-input"
                        value={studioMcpDescription}
                        onChange={(event) => setStudioMcpDescription(event.target.value)}
                        placeholder="What this MCP server provides"
                        disabled={studioMcpReadOnly}
                      />
                    </div>
                  ) : (
                    <div className="cockpit-studio-form">
                      <label className="cockpit-key" htmlFor="studio-authoring-draft">
                        {selectedStudioEntry.entityType === "extension_manifest" ? "manifest draft" : "authoring draft"}
                      </label>
                      <textarea
                        id="studio-authoring-draft"
                        className="cockpit-input cockpit-studio-textarea"
                        value={studioDraft}
                        onChange={(event) => setStudioDraft(event.target.value)}
                      />
                      {selectedStudioEntry.entityType === "extension_manifest" && selectedExtensionPackage?.metadata_supported ? (
                        <>
                          <label className="cockpit-key" htmlFor="studio-extension-config">package metadata</label>
                          <textarea
                            id="studio-extension-config"
                            className="cockpit-input cockpit-studio-textarea cockpit-studio-textarea--compact"
                            value={studioExtensionConfigDraft}
                            onChange={(event) => {
                              setStudioExtensionConfigDraft(event.target.value);
                              setStudioExtensionConfigDirty(true);
                            }}
                          />
                        </>
                      ) : null}
                    </div>
                  )}
                </div>
                ) : (
                  <div className="cockpit-inspector">
                    <div className="cockpit-inspector-title">Extension packages</div>
                    <div className="cockpit-inspector-meta">install, validate, and inspect lifecycle state</div>
                    <div className="cockpit-inspector-body">
                      Enter a local package path to validate or install a new extension. Installed packages appear in the left sidebar with manifest-backed lifecycle controls.
                    </div>
                    <div className="cockpit-inspector-stack">
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">loaded packages</div>
                        <div className="cockpit-value">{extensionPackages.length}</div>
                      </div>
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">workspace packages</div>
                        <div className="cockpit-value">
                          {extensionPackages.filter((item) => item.location === "workspace").length}
                        </div>
                      </div>
                      <div className="cockpit-inspector-stack-row">
                        <div className="cockpit-key">doctor state</div>
                        <div className="cockpit-value">
                          {extensionPackages.filter((item) => item.status === "degraded").length} degraded
                        </div>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </section>
        </div>
      )}

      {paletteOpen && (
        <div className="cockpit-overlay-backdrop" onClick={() => setPaletteOpen(false)}>
          <section
            className="cockpit-palette"
            onClick={(event) => event.stopPropagation()}
            aria-label="Capability palette"
          >
            <div className="cockpit-window-header">
              <div className="cockpit-window-header-main">
                <div className="cockpit-window-title">Capability palette</div>
                <div className="cockpit-window-meta">
                  keyboard-first launcher for capabilities, installs, repairs, and runbooks
                </div>
              </div>
              <div className="cockpit-window-controls">
                <div className="cockpit-window-meta">Shift+K / Ctrl+K</div>
                <button
                  type="button"
                  className="cockpit-window-control cockpit-window-control--close"
                  title="Close capability palette"
                  aria-label="Close capability palette"
                  onClick={() => setPaletteOpen(false)}
                >
                  x
                </button>
              </div>
            </div>
            <div className="cockpit-palette-body">
              <input
                type="text"
                value={paletteQuery}
                onChange={(event) => setPaletteQuery(event.target.value)}
                className="cockpit-input"
                placeholder="Search commands, workflows, starter packs, installs, repairs..."
                autoFocus
              />
              <div className="cockpit-list cockpit-list--palette">
                {paletteItems.map((item) => (
                  <div key={item.id} className="cockpit-row">
                    <div className="cockpit-row-header">
                      <span className="cockpit-role">{item.label}</span>
                      <span className="cockpit-row-age">{item.kind}</span>
                    </div>
                    <div className="cockpit-row-body">{item.detail}</div>
                    <div className="cockpit-feedback-row">
                      {item.draft && (
                        <button
                          className="cockpit-feedback-button"
                          onClick={() => {
                            const runbook = operatorRunbooks.find((entry) => `runbook:${entry.id}` === item.id)
                              ?? operatorMacros.find((entry) => `macro:${entry.id}` === item.id);
                            if (runbook) {
                              void executeRunbook(runbook);
                            } else {
                              queueComposerDraft(item.draft!);
                            }
                            setPaletteOpen(false);
                          }}
                        >
                          Draft
                        </button>
                      )}
                      {item.action && (
                        <button
                          className="cockpit-feedback-button"
                          onClick={() => void runCapabilityAction(item.action)}
                        >
                          {item.action.label}
                        </button>
                      )}
                    </div>
                  </div>
                ))}
                {paletteItems.length === 0 && (
                  <div className="cockpit-empty">No matching capabilities or repair actions.</div>
                )}
              </div>
            </div>
          </section>
        </div>
      )}

    </div>
  );
}
