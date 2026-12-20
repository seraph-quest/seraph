// Workflow run comparison and checkpoint helpers (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import { workflowArtifactInputs, type WorkflowInfo } from "../settings/workflowDraft";
import type { WorkflowRunRecord, WorkflowStepRecord, WorkflowTimelineEntry } from "./inspector";
export function workflowUpdatedAtMs(workflow: WorkflowRunRecord): number {
  const timestamp = Date.parse(workflow.updatedAt);
  return Number.isNaN(timestamp) ? 0 : timestamp;
}

export function workflowFamilyRootIdentity(workflow: WorkflowRunRecord): string {
  return workflow.rootRunIdentity ?? workflow.runIdentity ?? workflow.id;
}

export function compareWorkflowRunsNewestFirst(a: WorkflowRunRecord, b: WorkflowRunRecord): number {
  return workflowUpdatedAtMs(b) - workflowUpdatedAtMs(a);
}

export interface WorkflowFamilyArtifactOutput {
  key: string;
  filePath: string;
  createdAt: string;
  sourceWorkflow: WorkflowRunRecord;
  sourceLabel: string;
}

export interface WorkflowHistoryArtifactEntry {
  key: string;
  filePath: string;
  createdAt: string;
  sourceWorkflow: WorkflowRunRecord;
  scopeLabel: string;
  summary: string;
}

export interface WorkflowCheckpointHistoryEntry {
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

export interface WorkflowLineageEventEntry {
  key: string;
  createdAt: string;
  sourceWorkflow: WorkflowRunRecord;
  scopeLabel: string;
  timelineEntry: WorkflowTimelineEntry;
  failureStep: WorkflowStepRecord | null;
  checkpointDraft: string | null;
  outputPath: string | null;
}

export function workflowCheckpointActions(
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
export function supportsArtifactRoundtrip(workflow: WorkflowInfo): boolean {
  return workflowArtifactInputs(workflow).length > 0;
}
