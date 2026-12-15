import { useCallback } from "react";
import type { Approvals } from "../../../hooks/useApprovals";
import type { ArtifactActions } from "../../../hooks/useArtifactActions";
import type { CapabilityActions } from "../../../hooks/useCapabilityActions";
import type { CockpitData } from "../../../hooks/useCockpitData";
import type { ExtensionStudioState } from "../../../hooks/useExtensionStudio";
import type { GithubFollowthrough } from "../../../hooks/useGithubFollowthrough";
import type { WorkflowRuns } from "../../../hooks/useWorkflowRuns";
import type { CockpitSection } from "../../../stores/cockpitLayoutStore";
import type {
  GoalInfo,
  GoalLoopPayload,
  GoalLoopReceipt,
  GuardianInboxEvidencePreview,
  GuardianInboxEvidenceRef,
} from "../../../types";
import { useLatestCallbacks } from "../OperatorSurfacePane";
import type { DeepPaneKey, GuardianContinuityIntervention } from "../cockpitViewTypes";
import type { CapabilityRepair } from "./useCapabilityRepair";
import type { CockpitCommands } from "./useCockpitCommands";
import type { CockpitContinuity } from "./useCockpitContinuity";
import type { OperatorDeepPanes } from "./useOperatorDeepPanes";
import type { OperatorTriageActions } from "./useOperatorTriageActions";

/** Deep-load controls for the on-demand panes. Moved verbatim from CockpitView (#1529). */
export function useDeepLoadRenderers({ cockpitData }: { cockpitData: CockpitData }) {
  function renderDeepLoadButton(pane: DeepPaneKey, label: string, onClick: () => void) {
    const state = cockpitData.deepPaneLoadState[pane];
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
    const state = cockpitData.deepPaneLoadState[pane];
    if (state === "idle") return "not loaded";
    if (state === "loading") return "loading";
    if (state === "loaded") return "loaded";
    if (state === "stale") return "stale";
    return "unavailable";
  }

  return { renderDeepLoadButton, renderDeepLoadState };
}

export type DeepLoadRenderers = ReturnType<typeof useDeepLoadRenderers>;

export interface OperatorSurfaceCallbacksInputs {
  commands: CockpitCommands;
  triage: OperatorTriageActions;
  repair: CapabilityRepair;
  deepPanes: OperatorDeepPanes;
  deepLoad: DeepLoadRenderers;
  wfRuns: WorkflowRuns;
  cockpitData: CockpitData;
  approvals: Approvals;
  studio: ExtensionStudioState;
  capActions: CapabilityActions;
  artifactActions: ArtifactActions;
  sessionId: string | null;
}

