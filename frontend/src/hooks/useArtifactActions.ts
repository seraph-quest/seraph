import { buildWorkflowReplayDraft } from "../components/cockpit/cockpitViewShared";
import type { WorkflowFamilyArtifactOutput } from "../components/cockpit/workflowRunHelpers";
import type { ArtifactRecord, WorkflowRunRecord, WorkflowStepRecord } from "../components/cockpit/inspector";
import type {
  InspectorSelection,
  OperatorEvidenceEntry,
  OperatorTriageEntry,
} from "../components/cockpit/cockpitViewTypes";
import type { ArtifactLineage } from "./useArtifactLineage";
import type { WorkflowInfo } from "../components/settings/workflowDraft";
import type { WorkflowRuns } from "./useWorkflowRuns";

export interface ArtifactActionsInputs {
  wfRuns: WorkflowRuns;
  artifacts: ArtifactRecord[];
  selectedInspector: InspectorSelection | null;
  setSelectedInspector: (selection: InspectorSelection | null) => void;
  queueComposerDraft: (message: string) => void;
  queueArtifactWorkflowDraft: (
    workflow: WorkflowInfo,
    artifactPath: string,
    producedArtifactTypes?: string[],
  ) => void;
  primaryEvidenceEntry: OperatorEvidenceEntry | null;
  primaryWorkflowTriageEntry: OperatorTriageEntry | null;
  artifactLineage: ArtifactLineage;
}

export interface ArtifactActions {
  workflowStepFocusRecords: (workflow: WorkflowRunRecord) => WorkflowStepRecord[];
  queueWorkflowStepContext: (workflow: WorkflowRunRecord, step: WorkflowStepRecord) => void;
  queueWorkflowOutputContext: (workflow: WorkflowRunRecord | null | undefined) => void;
  artifactSourceOutputSurfaceTypes: (artifact: ArtifactRecord | null | undefined) => string[] | undefined;
  artifactCompatibleFollowOnWorkflows: (artifact: ArtifactRecord | null | undefined) => WorkflowInfo[];
  artifactRelatedFamilyOutputs: (artifact: ArtifactRecord | null | undefined) => WorkflowFamilyArtifactOutput[];
  artifactPrimaryRelatedOutput: (artifact: ArtifactRecord | null | undefined) => WorkflowFamilyArtifactOutput | null;
  artifactLatestFailureContext: (
    artifact: ArtifactRecord | null | undefined,
  ) => { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null;
  artifactLineageCandidateRuns: (artifact: ArtifactRecord | null | undefined) => WorkflowRunRecord[];
  artifactInspectorSummary: (artifact: ArtifactRecord | null | undefined) => string[];
  queueArtifactOutputComparison: (
    artifact: ArtifactRecord | null | undefined,
    relatedOutputPath: string | null | undefined,
  ) => void;
  queueArtifactFollowOnPlan: (artifact: ArtifactRecord | null | undefined) => void;
  queueArtifactTopFollowOnWorkflowDraft: (artifact: ArtifactRecord | null | undefined) => void;
  primaryArtifactShortcutTarget: () => ArtifactRecord | null;
  openPrimaryArtifactSourceRun: () => void;
  continuePrimaryArtifactSourceRun: () => void;
  queuePrimaryArtifactSourceFailure: () => void;
  queuePrimaryArtifactRelatedOutputComparison: () => void;
  inspectPrimaryArtifactEntry: () => void;
  queueWorkflowFamilyPlan: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowLatestFailureContext: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowRecoveryDraft: (workflow: WorkflowRunRecord | null | undefined) => void;
  primaryWorkflowShortcutTarget: () => WorkflowRunRecord | null;
  inspectPrimaryWorkflowEntry: () => void;
}

export function useArtifactActions(inputs: ArtifactActionsInputs): ArtifactActions {
  const {
    wfRuns,
    artifacts,
    selectedInspector,
    setSelectedInspector,
    queueComposerDraft,
    queueArtifactWorkflowDraft,
    primaryEvidenceEntry,
    primaryWorkflowTriageEntry,
    artifactLineage,
  } = inputs;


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
    const resolved = wfRuns.resolveWorkflowRun(workflow);
    const outputPath = resolved.artifacts[0]?.filePath ?? resolved.artifactPaths[0];
    if (!outputPath) return;
    queueComposerDraft(`Use the workspace file "${outputPath}" as context for the next action.`);
  }

