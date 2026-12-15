import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { useWorkflowRuns, type WorkflowRunsInputs } from "./useWorkflowRuns";
import type { CockpitFetchResult, OperatorAuthState, PendingApproval } from "../components/cockpit/cockpitViewTypes";
import type { DeepPaneKey, DeepPaneLoadState } from "../components/cockpit/cockpitViewTypes";
import type { ArtifactRecord, WorkflowRunRecord, WorkflowStepRecord } from "../components/cockpit/inspector";

function workflowRun(overrides: Partial<WorkflowRunRecord> = {}): WorkflowRunRecord {
  return {
    id: "run-1",
    toolName: "review",
    workflowName: "review-workflow",
    sessionId: "session-1",
    status: "succeeded",
    startedAt: "2026-12-01T09:00:00Z",
    updatedAt: "2026-12-01T09:05:00Z",
    summary: "Review succeeded",
    stepTools: ["review"],
    artifactPaths: [],
    continuedErrorSteps: [],
    artifacts: [],
    ...overrides,
  };
}

function stepRecord(overrides: Partial<WorkflowStepRecord> = {}): WorkflowStepRecord {
  return {
    id: "step-1",
    index: 0,
    tool: "review",
    status: "succeeded",
    artifactPaths: [],
    ...overrides,
  } as WorkflowStepRecord;
}

const idleDeepPanes = Object.fromEntries(
  ["presence", "activity", "workflows", "control_plane", "workflow_orchestration", "background",
    "m5", "m6", "m7", "guardian_memory", "benchmark", "m8"].map((key) => [key, "idle"]),
) as Record<DeepPaneKey, DeepPaneLoadState>;

const authenticatedOperator: OperatorAuthState = {
  status: "authenticated",
  principalId: "operator:harness",
  sessionId: "session-1",
  expiresAt: null,
};

function makeInputs(overrides: Partial<WorkflowRunsInputs> = {}): WorkflowRunsInputs {
  return {
    artifacts: [],
    workflows: [],
    sessionId: "session-1",
    approvalLoadState: "ready",
    operatorAuth: authenticatedOperator,
    activeGoalsForCockpit: [],
    currentGoal: null,
    currentGoalLoop: null,
    latestGoalReceipt: null,
    deepPaneLoadState: idleDeepPanes,
    approvalForWorkflow: vi.fn(() => null),
    fetchCockpitJson: vi.fn(async () => ({ ok: false, payload: null })),
    fetchCockpitBatch: vi.fn(async () => []),
    updateDeepPaneState: vi.fn(),
    markDeepPaneLoaded: vi.fn(),
    setSelectedInspector: vi.fn(),
    setOperatorStatus: vi.fn(),
    queueComposerDraft: vi.fn(),
    queueThreadDraft: vi.fn(async () => {}),
    ...overrides,
  };
}

function rawRun(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "run-1",
    run_identity: "identity-1",
    session_id: "session-1",
    tool_name: "review",
    workflow_name: "review-workflow",
    status: "succeeded",
    started_at: "2026-12-01T09:00:00Z",
    updated_at: "2026-12-01T09:05:00Z",
    summary: "Review succeeded",
    step_tools: ["review"],
    artifact_paths: [],
    continued_error_steps: [],
    ...overrides,
  };
}

function loaderInputs(
  runsBySession: Record<string, Record<string, unknown>[]>,
  lineageRuns: Record<string, unknown>[] = [],
): WorkflowRunsInputs {
  const fetchCockpitJson = vi.fn(async (url: string): Promise<CockpitFetchResult> => {
    const match = url.match(/session_id=([^&]+)/);
    const key = match ? decodeURIComponent(match[1]) : "__lineage__";
    const runs = key === "__lineage__" ? lineageRuns : runsBySession[key] ?? [];
    return { ok: true, payload: { runs }, status: 200 };
  });
  const fetchCockpitBatch = vi.fn(
    async (requests: Array<() => Promise<CockpitFetchResult>>): Promise<CockpitFetchResult[]> =>
      Promise.all(requests.map((request) => request())),
  );
  return {
    ...makeInputs(),
    fetchCockpitJson,
    fetchCockpitBatch,
  };
}