/** Stable callbacks for the memoized operator terminal. Moved verbatim from CockpitView (#1529). */
export function useOperatorSurfaceCallbacks({
  commands: {
    activateStarterPack, appendOperatorFeed, bootstrapCapability, openThread, preflightCapability, queueComposerDraft,
    queueThreadDraft,
  },
  triage: {
    approveOperatorTriageEntry, continueOperatorTriageEntry, continueOperatorWorkflowEntry, inspectOperatorEvidenceEntry,
    inspectOperatorTriageEntry, inspectOperatorWorkflowEntry, openOperatorTriageThread, openOperatorWorkflowThread,
  },
  repair: { executeRunbook, repairWorkflowReplay },
  deepPanes: { loadBenchmarkProof, loadGuardianMemory },
  deepLoad: { renderDeepLoadButton, renderDeepLoadState },
  wfRuns, cockpitData, approvals, studio, capActions, artifactActions, sessionId,
}: OperatorSurfaceCallbacksInputs) {
  // OperatorSurfacePane is memoized (#1368). Event callbacks reach it through stable
  // wrappers; the helpers it calls while rendering keep their identity until the data
  // they read changes, so the pane re-renders exactly then.
  const operatorSurfaceActions = useLatestCallbacks({
    activateStarterPack,
    appendOperatorFeed,
    approveOperatorTriageEntry,
    bootstrapCapability,
    buildWorkflowRedirectDraft: wfRuns.buildWorkflowRedirectDraft,
    continueOperatorTriageEntry,
    continueOperatorWorkflowEntry,
    continueWorkflowBestContinuation: wfRuns.continueWorkflowBestContinuation,
    continueWorkflowRun: wfRuns.continueWorkflowRun,
    executeRunbook,
    fetchCockpitBatch: cockpitData.fetchCockpitBatch,
    fetchCockpitJson: cockpitData.fetchCockpitJson,
    handleApprovalDecision: approvals.handleApprovalDecision,
    handleExtensionLifecycleFailure: studio.handleExtensionLifecycleFailure,
    inspectLatestWorkflowBranch: wfRuns.inspectLatestWorkflowBranch,
    inspectOperatorEvidenceEntry,
    inspectOperatorTriageEntry,
    inspectOperatorWorkflowEntry,
    inspectWorkflowBestContinuation: wfRuns.inspectWorkflowBestContinuation,
    inspectWorkflowRun: wfRuns.inspectWorkflowRun,
    installCatalogItem: capActions.installCatalogItem,
    loadBenchmarkProof,
    loadGuardianMemory,
    markDeepPaneLoaded: cockpitData.markDeepPaneLoaded,
    openExtensionStudio: studio.openExtensionStudio,
    openOperatorTriageThread,
    openOperatorWorkflowThread,
    openThread,
    preflightCapability,
    queueArtifactFollowOnPlan: artifactActions.queueArtifactFollowOnPlan,
    queueComposerDraft,
    queueLiveWorkflowResumePlan: wfRuns.queueLiveWorkflowResumePlan,
    queueThreadDraft,
    queueWorkflowBestContinuationComparison: wfRuns.queueWorkflowBestContinuationComparison,
    queueWorkflowFamilyPlan: artifactActions.queueWorkflowFamilyPlan,
    queueWorkflowLatestFailureContext: artifactActions.queueWorkflowLatestFailureContext,
    queueWorkflowOutputComparison: wfRuns.queueWorkflowOutputComparison,
    queueWorkflowOutputContext: artifactActions.queueWorkflowOutputContext,
    queueWorkflowStepContext: artifactActions.queueWorkflowStepContext,
    refreshCockpit: cockpitData.refreshCockpit,
    repairWorkflowReplay,
    runCapabilityAction: capActions.runCapabilityAction,
    runCapabilityActions: capActions.runCapabilityActions,
    sendTestNativeNotification: capActions.sendTestNativeNotification,
    testMcpServer: capActions.testMcpServer,
    toggleMcpServer: capActions.toggleMcpServer,
    toggleSkill: capActions.toggleSkill,
    updateDeepPaneState: cockpitData.updateDeepPaneState,
    updateMcpPolicy: capActions.updateMcpPolicy,
    updateToolPolicy: capActions.updateToolPolicy,
  });
  const operatorSurfaceApprovalActionDisabled = useCallback(approvals.approvalActionDisabled, [cockpitData.approvalLoadState, approvals.approvalState, cockpitData.operatorAuth]);
  const operatorSurfaceFailedWorkflowStep = useCallback(wfRuns.failedWorkflowStep, []);
  const operatorSurfaceRenderDeepLoadButton = useCallback(renderDeepLoadButton, [cockpitData.deepPaneLoadState]);
  const operatorSurfaceRenderDeepLoadState = useCallback(renderDeepLoadState, [cockpitData.deepPaneLoadState]);
  const operatorSurfaceWorkflowBestContinuationRun = useCallback(wfRuns.workflowBestContinuationRun, [cockpitData.operatorAuth, cockpitData.pendingApprovals, sessionId, wfRuns.workflowFamilyByRootIdentity, wfRuns.workflowRunById, wfRuns.workflowRunByIdentity]);
  const operatorSurfaceWorkflowCanContinue = useCallback(wfRuns.workflowCanContinue, [cockpitData.operatorAuth, cockpitData.pendingApprovals, sessionId]);
  const operatorSurfaceWorkflowLatestBranchRun = useCallback(wfRuns.workflowLatestBranchRun, [wfRuns.workflowChildrenByParentIdentity, wfRuns.workflowFamilyByRootIdentity, wfRuns.workflowRunByIdentity]);
  const operatorSurfaceWorkflowLatestFailureContext = useCallback(wfRuns.workflowLatestFailureContext, [wfRuns.workflowFamilyByRootIdentity, wfRuns.workflowRunById, wfRuns.workflowRunByIdentity]);
  const operatorSurfaceWorkflowPrimaryOutputPath = useCallback(wfRuns.workflowPrimaryOutputPath, [wfRuns.workflowRunById, wfRuns.workflowRunByIdentity]);

  return {
    operatorSurfaceActions, operatorSurfaceApprovalActionDisabled, operatorSurfaceFailedWorkflowStep,
    operatorSurfaceRenderDeepLoadButton, operatorSurfaceRenderDeepLoadState, operatorSurfaceWorkflowBestContinuationRun,
    operatorSurfaceWorkflowCanContinue, operatorSurfaceWorkflowLatestBranchRun, operatorSurfaceWorkflowLatestFailureContext,
    operatorSurfaceWorkflowPrimaryOutputPath,
  };
}

