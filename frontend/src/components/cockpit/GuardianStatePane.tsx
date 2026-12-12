// Guardian state window of the cockpit (#1368): split out of CockpitView so it
// re-renders only when its own props change. Behaviour and DOM are unchanged.
import { memo, type Dispatch, type ReactNode, type SetStateAction } from "react";
import type { GitHubCapacityCloseInspection } from "../../lib/githubReadback";
import type { CockpitSection } from "../../stores/cockpitLayoutStore";
import type { GuardianInboxEvidencePreview, GuardianInboxEvidenceRef, GuardianInboxItem } from "../../types";
import type { ArtifactRecord, WorkflowRunRecord, WorkflowStepRecord } from "./inspector";
import type { ApprovalLoadState } from "./cockpitAuthority";
import { GuardianInboxPanel } from "./GuardianInboxPanel";
import {
  OutcomeCockpitPanel,
  type OutcomeApprovalSummary,
  type OutcomeEvidenceSummary,
  type OutcomeGoalSummary,
  type OutcomeResultSummary,
  type OutcomeRouteSummary,
  type OutcomeWorkSummary,
} from "./OutcomeCockpitPanel";
import type { CockpitGitHubFollowthrough, DeepPaneKey, DeepPaneLoadState, InspectorSelection, ObserverState, OperatorAuthState, OperatorGuardianState, OperatorM8GuardianBrain, PendingApproval } from "./cockpitViewTypes";

export interface GuardianStateActions {
  cancelGitHubFollowthrough: () => Promise<void>;
  closeGitHubCapacity: (acknowledged: true) => Promise<void>;
  continueWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  executeGitHubFollowthrough: () => Promise<void>;
  handleApprovalDecision: (approval: PendingApproval, decision: "approve" | "deny") => Promise<unknown>;
  inspectGitHubCapacity: (discardRejected?: boolean) => Promise<void>;
  inspectGuardianInboxArtifact: (reference: GuardianInboxEvidenceRef, preview?: GuardianInboxEvidencePreview) => void;
  inspectWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  loadBenchmarkProof: () => Promise<void>;
  loadM8GuardianBrain: () => Promise<void>;
  loadWorkflowRuns: () => Promise<unknown>;
  openThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
  prepareGitHubFollowthrough: (action: "create_issue" | "create_comment") => Promise<void>;
  queueLiveWorkflowResumePlan: (
    workflow: WorkflowRunRecord | null | undefined,
    options?: {
      action?: string;
      stepId?: string | null;
      actionHandle?: Record<string, unknown> | null;
      fallbackDraft?: string | null;
      fallbackThreadId?: string | null;
      label?: string;
    },
  ) => Promise<unknown>;
  reconcileGitHubFollowthrough: () => Promise<void>;
  selectCockpitSection: (section: CockpitSection) => void;
}

export interface GuardianStatePaneProps {
  /** From useLatestCallbacks: stable for the life of CockpitView. */
  actions: GuardianStateActions;
  /* Render-time helpers: CockpitView keys each to the data it reads. */
  renderDeepLoadButton: (pane: DeepPaneKey, label: string, onClick: () => void) => ReactNode;
  renderDeepLoadState: (pane: DeepPaneKey) => string;
  /* State setters: stable by construction. */
  setFocusTaskId: Dispatch<SetStateAction<string | null>>;
  setQuestPanelOpen: (open: boolean) => void;
  /*
   * Inbox selection writers, passed directly (not through useLatestCallbacks).
   * Each closure stamps the attention-owner key it was created under, so an
   * inbox action that resolves after the owner changes still writes under the
   * old key and stays hidden from the new owner.
   */
  setSelectedGuardianCandidate: (item: GuardianInboxItem | null) => void;
  refreshSelectedGuardianCandidate: (itemId: string, item: GuardianInboxItem | null) => void;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  /* Data: CockpitView keeps each one's identity until its inputs change. */
  activeSection: CockpitSection;
  advancedWorkspaceOpen: boolean;
  approvalAuthorityReady: boolean;
  approvalLoadState: ApprovalLoadState;
  attentionOwner: { principalId: string; sessionId: string } | null;
  attentionOwnerKey: string | null;
  capacityInspection: { scope: string; result: GitHubCapacityCloseInspection } | null;
  capacityScope: string;
  githubConnectionLoaded: boolean;
  githubConnectionReady: boolean;
  githubFollowthrough: CockpitGitHubFollowthrough | null;
  latestArtifact: ArtifactRecord | null;
  observerState: ObserverState | null;
  operatorAuth: OperatorAuthState;
  operatorGuardianState: OperatorGuardianState | null;
  operatorM8GuardianBrain: OperatorM8GuardianBrain | null;
  outcomeApproval: PendingApproval | null;
  outcomeApprovalSummary: OutcomeApprovalSummary | null;
  outcomeCheckpoint: { stepId: string; draft: string; actionHandle?: Record<string, unknown> } | null;
  outcomeEvidence: OutcomeEvidenceSummary;
  outcomeFailedStep: WorkflowStepRecord | null;
  outcomeGoal: OutcomeGoalSummary | null;
  outcomeResult: OutcomeResultSummary;
  outcomeRoute: OutcomeRouteSummary;
  outcomeWork: OutcomeWorkSummary | null;
  outcomeWorkflow: WorkflowRunRecord | null;
  recoveryAuthorityReady: boolean;
  selectedGuardianCandidate: GuardianInboxItem | null;
  workflowLoadState: DeepPaneLoadState;
}

export const GuardianStatePane = memo(function GuardianStatePane({
  actions,
  renderDeepLoadButton,
  renderDeepLoadState,
  setFocusTaskId,
  setQuestPanelOpen,
  setSelectedInspector,
  setSelectedGuardianCandidate,
  refreshSelectedGuardianCandidate,
  activeSection,
  advancedWorkspaceOpen,
  approvalAuthorityReady,
  approvalLoadState,
  attentionOwner,
  attentionOwnerKey,
  capacityInspection,
  capacityScope,
  githubConnectionLoaded,
  githubConnectionReady,
  githubFollowthrough,
  latestArtifact,
  observerState,
  operatorAuth,
  operatorGuardianState,
  operatorM8GuardianBrain,
  outcomeApproval,
  outcomeApprovalSummary,
  outcomeCheckpoint,
  outcomeEvidence,
  outcomeFailedStep,
  outcomeGoal,
  outcomeResult,
  outcomeRoute,
  outcomeWork,
  outcomeWorkflow,
  recoveryAuthorityReady,
  selectedGuardianCandidate,
  workflowLoadState,
}: GuardianStatePaneProps) {
  const {
    cancelGitHubFollowthrough,
    closeGitHubCapacity,
    continueWorkflowRun,
    executeGitHubFollowthrough,
    handleApprovalDecision,
    inspectGitHubCapacity,
    inspectGuardianInboxArtifact,
    inspectWorkflowRun,
    loadBenchmarkProof,
    loadM8GuardianBrain,
    loadWorkflowRuns,
    openThread,
    prepareGitHubFollowthrough,
    queueLiveWorkflowResumePlan,
    reconcileGitHubFollowthrough,
    selectCockpitSection,
  } = actions;
  return (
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
  );
});
