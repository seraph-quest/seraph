import { useMemo } from "react";
import type { Approvals } from "../../../hooks/useApprovals";
import type { ArtifactLineage } from "../../../hooks/useArtifactLineage";
import type { CockpitData } from "../../../hooks/useCockpitData";
import type { WorkflowRuns } from "../../../hooks/useWorkflowRuns";
import type { GoalLoopErrorState } from "../../../stores/questStore";
import type { GoalInfo, GoalLoopPayload, GoalLoopReceipt } from "../../../types";
import type {
  OutcomeApprovalSummary,
  OutcomeCockpitState,
  OutcomeEvidenceSummary,
  OutcomeGoalSummary,
  OutcomeResultSummary,
  OutcomeRouteSummary,
  OutcomeWorkSummary,
} from "../OutcomeCockpitPanel";
import {
  displayApprovalScopeTarget,
  goalWorkflowBindingState,
  isApprovalAuthorityReady,
  redactApprovalText,
  redactIdentifier,
} from "../cockpitAuthority";
import { approvalPermissionLabels, normalizeApprovalPermissionList } from "../cockpitViewHelpers";
import { isLocalHostExecutionApproval } from "../cockpitViewShared";
import type { OperatorEvidenceEntry } from "../cockpitViewTypes";
import { outcomeStateForReceipt } from "../goalHelpers";
import type { ArtifactRecord, WorkflowRunRecord } from "../inspector";
import { workflowCheckpointActions } from "../workflowRunHelpers";
import type { ShellStatus } from "./useShellStatus";

export interface OutcomeSummariesInputs {
  m7PrimaryWorkflow: WorkflowRunRecord | null;
  activeGoalsForCockpit: GoalInfo[];
  currentGoal: GoalInfo | null;
  currentGoalLoop: GoalLoopPayload | null;
  latestGoalReceipt: GoalLoopReceipt | null;
  goalTree: GoalInfo[];
  loadingGoals: boolean;
  goalLoopLoading: boolean;
  goalLoopError: GoalLoopErrorState | null;
  cockpitData: CockpitData;
  wfRuns: WorkflowRuns;
  approvals: Approvals;
  shellStatus: ShellStatus;
  latestArtifact: ArtifactRecord | null;
  artifactLineage: ArtifactLineage;
  operatorEvidenceEntries: OperatorEvidenceEntry[];
}

/**
 * The goal, work, approval, route, evidence and result summaries the Guardian state pane
 * shows for the current goal's workflow. Moved verbatim from CockpitView (#1529).
 */