export interface GuardianStateCallbacksInputs {
  github: GithubFollowthrough;
  wfRuns: WorkflowRuns;
  approvals: Approvals;
  deepPanes: OperatorDeepPanes;
  inspectGuardianInboxArtifact: (reference: GuardianInboxEvidenceRef, preview?: GuardianInboxEvidencePreview) => void;
  openThread: CockpitCommands["openThread"];
  selectCockpitSection: (section: CockpitSection) => void;
}

/** Stable callbacks for the memoized Guardian state pane. Moved verbatim from CockpitView (#1529). */
export function useGuardianStateCallbacks({
  github, wfRuns, approvals, inspectGuardianInboxArtifact, openThread, selectCockpitSection,
  deepPanes: { loadBenchmarkProof, loadM8GuardianBrain },
}: GuardianStateCallbacksInputs) {
  // GuardianStatePane is memoized (#1368), with the same split as the operator terminal:
  // event callbacks through stable wrappers, data that keeps its identity until it changes.
  const guardianStateActions = useLatestCallbacks({
    cancelGitHubFollowthrough: github.cancelGitHubFollowthrough,
    closeGitHubCapacity: github.closeGitHubCapacity,
    continueWorkflowRun: wfRuns.continueWorkflowRun,
    executeGitHubFollowthrough: github.executeGitHubFollowthrough,
    handleApprovalDecision: approvals.handleApprovalDecision,
    inspectGitHubCapacity: github.inspectGitHubCapacity,
    inspectGuardianInboxArtifact,
    inspectWorkflowRun: wfRuns.inspectWorkflowRun,
    loadBenchmarkProof,
    loadM8GuardianBrain,
    loadWorkflowRuns: wfRuns.loadWorkflowRuns,
    openThread,
    prepareGitHubFollowthrough: github.prepareGitHubFollowthrough,
    queueLiveWorkflowResumePlan: wfRuns.queueLiveWorkflowResumePlan,
    reconcileGitHubFollowthrough: github.reconcileGitHubFollowthrough,
    selectCockpitSection,
  });

  return { guardianStateActions };
}

export interface WorkflowTimelineCallbacksInputs {
  wfRuns: WorkflowRuns;
  approvals: Approvals;
  studio: ExtensionStudioState;
  artifactActions: ArtifactActions;
  capActions: CapabilityActions;
  cockpitData: CockpitData;
  openThread: CockpitCommands["openThread"];
  repairWorkflowReplay: CapabilityRepair["repairWorkflowReplay"];
  interventionsForWorkflow: CockpitContinuity["interventionsForWorkflow"];
  recentInterventions: GuardianContinuityIntervention[];
  activeGoalsForCockpit: GoalInfo[];
  currentGoal: GoalInfo | null;
  currentGoalLoop: GoalLoopPayload | null;
  latestGoalReceipt: GoalLoopReceipt | null;
  sessionId: string | null;
}

