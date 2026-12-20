import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { useArtifactLineage } from "./useArtifactLineage";
import type { ArtifactRecord, WorkflowRunRecord } from "../components/cockpit/inspector";
import type { WorkflowRuns } from "./useWorkflowRuns";

function artifact(id: string, filePath: string, sessionId: string | null): ArtifactRecord {
  return { id, filePath, sessionId } as unknown as ArtifactRecord;
}

function workflowRun(
  id: string,
  runIdentity: string,
  artifactId: string,
  filePath: string,
  sessionId: string | null,
): WorkflowRunRecord {
  return {
    id,
    runIdentity,
    workflowName: `workflow-${id}`,
    sessionId,
    updatedAt: "2026-12-01T00:00:00Z",
    artifacts: [{ id: artifactId, filePath, sessionId }],
    artifactPaths: [filePath],
    workflow: { id: `definition-${id}`, runIdentity: `definition-${id}` },
  } as unknown as WorkflowRunRecord;
}

function makeWfRuns(workflows: WorkflowRunRecord[]): WorkflowRuns {
  return {
    artifactLineageRunsWithArtifacts: workflows,
    resolveWorkflowRun: (workflow: WorkflowRunRecord) => workflow,
  } as unknown as WorkflowRuns;
}

describe("useArtifactLineage", () => {
  it("reports an unavailable lineage when no artifact is selected", () => {
    const { result } = renderHook(() => useArtifactLineage({ wfRuns: makeWfRuns([]) }));
    expect(result.current.resolveArtifactLineage(null)).toEqual({
      sourceWorkflow: null,
      candidateWorkflows: [],
      ambiguous: false,
      unresolvedReason: "unavailable",
    });
    expect(result.current.artifactSourceWorkflow(null)).toBeNull();
    expect(result.current.workflowsForArtifactRecord(artifact("a1", "/out/a.md", "s1"))).toEqual([]);
  });

  it("resolves an exact artifact match to its single source workflow", () => {
    const workflow = workflowRun("run1", "run1-identity", "a1", "/out/report.md", "s1");
    const { result } = renderHook(() => useArtifactLineage({ wfRuns: makeWfRuns([workflow]) }));
    const selected = artifact("a1", "/out/report.md", "s1");
    const lineage = result.current.resolveArtifactLineage(selected);
    expect(lineage.sourceWorkflow).toBe(workflow);
    expect(lineage.candidateWorkflows).toEqual([workflow]);
    expect(lineage.ambiguous).toBe(false);
    expect(lineage.unresolvedReason).toBeNull();
    expect(result.current.artifactSourceWorkflow(selected)).toBe(workflow);
  });
});