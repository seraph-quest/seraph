import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { useArtifactActions, type ArtifactActionsInputs } from "./useArtifactActions";
import type { ArtifactRecord, WorkflowRunRecord, WorkflowStepRecord } from "../components/cockpit/inspector";
import type { WorkflowRuns } from "./useWorkflowRuns";

function makeInputs(overrides: Partial<ArtifactActionsInputs> = {}): ArtifactActionsInputs {
  return {
    wfRuns: { resolveWorkflowRun: (workflow: WorkflowRunRecord) => workflow } as unknown as WorkflowRuns,
    artifacts: [],
    selectedInspector: null,
    setSelectedInspector: () => {},
    queueComposerDraft: () => {},
    queueArtifactWorkflowDraft: () => {},
    primaryEvidenceEntry: null,
    primaryWorkflowTriageEntry: null,
    artifactLineage: {
      workflowsForArtifactRecord: () => [],
      resolveArtifactLineage: () => ({
        sourceWorkflow: null,
        candidateWorkflows: [],
        ambiguous: false,
        unresolvedReason: "unavailable",
      }),
      artifactSourceWorkflow: () => null,
    },
    ...overrides,
  };
}

function step(id: string, index: number, status: string): WorkflowStepRecord {
  return {
    id,
    index,
    status,
    artifactPaths: [],
    isRecoverable: false,
    recoveryActions: [],
  } as unknown as WorkflowStepRecord;
}

describe("useArtifactActions", () => {
  it("orders workflow step focus records by recoverability and caps at three", () => {
    const workflow = {
      stepRecords: [step("s1", 0, "succeeded"), step("s2", 1, "failed"), step("s3", 2, "succeeded")],
      continuedErrorSteps: [],
    } as unknown as WorkflowRunRecord;
    const { result } = renderHook(() => useArtifactActions(makeInputs()));
    const focus = result.current.workflowStepFocusRecords(workflow);
    expect(focus.map((record) => record.id)).toEqual(["s2", "s3", "s1"]);
  });

  it("falls back to the first artifact when nothing is selected", () => {
    const firstArtifact = { id: "f1", filePath: "/out/f.md" } as unknown as ArtifactRecord;
    const { result } = renderHook(() => useArtifactActions(makeInputs({ artifacts: [firstArtifact] })));
    expect(result.current.primaryArtifactShortcutTarget()).toBe(firstArtifact);
    expect(result.current.primaryArtifactShortcutTarget()).toBe(firstArtifact);
  });

  it("queues the workflow output path as composer context", () => {
    const queueComposerDraft = vi.fn();
    const workflow = {
      artifacts: [{ filePath: "/out/x.md" }],
      artifactPaths: [],
    } as unknown as WorkflowRunRecord;
    const { result } = renderHook(() => useArtifactActions(makeInputs({ queueComposerDraft })));
    result.current.queueWorkflowOutputContext(workflow);
    expect(queueComposerDraft).toHaveBeenCalledWith(
      'Use the workspace file "/out/x.md" as context for the next action.',
    );
  });
});