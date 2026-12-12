// Guardian state / memory control / M8 brain normalisation (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type { GuardianMemoryLiveControl, OperatorGuardianState, OperatorM8GuardianBrain, OperatorM8GuardianBrainReceipt } from "./cockpitViewTypes";
export function normalizeOperatorGuardianState(value: unknown): OperatorGuardianState | null {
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

export function normalizeGuardianMemoryLiveControl(value: unknown): GuardianMemoryLiveControl | null {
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

export function normalizeOperatorM8GuardianBrain(value: unknown): OperatorM8GuardianBrain | null {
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