  function artifactSourceOutputSurfaceTypes(artifact: ArtifactRecord | null | undefined): string[] | undefined {
    const sourceWorkflow = artifactLineage.artifactSourceWorkflow(artifact);
    if (!sourceWorkflow) return undefined;
    return wfRuns.workflowDefinitionByName.get(sourceWorkflow.workflowName)?.output_surface_artifact_types;
  }

  function artifactCompatibleFollowOnWorkflows(artifact: ArtifactRecord | null | undefined): WorkflowInfo[] {
    if (!artifact) return [];
    const sourceWorkflow = artifactLineage.artifactSourceWorkflow(artifact);
    const excludeWorkflowNames = sourceWorkflow
      ? [sourceWorkflow.workflowName, sourceWorkflow.toolName]
      : [];
    return wfRuns.compatibleArtifactWorkflows(
      artifact.filePath,
      artifactSourceOutputSurfaceTypes(artifact),
      excludeWorkflowNames,
    );
  }

  function artifactRelatedFamilyOutputs(artifact: ArtifactRecord | null | undefined): WorkflowFamilyArtifactOutput[] {
    if (!artifact) return [];
    const sourceWorkflow = artifactLineage.artifactSourceWorkflow(artifact);
    if (!sourceWorkflow) return [];
    return wfRuns.workflowFamilyArtifactOutputs(sourceWorkflow).filter((output) => output.filePath !== artifact.filePath);
  }

  function artifactPrimaryRelatedOutput(
    artifact: ArtifactRecord | null | undefined,
  ): WorkflowFamilyArtifactOutput | null {
    return artifactRelatedFamilyOutputs(artifact)[0] ?? null;
  }

