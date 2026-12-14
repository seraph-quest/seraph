// Workflow timeline window of the cockpit (#1368): split out of CockpitView so it
// re-renders only when its own props change. Behaviour and DOM are unchanged.
import { memo, type ReactNode } from "react";
import type { WorkflowRunRecord, WorkflowStepRecord } from "./inspector";
import { approvalActionLabel, buildWorkflowReplayDraft, formatAge, isLocalHostExecutionApproval, readActionList, replayBlockCopy, workflowResumeDetails, workflowStepSummary } from "./cockpitViewShared";
import type { CapabilityAction, DeepPaneKey, ExtensionStudioEntry, GuardianContinuityIntervention, InspectorSelection, PendingApproval } from "./cockpitViewTypes";

export interface WorkflowTimelineActions {
  continueWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  handleApprovalDecision: (approval: PendingApproval, decision: "approve" | "deny") => Promise<unknown>;
  inspectWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  loadWorkflowRuns: () => Promise<unknown>;
  openExtensionStudio: (entry: ExtensionStudioEntry | null) => void;
  openThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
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
  queueWorkflowOutputContext: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowStepContext: (workflow: WorkflowRunRecord, step: WorkflowStepRecord) => void;
  repairWorkflowReplay: (workflow: WorkflowRunRecord) => Promise<unknown>;
  runCapabilityActions: (actions: CapabilityAction[], label: string, workflow?: WorkflowRunRecord | null) => Promise<unknown>;
}

export interface WorkflowRecoveryAuthority {
  allowed: boolean;
  reason: string;
  workflow: WorkflowRunRecord | null;
  approval: PendingApproval | null;
}

export interface WorkflowTimelinePaneProps {
  /** From useLatestCallbacks: stable for the life of CockpitView. */
  actions: WorkflowTimelineActions;
  /* Render-time helpers: CockpitView keys each to the data it reads. */
  approvalActionDisabled: (approval: PendingApproval | null | undefined) => boolean;
  approvalForWorkflow: (workflow: WorkflowRunRecord) => PendingApproval | null;
  failedWorkflowStep: (workflow: WorkflowRunRecord) => WorkflowStepRecord | null;
  interventionsForWorkflow: (workflow: WorkflowRunRecord) => GuardianContinuityIntervention[];
  renderDeepLoadButton: (pane: DeepPaneKey, label: string, onClick: () => void) => ReactNode;
  renderDeepLoadState: (pane: DeepPaneKey) => string;
  studioEntryForWorkflowRun: (workflow: WorkflowRunRecord) => ExtensionStudioEntry | null;
  workflowBranchDebugSummary: (workflow: WorkflowRunRecord) => string[];
  workflowChildRuns: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowHistorySummary: (workflow: WorkflowRunRecord) => string[];
  workflowLatestBranchRun: (workflow: WorkflowRunRecord) => WorkflowRunRecord | null;
  workflowRecoveryAuthority: (workflow: WorkflowRunRecord | null | undefined) => WorkflowRecoveryAuthority;
  workflowStepFocusRecords: (workflow: WorkflowRunRecord) => WorkflowStepRecord[];
  workflowSupervisionLabel: (workflow: WorkflowRunRecord) => string;
  workflowSupervisionSummary: (workflow: WorkflowRunRecord) => string[];
  /* Data: CockpitView keeps each one's identity until its inputs change. */
  selectedInspector: InspectorSelection | null;
  sessionTitleById: Record<string, string>;
  workflowRunsWithArtifacts: WorkflowRunRecord[];
}

export const WorkflowTimelinePane = memo(function WorkflowTimelinePane({
  actions,
  approvalActionDisabled,
  approvalForWorkflow,
  failedWorkflowStep,
  interventionsForWorkflow,
  renderDeepLoadButton,
  renderDeepLoadState,
  studioEntryForWorkflowRun,
  workflowBranchDebugSummary,
  workflowChildRuns,
  workflowHistorySummary,
  workflowLatestBranchRun,
  workflowRecoveryAuthority,
  workflowStepFocusRecords,
  workflowSupervisionLabel,
  workflowSupervisionSummary,
  selectedInspector,
  sessionTitleById,
  workflowRunsWithArtifacts,
}: WorkflowTimelinePaneProps) {
  const {
    continueWorkflowRun,
    handleApprovalDecision,
    inspectWorkflowRun,
    loadWorkflowRuns,
    openExtensionStudio,
    openThread,
    queueLiveWorkflowResumePlan,
    queueWorkflowOutputContext,
    queueWorkflowStepContext,
    repairWorkflowReplay,
    runCapabilityActions,
  } = actions;
  return (
    <section className="cockpit-panel cockpit-panel--embedded" data-workflow-runs-region="" tabIndex={-1}>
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
          renderDeepLoadState("workflows") === "loading"
            ? <div className="cockpit-empty" role="status">Loading workflow runs…</div>
            : renderDeepLoadState("workflows") === "stale"
              ? <div className="cockpit-empty" role="status">Could not load workflow runs.</div>
              : <div className="cockpit-empty">No recent workflow executions in the current audit window.</div>
        )}
      </div>
    </section>
  );
});