describe("useWorkflowRuns", () => {
  it("loads session runs and resolves them through the identity index", async () => {
    const { result } = renderHook(() => useWorkflowRuns(
      loaderInputs({ "session-1": [rawRun()] }),
    ));
    await act(async () => {
      await result.current.loadWorkflowRuns();
    });
    const loaded = result.current.workflowRuns;
    expect(loaded).toHaveLength(1);
    expect(loaded[0].runIdentity).toBe("identity-1");
    // A different object carrying the same identity resolves to the indexed record.
    const copy = { ...loaded[0] };
    expect(result.current.resolveWorkflowRun(copy)).toBe(result.current.workflowRunById.get("run-1"));
    expect(result.current.workflowRunById.get("run-1")?.runIdentity).toBe("identity-1");
    // An unknown record resolves to itself.
    const unknown = workflowRun({ id: "unknown" });
    expect(result.current.resolveWorkflowRun(unknown)).toBe(unknown);
  });

  it("groups child, family and ancestor runs from the loaded indexes", async () => {
    const parent = rawRun({ id: "run-p", run_identity: "identity-p", parent_run_identity: null, root_run_identity: "root-1" });
    const child = rawRun({ id: "run-c", run_identity: "identity-c", parent_run_identity: "identity-p", root_run_identity: "root-1" });
    const grandchild = rawRun({ id: "run-g", run_identity: "identity-g", parent_run_identity: "identity-c", root_run_identity: "root-1" });
    const { result } = renderHook(() => useWorkflowRuns(
      loaderInputs({ "session-1": [parent, child, grandchild] }),
    ));
    await act(async () => {
      await result.current.loadWorkflowRuns();
    });
    const byIdentity = new Map(result.current.workflowRunByIdentity);
    const parentRun = byIdentity.get("identity-p")!;
    const childRun = byIdentity.get("identity-c")!;
    const grandchildRun = byIdentity.get("identity-g")!;
    expect(result.current.workflowChildRuns(parentRun).map((run) => run.id)).toEqual(["run-c"]);
    expect(result.current.workflowPeerRuns(childRun)).toEqual([]);
    expect(result.current.workflowFamilyRuns(parentRun).map((run) => run.id).sort()).toEqual(["run-c", "run-g", "run-p"]);
    expect(result.current.workflowAncestorRuns(grandchildRun).map((run) => run.id)).toEqual(["run-c", "run-p"]);
    expect(result.current.workflowLatestBranchRun(parentRun)?.id).toBe("run-c");
  });

  it("labels supervision state from run status and checkpoint context", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    expect(result.current.workflowSupervisionLabel(workflowRun({ status: "running" }))).toBe("live run");
    expect(result.current.workflowSupervisionLabel(workflowRun({ status: "awaiting_approval" }))).toBe("awaiting approval");
    expect(result.current.workflowSupervisionLabel(workflowRun({ status: "succeeded" }))).toBe("completed");
    expect(result.current.workflowSupervisionLabel(
      workflowRun({ status: "degraded", checkpointContextAvailable: true }),
    )).toBe("recovery ready");
    expect(result.current.workflowSupervisionLabel(
      workflowRun({ status: "failed", continuedErrorSteps: ["step-1"] }),
    )).toBe("rerun only");
    expect(result.current.workflowSupervisionLabel(workflowRun({ status: "denied" }))).toBe("denied");
  });

  it("reports approval-gated supervision when approvals are pending", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    expect(result.current.workflowSupervisionLabel(
      workflowRun({ status: "running", pendingApprovalCount: 1 }),
    )).toBe("approval gate");
  });

  it("finds the first non-succeeded step as the failed step", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    const failed = stepRecord({ id: "step-2", status: "failed" });
    const run = workflowRun({
      stepRecords: [stepRecord({ id: "step-1", status: "succeeded" }), failed],
    });
    expect(result.current.failedWorkflowStep(run)).toBe(failed);
    expect(result.current.failedWorkflowStep(workflowRun())).toBeNull();
  });

  it("reports the primary output path from artifacts then artifact paths", () => {
    const artifact = { id: "a1", filePath: "out/result.txt" } as ArtifactRecord;
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    expect(result.current.workflowPrimaryOutputPath(workflowRun({ artifacts: [artifact] }))).toBe("out/result.txt");
    expect(result.current.workflowPrimaryOutputPath(workflowRun({ artifactPaths: ["out/fallback.txt"] }))).toBe("out/fallback.txt");
    expect(result.current.workflowPrimaryOutputPath(null)).toBeNull();
  });

  it("allows continuation when an attached approval carries a resume message", () => {
    const approval = { id: "approval-1", resume_message: "Resume the review." } as PendingApproval;
    const { result } = renderHook(() => useWorkflowRuns(
      makeInputs({ approvalForWorkflow: vi.fn(() => approval) }),
    ));
    expect(result.current.workflowCanContinue(workflowRun({ threadId: "thread-1" }))).toBe(true);
    expect(result.current.workflowCanContinue(workflowRun({ sessionId: null, threadId: null }))).toBe(false);
  });

  it("blocks recovery authority for missing workflow identity", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    const authority = result.current.workflowRecoveryAuthority(null);
    expect(authority.allowed).toBe(false);
    expect(authority.reason).toBe("workflow identity is unavailable");
  });

  it("blocks recovery authority when the operator session is unavailable", () => {
    const { result } = renderHook(() => useWorkflowRuns(
      makeInputs({ operatorAuth: { status: "degraded", principalId: null, sessionId: null, expiresAt: null } }),
    ));
    const authority = result.current.workflowRecoveryAuthority(workflowRun({ runIdentity: "identity-1" }));
    expect(authority.allowed).toBe(false);
    expect(authority.reason).toBe("operator authority is unavailable");
  });

  it("blocks recovery authority when the workflow session does not match the operator", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    const authority = result.current.workflowRecoveryAuthority(
      workflowRun({ runIdentity: "identity-1", sessionId: "other-session" }),
    );
    expect(authority.allowed).toBe(false);
    expect(authority.reason).toBe("workflow conversation or operator session does not match");
  });

  it("selects the resolved run in the inspector", () => {
    const setSelectedInspector = vi.fn();
    const { result } = renderHook(() => useWorkflowRuns(makeInputs({ setSelectedInspector })));
    result.current.inspectWorkflowRun(workflowRun({ id: "run-9" }));
    expect(setSelectedInspector).toHaveBeenCalledTimes(1);
    const selection = setSelectedInspector.mock.calls[0][0];
    expect(selection.kind).toBe("workflow");
    expect(selection.workflow.id).toBe("run-9");
    result.current.inspectWorkflowRun(null);
    expect(setSelectedInspector).toHaveBeenCalledTimes(1);
  });

  it("queues the output comparison draft through the composer", () => {
    const queueComposerDraft = vi.fn();
    const { result } = renderHook(() => useWorkflowRuns(makeInputs({ queueComposerDraft })));
    result.current.queueWorkflowOutputComparison(
      workflowRun({ artifacts: [{ id: "a1", filePath: "out/a.txt" } as ArtifactRecord] }),
      workflowRun({ artifacts: [{ id: "a2", filePath: "out/b.txt" } as ArtifactRecord] }),
    );
    expect(queueComposerDraft).toHaveBeenCalledTimes(1);
    const draft = queueComposerDraft.mock.calls[0][0] as string;
    expect(draft).toContain("out/a.txt");
    expect(draft).toContain("out/b.txt");
    // A missing output path never queues.
    result.current.queueWorkflowOutputComparison(null, workflowRun());
    expect(queueComposerDraft).toHaveBeenCalledTimes(1);
  });

  it("names the evidence-unavailable state per HTTP status", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    expect(result.current.boardWorkflowEvidenceUnavailable(401)).toContain("unavailable for the current authenticated session");
    expect(result.current.boardWorkflowEvidenceUnavailable(404)).toContain("unavailable for the current authenticated session");
    expect(result.current.boardWorkflowEvidenceUnavailable(500)).toContain("Workflow evidence could not be loaded");
    expect(result.current.boardWorkflowEvidenceUnavailable()).toContain("Workflow evidence could not be loaded");
  });

  it("builds the redirect draft from the resolved run state", () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    const draft = result.current.buildWorkflowRedirectDraft(
      workflowRun({ status: "degraded", summary: "Partially failed", threadContinueMessage: "keep going" }),
    );
    expect(draft).toContain("Redirect workflow \"review-workflow\"");
    expect(draft).toContain("Current status: degraded.");
    expect(draft).toContain("Current summary: Partially failed.");
    expect(draft).toContain("Keep the current thread continuity");
  });

  it("blocks the live resume plan and reports it when authority is unavailable", async () => {
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useWorkflowRuns(
      makeInputs({
        setOperatorStatus,
        operatorAuth: { status: "degraded", principalId: null, sessionId: null, expiresAt: null },
      }),
    ));
    await result.current.queueLiveWorkflowResumePlan(workflowRun({ runIdentity: "identity-1" }));
    expect(setOperatorStatus).toHaveBeenCalledWith(
      "Live recovery control blocked review-workflow: operator authority is unavailable.",
    );
  });

  it("returns no board-bound workflow when the evidence fetch fails", async () => {
    const { result } = renderHook(() => useWorkflowRuns(makeInputs()));
    const loaded = await result.current.loadBoardBoundWorkflowRun("job-1", "session-1", () => true);
    expect(loaded.job).toBeNull();
    expect(loaded.workflow).toBeNull();
  });
});
