// Operator benchmark proof normalisation (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type {
  OperatorBenchmarkProof,
  OperatorComputerUseBenchmark,
  OperatorGovernedImprovementBenchmarkFailure,
  OperatorGovernedImprovementReceipt,
  OperatorLiveWorkflowEnduranceCanary,
  OperatorMemoryBenchmark,
  OperatorOneReachChannelCanary,
  OperatorSecureCapabilityHostBenchmark,
  OperatorTrustBoundaryBenchmark,
  OperatorUserModelBenchmark,
  OperatorWorkflowEnduranceBenchmark,
} from "./cockpitViewTypes";
export function normalizeOperatorBenchmarkProof(value: unknown): OperatorBenchmarkProof | null {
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
      ...(typeof summaryRecord.reason === "string" ? { reason: summaryRecord.reason } : {}),
      ...(typeof summaryRecord.recovery === "string" && summaryRecord.recovery.trim()
        ? { recovery: summaryRecord.recovery } : {}),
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
