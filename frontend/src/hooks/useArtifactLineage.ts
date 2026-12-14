import { compareWorkflowRunsNewestFirst, workflowFamilyRootIdentity } from "../components/cockpit/workflowRunHelpers";
import type { ArtifactRecord, WorkflowRunRecord } from "../components/cockpit/inspector";
import type { ArtifactLineageResolution } from "../components/cockpit/cockpitViewTypes";
import type { WorkflowRuns } from "./useWorkflowRuns";

export interface ArtifactLineageInputs {
  wfRuns: WorkflowRuns;
}

export interface ArtifactLineage {
  workflowsForArtifactRecord: (artifact: ArtifactRecord) => WorkflowRunRecord[];
  resolveArtifactLineage: (artifact: ArtifactRecord | null | undefined) => ArtifactLineageResolution;
  artifactSourceWorkflow: (artifact: ArtifactRecord | null | undefined) => WorkflowRunRecord | null;
}

export function useArtifactLineage({ wfRuns }: ArtifactLineageInputs): ArtifactLineage {

  function workflowsForArtifactRecord(artifact: ArtifactRecord): WorkflowRunRecord[] {
    const seen = new Set<string>();
    return wfRuns.artifactLineageRunsWithArtifacts
      .map((workflow) => wfRuns.resolveWorkflowRun(workflow))
      .map((workflow) => {
        const exactArtifact = workflow.artifacts.some((entry) => entry.id === artifact.id);
        const sessionPathMatch = workflow.artifacts.some((entry) => (
          entry.filePath === artifact.filePath
          && (entry.sessionId ?? workflow.sessionId ?? null) === (artifact.sessionId ?? null)
        ));
        const sessionArtifactPathMatch = workflow.artifactPaths.includes(artifact.filePath)
          && (workflow.sessionId ?? null) === (artifact.sessionId ?? null);
        const score = exactArtifact ? 3 : sessionPathMatch ? 2 : sessionArtifactPathMatch ? 1 : 0;
        return { workflow, score };
      })
      .filter((entry) => entry.score > 0)
      .filter((workflow) => {
        const key = workflow.workflow.runIdentity ?? workflow.workflow.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .sort((left, right) => right.score - left.score || compareWorkflowRunsNewestFirst(left.workflow, right.workflow))
      .map((entry) => entry.workflow);
  }

  function resolveArtifactLineage(artifact: ArtifactRecord | null | undefined): ArtifactLineageResolution {
    if (!artifact) {
      return {
        sourceWorkflow: null,
        candidateWorkflows: [],
        ambiguous: false,
        unresolvedReason: "unavailable",
      };
    }
    const candidates = workflowsForArtifactRecord(artifact);
    if (candidates.length === 0) {
      return {
        sourceWorkflow: null,
        candidateWorkflows: [],
        ambiguous: false,
        unresolvedReason: "unavailable",
      };
    }
    const candidateFamilies = new Set(candidates.map((workflow) => workflowFamilyRootIdentity(workflow)));
    if (candidateFamilies.size === 1) {
      return {
        sourceWorkflow: candidates[0] ?? null,
        candidateWorkflows: candidates,
        ambiguous: false,
        unresolvedReason: null,
      };
    }
    if (candidates.length > 1) {
      return {
        sourceWorkflow: null,
        candidateWorkflows: candidates,
        ambiguous: true,
        unresolvedReason: "ambiguous",
      };
    }
    return {
      sourceWorkflow: candidates[0] ?? null,
      candidateWorkflows: candidates,
      ambiguous: false,
      unresolvedReason: null,
    };
  }

  function artifactSourceWorkflow(artifact: ArtifactRecord | null | undefined): WorkflowRunRecord | null {
    return resolveArtifactLineage(artifact).sourceWorkflow;
  }

  return {
    workflowsForArtifactRecord,
    resolveArtifactLineage,
    artifactSourceWorkflow,
  };
}
