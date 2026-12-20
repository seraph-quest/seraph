import type { ArtifactRecord, CockpitAuditEvent, WorkflowRunRecord, WorkflowStepRecord } from "./inspector";
import type { ChatMessage } from "../../types";
import type { GitHubFollowthroughSummary } from "./OutcomeCockpitPanel";
import type { ModelFabricRuntimeStatus } from "../../lib/modelFabric";
import type { WorkflowInfo } from "../settings/workflowDraft";
import type { BoardArtifactRecord } from "./boardBoundResults";

export interface ObserverState {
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
  coach_active?: boolean;
  model_fabric?: ModelFabricRuntimeStatus;
}

export type RuntimeReceiptSource = "runtime_status" | "operator_posture" | "retained";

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

export interface OperatorBenchmarkProofSummary {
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
  /** #1026: set when the running backend does not run benchmarks (``benchmark_proof_offline_only``). */
  reason?: string;
  /** The plain-words instruction, with the command that runs the benchmarks offline. */
  recovery?: string;
}

export interface OperatorBenchmarkProofSuite {
  name: string;
  label: string;
  description: string;
  benchmark_axis: string;
  operator_summary: string;
  remaining_gap: string;
  scenario_count: number;
  scenario_names: string[];
}

export interface OperatorMemoryBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorMemoryBenchmark {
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

export interface OperatorGovernedImprovementBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorGovernedImprovementReceipt {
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

export interface OperatorUserModelBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorUserModelBenchmark {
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

export interface OperatorWorkflowEnduranceBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorTrustBoundaryBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorSecureCapabilityHostBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorWorkflowEnduranceBenchmark {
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

export interface OperatorLiveWorkflowEnduranceCanary {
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

export interface OperatorOneReachChannelCanary {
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

export interface OperatorTrustBoundaryBenchmark {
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

export interface OperatorSecureCapabilityHostBenchmark {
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

export interface OperatorComputerUseBenchmarkFailure {
  type: string;
  summary: string;
  reason: string;
}

export interface OperatorComputerUseBenchmark {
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

export interface OperatorGuardianStateSummary {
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

export interface OperatorGuardianStateExplanation {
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

export interface OperatorGuardianUserModelFacet {
  key: string;
  label: string;
  value: string;
  confidence: string;
  evidence_sources: string[];
  evidence_lines: string[];
}

export interface OperatorGuardianUserModelProfile {
  confidence: string;
  restraint_posture: string;
  continuity_strategy: string;
  clarification_watchpoints: string[];
  restraint_reasons: string[];
  evidence_store: string[];
  facets: OperatorGuardianUserModelFacet[];
}

export interface OperatorGuardianStateGuidance {
  active_projects: string[];
  active_commitments: string[];
  active_blockers: string[];
  next_up: string[];
  learning_guidance: string | null;
  recent_execution_summary: string | null;
}

export interface OperatorGuardianStateObserver {
  user_state?: string | null;
  interruption_mode?: string | null;
  active_window?: string | null;
  active_project?: string | null;
  active_goals_summary?: string | null;
  screen_context?: string | null;
  data_quality?: string | null;
  is_working_hours?: boolean | null;
}

export interface OperatorGuardianState {
  summary: OperatorGuardianStateSummary;
  explanation: OperatorGuardianStateExplanation;
  user_model: OperatorGuardianUserModelProfile;
  operator_guidance: OperatorGuardianStateGuidance;
  observer: OperatorGuardianStateObserver;
}

export interface GuardianMemoryLiveCandidate {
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

export interface GuardianMemoryProviderControl {
  name: string;
  runtime_state: string;
  control_state: string;
  retrieval_allowed: boolean;
  writeback_allowed: boolean;
  advisory_only: boolean;
  notes: string[];
  recommended_actions: string[];
}

export interface GuardianMemoryControlReceipt {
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

export interface OperatorM8GuardianBrainReceipt {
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

export interface OperatorM8GuardianBrain {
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

export type ExactApprovalLoadState = "idle" | "loading" | "ready" | "missing" | "unavailable";

export interface DaemonPresenceState {
  connected: boolean;
  daemon_alive?: boolean;
  pending_notification_count: number;
  last_native_notification_outcome?: string | null;
  daemon_state?: string | null;
  last_error_kind?: string | null;
  status_reason?: string | null;
  recovery_hint?: string | null;
}

export interface GuardianContinuityIntervention {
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

export interface ObserverReachRouteStatus {
  route: string;
  label: string;
  status: string;
  summary: string;
  selected_transport?: string | null;
  selected_mode?: string | null;
  repair_hint?: string | null;
}

export interface ObserverImportedReachFamily {
  type: string;
  label: string;
  total: number;
  installed: number;
  ready: number;
  attention: number;
  approval: number;
  packages: string[];
}

export interface ObserverImportedReachSummary {
  family_count: number;
  active_family_count: number;
  attention_family_count: number;
  approval_family_count: number;
}

export interface ObserverImportedReachSnapshot {
  summary: ObserverImportedReachSummary;
  families: ObserverImportedReachFamily[];
}

export interface ObserverSourceAdapterSummary {
  adapter_count: number;
  ready_adapter_count: number;
  degraded_adapter_count: number;
  authenticated_adapter_count: number;
  authenticated_ready_adapter_count: number;
  authenticated_degraded_adapter_count: number;
}

export interface ObserverSourceAdapter {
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

export interface ObserverSourceAdapterSnapshot {
  summary: ObserverSourceAdapterSummary;
  adapters: ObserverSourceAdapter[];
}

export interface ObserverPresenceSurface {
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

export interface ObserverPresenceSurfaceSummary {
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

export interface ObserverContinuitySummary {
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

export interface ObserverContinuityThread {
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

export interface ObserverContinuityRecoveryAction {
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

export interface ObserverContinuitySnapshot {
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

export interface WorkflowDiagnosticsPayload {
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

export interface ExtensionStudioFileInfo {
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

export interface ExtensionIssueInfo {
  code: string;
  severity: string;
  message: string;
  contribution_type?: string | null;
  reference?: string | null;
  suggested_fix?: string | null;
}

export interface ExtensionLoadErrorInfo {
  source: string;
  message: string;
  phase: string;
  details: Array<Record<string, unknown>>;
}

export interface ExtensionToggleTargetInfo {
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

export interface ExtensionApprovalProfile {
  requires_runtime_approval: boolean;
  runtime_behavior: string;
  requires_lifecycle_approval: boolean;
  lifecycle_boundaries: string[];
  risk_level: string;
}

export interface ExtensionContributionPermissionProfile {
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

export interface ExtensionContributionHealth {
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

export interface BrowserSessionBoundaryDecision {
  state: string;
  enforced: boolean;
  operator_visible: boolean;
}

export interface BrowserSessionArtifactProvenance {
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

export interface ExtensionConnectorSummary {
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

export interface ExtensionRollbackSnapshotInfo {
  id: string;
  path?: string | null;
  version?: string | null;
  digest?: string | null;
  reason?: string | null;
  created_at?: string | null;
}

export interface ExtensionLifecycleInfo {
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

export interface ExtensionLifecyclePlan {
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

export interface ExtensionPathPreview {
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

export interface ExtensionScaffoldResponse {
  status: string;
  path: string;
  created_files: string[];
  preview: ExtensionPathPreview;
}

export interface ExtensionLifecycleApprovalDetail {
  type: "approval_required";
  approval_id: string;
  tool_name: string;
  risk_level: string;
  message: string;
}

export type LoggedOperatorError = Error & { operatorLogged?: boolean };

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

export interface CapabilityOverview {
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

export type ActivityLedgerCategory = "llm" | "workflow" | "approval" | "guardian" | "agent" | "system";

export type ActivityLedgerFilter = "all" | ActivityLedgerCategory;

export interface ActivityLedgerEntry {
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

export interface ActivityLedgerGroupChild {
  key: string;
  icon: string;
  label: string;
  summary: string;
  meta: string;
  status: string;
  item?: ActivityLedgerEntry;
}

export interface ActivityLedgerGroup {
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

export interface ArtifactLineageResolution {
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

export type CockpitFetchResult = { ok: boolean; payload: unknown | null; status?: number };

export type CockpitRefreshRequest = {
  isCancelled: () => boolean;
  promise: Promise<void>;
  resolve: () => void;
};

export type OperatorAuthState = {
  status: "loading" | "authenticated" | "unauthorized" | "degraded";
  principalId: string | null;
  sessionId: string | null;
  expiresAt: string | null;
};

export type GitHubConnectionState = {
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

export type CockpitGitHubFollowthrough = GitHubFollowthroughSummary & {
  jobId?: string | null;
  approvalId?: string | null;
};