  function artifactLatestFailureContext(
    artifact: ArtifactRecord | null | undefined,
  ): { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null {
    return wfRuns.workflowOwnFailureContext(artifactLineage.artifactSourceWorkflow(artifact));
  }

  function artifactLineageCandidateRuns(
    artifact: ArtifactRecord | null | undefined,
  ): WorkflowRunRecord[] {
    const lineage = artifactLineage.resolveArtifactLineage(artifact);
    if (!lineage.ambiguous) return [];
    return lineage.candidateWorkflows.slice(0, 4);
  }

  function artifactInspectorSummary(artifact: ArtifactRecord | null | undefined): string[] {
    if (!artifact) return [];
    const lineage = artifactLineage.resolveArtifactLineage(artifact);
    const sourceWorkflow = lineage.sourceWorkflow;
    const followOnWorkflows = artifactCompatibleFollowOnWorkflows(artifact);
    const relatedOutputs = artifactRelatedFamilyOutputs(artifact);
    const summary: string[] = [];
    if (sourceWorkflow) {
      summary.push(`source ${sourceWorkflow.workflowName}`);
      summary.push(wfRuns.workflowSupervisionLabel(sourceWorkflow));
      if (wfRuns.workflowCanContinue(sourceWorkflow)) {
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
    const lineage = artifactLineage.resolveArtifactLineage(artifact);
    const sourceWorkflow = lineage.sourceWorkflow;
    const followOnWorkflows = artifactCompatibleFollowOnWorkflows(artifact).slice(0, 4);
    const relatedOutputs = artifactRelatedFamilyOutputs(artifact).slice(0, 4);
    const latestFailure = wfRuns.workflowLatestFailureContext(sourceWorkflow);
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
      sourceWorkflow && wfRuns.workflowCanContinue(sourceWorkflow)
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
    wfRuns.inspectWorkflowRun(artifactLineage.artifactSourceWorkflow(artifact));
  }

  function continuePrimaryArtifactSourceRun() {
    const artifact = primaryArtifactShortcutTarget();
    if (!artifact) return;
    wfRuns.continueWorkflowRun(artifactLineage.artifactSourceWorkflow(artifact));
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

  function queueWorkflowFamilyPlan(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = wfRuns.resolveWorkflowRun(workflow);
    const currentOutputPath = wfRuns.workflowPrimaryOutputPath(resolved);
    const bestContinuation = wfRuns.workflowBestContinuationRun(resolved);
    const latestFailure = wfRuns.workflowFailureLineage(resolved)[0] ?? null;
    const familyOutputs = wfRuns.workflowFamilyArtifactOutputs(resolved).slice(0, 3);
    if (!currentOutputPath && !bestContinuation && !latestFailure && familyOutputs.length === 0) return;
    const parts = [
      `Review workflow family state for "${resolved.workflowName}".`,
      currentOutputPath ? `Current output: "${currentOutputPath}".` : null,
      bestContinuation
        ? [
            `Best continuation: "${bestContinuation.summary}"`,
            wfRuns.workflowPrimaryOutputPath(bestContinuation)
              ? `latest output "${wfRuns.workflowPrimaryOutputPath(bestContinuation)}"`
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
    const latestFailure = wfRuns.workflowLatestFailureContext(workflow);
    if (!latestFailure) return;
    queueWorkflowStepContext(latestFailure.workflow, latestFailure.step);
  }
  function queueWorkflowRecoveryDraft(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = wfRuns.resolveWorkflowRun(workflow);
    const failedStep = wfRuns.failedWorkflowStep(resolved);
    if (resolved.retryFromStepDraft) {
      void wfRuns.queueLiveWorkflowResumePlan(resolved, {
        action: "retry",
        stepId: failedStep?.id ?? resolved.resumeFromStep,
        fallbackDraft: resolved.retryFromStepDraft,
        label: resolved.workflowName,
      });
      return;
    }
    if (resolved.replayAllowed !== false) {
      void wfRuns.queueLiveWorkflowResumePlan(resolved, {
        action: "replay",
        fallbackDraft: resolved.replayDraft ?? buildWorkflowReplayDraft(resolved),
        label: resolved.workflowName,
      });
    }
  }

  function primaryWorkflowShortcutTarget(): WorkflowRunRecord | null {
    const candidates = [
      primaryWorkflowTriageEntry?.workflow ?? null,
      ...wfRuns.workspaceWorkflowRunsWithArtifacts,
    ]
      .filter((workflow): workflow is WorkflowRunRecord => workflow != null)
      .map((workflow) => wfRuns.resolveWorkflowRun(workflow));
    return (
      candidates.find((workflow) => workflowStepFocusRecords(workflow).length > 0)
      ?? candidates.find((workflow) => (workflow.artifacts[0]?.filePath ?? workflow.artifactPaths[0]) != null)
      ?? candidates[0]
      ?? null
    );
  }

  function inspectPrimaryWorkflowEntry() {
    wfRuns.inspectWorkflowRun(primaryWorkflowShortcutTarget());
  }
  return {
    workflowStepFocusRecords,
    queueWorkflowStepContext,
    queueWorkflowOutputContext,
    artifactSourceOutputSurfaceTypes,
    artifactCompatibleFollowOnWorkflows,
    artifactRelatedFamilyOutputs,
    artifactPrimaryRelatedOutput,
    artifactLatestFailureContext,
    artifactLineageCandidateRuns,
    artifactInspectorSummary,
    queueArtifactOutputComparison,
    queueArtifactFollowOnPlan,
    queueArtifactTopFollowOnWorkflowDraft,
    primaryArtifactShortcutTarget,
    openPrimaryArtifactSourceRun,
    continuePrimaryArtifactSourceRun,
    queuePrimaryArtifactSourceFailure,
    queuePrimaryArtifactRelatedOutputComparison,
    inspectPrimaryArtifactEntry,
    queueWorkflowFamilyPlan,
    queueWorkflowLatestFailureContext,
    queueWorkflowRecoveryDraft,
    primaryWorkflowShortcutTarget,
    inspectPrimaryWorkflowEntry,
  };
}