/** Stable callbacks for the memoized workflow timeline. Moved verbatim from CockpitView (#1529). */
export function useWorkflowTimelineCallbacks({
  wfRuns, approvals, studio, artifactActions, capActions, cockpitData, openThread, repairWorkflowReplay,
  interventionsForWorkflow, recentInterventions, activeGoalsForCockpit, currentGoal, currentGoalLoop, latestGoalReceipt,
  sessionId,
}: WorkflowTimelineCallbacksInputs) {
  // WorkflowTimelinePane is memoized (#1368), with the same split: event callbacks
  // through stable wrappers, render-time helpers keyed to the data they read. The
  // deep-load, approval, failed-step and latest-branch helpers are shared with the
  // operator terminal above.
  const workflowTimelineActions = useLatestCallbacks({
    continueWorkflowRun: wfRuns.continueWorkflowRun,
    handleApprovalDecision: approvals.handleApprovalDecision,
    inspectWorkflowRun: wfRuns.inspectWorkflowRun,
    loadWorkflowRuns: wfRuns.loadWorkflowRuns,
    openExtensionStudio: studio.openExtensionStudio,
    openThread,
    queueLiveWorkflowResumePlan: wfRuns.queueLiveWorkflowResumePlan,
    queueWorkflowOutputContext: artifactActions.queueWorkflowOutputContext,
    queueWorkflowStepContext: artifactActions.queueWorkflowStepContext,
    repairWorkflowReplay,
    runCapabilityActions: capActions.runCapabilityActions,
  });
  const workflowTimelineApprovalForWorkflow = useCallback(approvals.approvalForWorkflow, [cockpitData.operatorAuth, cockpitData.pendingApprovals]);
  const workflowTimelineRecoveryAuthority = useCallback(wfRuns.workflowRecoveryAuthority, [activeGoalsForCockpit, cockpitData.approvalLoadState, currentGoal, currentGoalLoop, latestGoalReceipt, cockpitData.operatorAuth, cockpitData.pendingApprovals, wfRuns.workflowRunById, wfRuns.workflowRunByIdentity]);
  const workflowTimelineInterventionsForWorkflow = useCallback(interventionsForWorkflow, [recentInterventions, sessionId]);
  const workflowTimelineStudioEntryForWorkflowRun = useCallback(studio.studioEntryForWorkflowRun, [studio.studioEntries]);
  const workflowTimelineChildRuns = useCallback(wfRuns.workflowChildRuns, [wfRuns.workflowChildrenByParentIdentity]);
  const workflowTimelineSupervisionLabel = useCallback(wfRuns.workflowSupervisionLabel, [wfRuns.workflowChildrenByParentIdentity]);
  const workflowTimelineSupervisionSummary = useCallback(wfRuns.workflowSupervisionSummary, [wfRuns.workflowChildrenByParentIdentity, wfRuns.workflowFamilyByRootIdentity]);
  const workflowTimelineStepFocusRecords = useCallback(artifactActions.workflowStepFocusRecords, []);
  const workflowTimelineBranchDebugSummary = useCallback(wfRuns.workflowBranchDebugSummary, [cockpitData.operatorAuth, cockpitData.pendingApprovals, wfRuns.workflowChildrenByParentIdentity, wfRuns.workflowFamilyByRootIdentity, wfRuns.workflowRunById, wfRuns.workflowRunByIdentity]);
  const workflowTimelineHistorySummary = useCallback(wfRuns.workflowHistorySummary, [cockpitData.operatorAuth, cockpitData.pendingApprovals, wfRuns.workflowChildrenByParentIdentity, wfRuns.workflowFamilyByRootIdentity, wfRuns.workflowRunById, wfRuns.workflowRunByIdentity]);

  return {
    workflowTimelineActions, workflowTimelineApprovalForWorkflow, workflowTimelineRecoveryAuthority,
    workflowTimelineInterventionsForWorkflow, workflowTimelineStudioEntryForWorkflowRun, workflowTimelineChildRuns,
    workflowTimelineSupervisionLabel, workflowTimelineSupervisionSummary, workflowTimelineStepFocusRecords,
    workflowTimelineBranchDebugSummary, workflowTimelineHistorySummary,
  };
}