export function useOutcomeSummaries({
  m7PrimaryWorkflow, activeGoalsForCockpit, currentGoal, currentGoalLoop, latestGoalReceipt, goalTree, loadingGoals,
  goalLoopLoading, goalLoopError, cockpitData, wfRuns, approvals, latestArtifact, artifactLineage, operatorEvidenceEntries,
  shellStatus: {
    runtimeStatus, runtimeAvailable, runtimeBlocked, runtimeDegraded, runtimeReadinessDegraded, runtimeModelLabel,
    runtimeRouteLabel, actualFabricRoute, attemptedFabricRoute, selectedFabricRoute,
  },
}: OutcomeSummariesInputs) {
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
  const workflowLoadState = cockpitData.deepPaneLoadState.workflows;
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
  const outcomeFailedStep = outcomeWorkflow ? wfRuns.failedWorkflowStep(outcomeWorkflow) : null;
  // Memoized so GuardianStatePane (#1368) skips renders while the inputs are unchanged.
  const outcomeCheckpoint = useMemo(() => (outcomeWorkflow
    ? workflowCheckpointActions(outcomeWorkflow).find((action) => action.kind !== "retry_failed_step") ?? null
    : null), [outcomeWorkflow]);
  // approvalForWorkflow reads pendingApprovals and the operator principal and session.
  const outcomeApproval = useMemo(
    () => (outcomeWorkflow ? approvals.approvalForWorkflow(outcomeWorkflow) : null),
    [cockpitData.operatorAuth, outcomeWorkflow, cockpitData.pendingApprovals],
  );
  const outcomeApprovalActionState = outcomeApproval ? approvals.approvalState[outcomeApproval.id] ?? null : null;
  const approvalAuthorityReady = isApprovalAuthorityReady(
    outcomeApproval,
    cockpitData.operatorAuth,
    cockpitData.approvalLoadState,
  ) && outcomeBindingState === "matched";
  const outcomeRecoveryAuthority = outcomeWorkflow ? wfRuns.workflowRecoveryAuthority(outcomeWorkflow) : null;
  const recoveryAuthorityReady = Boolean(outcomeRecoveryAuthority?.allowed);
  const approvalOutcomeState: OutcomeCockpitState = (() => {
    if (!outcomeApproval) {
      return cockpitData.approvalLoadState === "loading"
        ? "loading"
        : cockpitData.approvalLoadState === "stale" ? "stale" : "empty";
    }
    if (cockpitData.approvalLoadState !== "ready") return cockpitData.approvalLoadState;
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
    : cockpitData.runtimeReceipt?.source === "retained"
      ? "stale"
      : runtimeBlocked
        ? "blocked"
        : runtimeDegraded || runtimeReadinessDegraded
          ? "degraded"
          : runtimeStatus?.effective_runtime ? "active" : "partial_metadata";
  const outcomeRoute = useMemo<OutcomeRouteSummary>(() => ({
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
  }), [actualFabricRoute, attemptedFabricRoute, routeOutcomeState, routeReadiness, runtimeBlocked, runtimeModelLabel, runtimeRouteLabel, runtimeStatus, selectedFabricRoute]);
  const outcomeGoal = useMemo<OutcomeGoalSummary | null>(() => (currentGoal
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
    : null), [currentGoal, currentGoalLoop, goalOutcomeState, latestGoalReceipt]);
  const outcomeWork = useMemo<OutcomeWorkSummary | null>(() => (outcomeWorkflow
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
            : wfRuns.workflowCanContinue(outcomeWorkflow)
              ? `Continue ${outcomeWorkflow.resumeCheckpointLabel ?? "from the recorded checkpoint"}`
              : "Inspect backend receipt",
      recoveryHint: outcomeBindingUnavailableReason
        ?? outcomeWorkflow.approvalRecoveryMessage
        ?? outcomeFailedStep?.recoveryHint
        ?? outcomeWorkflow.resumeCheckpointLabel
        ?? null,
      canInspect: true,
      canContinue: recoveryAuthorityReady && wfRuns.workflowCanContinue(outcomeWorkflow),
      canRetry: recoveryAuthorityReady && Boolean(outcomeWorkflow.retryFromStepDraft),
      canBranch: recoveryAuthorityReady && Boolean(outcomeCheckpoint),
    }
    : null),
  // workflowCanContinue reads the workflow's approval (pendingApprovals, operatorAuth).
  [cockpitData.operatorAuth, outcomeApproval, outcomeBindingUnavailableReason, outcomeCheckpoint, outcomeFailedStep, outcomeWorkflow, cockpitData.pendingApprovals, recoveryAuthorityReady, workOutcomeState]);
  const approvalScopeRecord = outcomeApproval?.approval_scope && typeof outcomeApproval.approval_scope === "object"
    ? outcomeApproval.approval_scope
    : outcomeApproval?.approval_context && typeof outcomeApproval.approval_context === "object"
      ? outcomeApproval.approval_context
      : null;
  const approvalScopeLabels = useMemo(() => (outcomeApproval
    ? [
      ...(outcomeApproval.lifecycle_boundaries ?? []),
      ...displayApprovalScopeTarget(approvalScopeRecord),
      typeof outcomeApproval.goal_revision === "number" ? `goal revision ${outcomeApproval.goal_revision}` : null,
      typeof outcomeApproval.plan_revision === "number" ? `plan revision ${outcomeApproval.plan_revision}` : null,
    ].filter((value): value is string => Boolean(value))
    : []), [approvalScopeRecord, outcomeApproval]);
  const approvalBoundRevision = typeof outcomeApproval?.goal_revision === "number"
    ? `goal ${outcomeApproval.goal_revision}`
    : typeof outcomeApproval?.plan_revision === "number"
      ? `plan ${outcomeApproval.plan_revision}`
      : typeof approvalScopeRecord?.goal_revision === "number"
        ? `goal ${approvalScopeRecord.goal_revision}`
        : typeof approvalScopeRecord?.plan_revision === "number" ? `plan ${approvalScopeRecord.plan_revision}` : null;
  const outcomeApprovalSummary = useMemo<OutcomeApprovalSummary | null>(() => (outcomeApproval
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
    : null), [approvalAuthorityReady, approvalBoundRevision, approvalOutcomeState, approvalScopeLabels, outcomeApproval, outcomeApprovalActionState]);

  const latestArtifactLineage = latestArtifact ? artifactLineage.resolveArtifactLineage(latestArtifact) : null;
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
  // The lineage is rebuilt each render; the evidence reads only these two fields of it.
  const latestArtifactLineageAmbiguous = latestArtifactLineage?.ambiguous;
  const latestArtifactLineageSourceWorkflow = latestArtifactLineage?.sourceWorkflow;
  const outcomeEvidence = useMemo<OutcomeEvidenceSummary>(() => (latestArtifact
    ? {
      state: artifactLineageBound ? "active" : "partial_metadata",
      label: latestArtifact.filePath,
      summary: latestArtifact.summary,
      source: latestArtifact.source,
      createdAt: latestArtifact.createdAt,
      provenance: artifactLineageBound
        ? artifactEvidenceEntry?.detail ?? latestArtifact.source
        : latestArtifactLineageAmbiguous
          ? "source ambiguous; artifact is not bound to the current workflow"
          : latestArtifactLineageSourceWorkflow
            ? "artifact belongs to a different workflow than the current goal"
            : "source unresolved; artifact is not bound to the current workflow",
      handle: latestArtifact.id,
    }
    : {
      state: cockpitData.auditEvents.length ? "partial_metadata" : "empty",
      label: "No artifact receipt",
      summary: cockpitData.auditEvents.length ? "Audit events are present, but no file artifact receipt is linked." : "No artifact receipt is available in the current audit window.",
      source: "audit endpoint",
      provenance: null,
      handle: null,
    }), [artifactEvidenceEntry, artifactLineageBound, cockpitData.auditEvents.length, latestArtifact, latestArtifactLineageAmbiguous, latestArtifactLineageSourceWorkflow]);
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
  const outcomeResult = useMemo<OutcomeResultSummary>(() => ({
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
  }), [currentGoal, currentGoalLoop, latestGoalReceipt, outcomeExecution, outcomeReceiptIdentityState]);

  return {
    outcomeWorkflow, workflowLoadState, outcomeFailedStep, outcomeCheckpoint, outcomeApproval, approvalAuthorityReady,
    recoveryAuthorityReady, outcomeApprovalSummary, outcomeEvidence, outcomeGoal, outcomeResult, outcomeRoute, outcomeWork,
  };
}

export type OutcomeSummaries = ReturnType<typeof useOutcomeSummaries>;
