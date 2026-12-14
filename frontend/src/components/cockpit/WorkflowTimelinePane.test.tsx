import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { normalizeWorkflowRun } from "./cockpitViewShared";
import { WorkflowTimelinePane, type WorkflowTimelineActions, type WorkflowTimelinePaneProps } from "./WorkflowTimelinePane";
import type { ExtensionStudioEntry, PendingApproval } from "./cockpitViewTypes";

const failedRun = normalizeWorkflowRun({
  id: "run-1",
  workflow_name: "Daily brief",
  status: "failed",
  summary: "Brief failed at fetch",
  updated_at: "2026-12-01T09:00:00Z",
  session_id: "session-1",
  risk_level: "low",
  artifact_paths: ["notes/brief.md"],
  step_records: [
    { id: "fetch", index: 0, tool: "web_search", status: "failed", error_summary: "timeout" },
  ],
});

function paneProps(overrides: Partial<WorkflowTimelinePaneProps> = {}): WorkflowTimelinePaneProps {
  const actionStubs = new Map<string, ReturnType<typeof vi.fn>>();
  const actions = new Proxy({}, {
    get: (_target, key: string) => {
      if (!actionStubs.has(key)) actionStubs.set(key, vi.fn());
      return actionStubs.get(key);
    },
  }) as WorkflowTimelineActions;
  return {
    actions,
    approvalActionDisabled: () => false,
    approvalForWorkflow: () => null,
    failedWorkflowStep: (workflow) => workflow.stepRecords?.find((step) => step.status !== "succeeded") ?? null,
    interventionsForWorkflow: () => [],
    renderDeepLoadButton: (pane, label, onClick) => (
      <button type="button" aria-label={`load ${label}`} data-pane={pane} onClick={onClick}>load</button>
    ),
    renderDeepLoadState: (pane) => `state ${pane}`,
    studioEntryForWorkflowRun: () => null,
    workflowBranchDebugSummary: () => [],
    workflowChildRuns: () => [],
    workflowHistorySummary: () => [],
    workflowLatestBranchRun: () => null,
    workflowRecoveryAuthority: (workflow) => ({ allowed: false, reason: "test", workflow: workflow ?? null, approval: null }),
    workflowStepFocusRecords: () => [],
    workflowSupervisionLabel: () => "first label",
    workflowSupervisionSummary: () => [],
    selectedInspector: null,
    sessionTitleById: {},
    workflowRunsWithArtifacts: [failedRun],
    ...overrides,
  };
}

describe("WorkflowTimelinePane", () => {
  it("renders a workflow row from fixture data", () => {
    render(<WorkflowTimelinePane {...paneProps()} />);

    expect(screen.getByText("state workflows")).toBeInTheDocument();
    expect(screen.getByText("Daily brief")).toBeInTheDocument();
    expect(screen.getByText("Brief failed at fetch")).toBeInTheDocument();
    expect(screen.getByText(/supervision first label/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Plan rerun" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Use failure context" })).toBeEnabled();
    expect(screen.queryByText("No recent workflow executions in the current audit window.")).not.toBeInTheDocument();
  });

  it("shows the empty state without workflow runs", () => {
    render(<WorkflowTimelinePane {...paneProps({ workflowRunsWithArtifacts: [] })} />);

    expect(screen.getByText("No recent workflow executions in the current audit window.")).toBeInTheDocument();
  });

  it("routes row actions to the actions", () => {
    const props = paneProps();
    render(<WorkflowTimelinePane {...props} />);

    fireEvent.click(screen.getByRole("button", { name: "load workflow runs" }));
    fireEvent.click(screen.getByRole("button", { name: /Daily brief/ }));
    fireEvent.click(screen.getByRole("button", { name: "Use failure context" }));
    fireEvent.click(screen.getByRole("button", { name: "Use latest output" }));
    fireEvent.click(screen.getByRole("button", { name: "Open Thread" }));

    expect(props.actions.loadWorkflowRuns).toHaveBeenCalledTimes(1);
    expect(props.actions.inspectWorkflowRun).toHaveBeenCalledWith(failedRun);
    expect(props.actions.queueWorkflowStepContext).toHaveBeenCalledWith(failedRun, failedRun.stepRecords?.[0]);
    expect(props.actions.queueWorkflowOutputContext).toHaveBeenCalledWith(failedRun);
    expect(props.actions.openThread).toHaveBeenCalledWith("session-1");
  });

  it("routes the approval, continue, replay, repair, studio and branch controls", () => {
    const run = normalizeWorkflowRun({
      id: "run-2",
      workflow_name: "Weekly digest",
      status: "failed",
      summary: "Digest failed at compile",
      updated_at: "2026-12-01T09:00:00Z",
      session_id: "session-2",
      run_identity: "identity-2",
      thread_continue_message: "Continue the digest",
      replay_draft: "Replay the digest",
      retry_from_step_draft: "Retry the compile step",
      resume_from_step: "compile",
      step_records: [
        {
          id: "compile",
          index: 0,
          tool: "build",
          status: "failed",
          recovery_actions: [{ type: "toggle_workflow", label: "Re-enable digest" }],
        },
      ],
    });
    const branchRun = normalizeWorkflowRun({ id: "run-3", workflow_name: "Weekly digest branch", status: "running" });
    const approval: PendingApproval = {
      id: "approval-1",
      tool_name: "build",
      risk_level: "medium",
      status: "pending",
      summary: "Approve the digest build",
      created_at: "2026-12-01T09:00:00Z",
    };
    const studioEntry = { id: "studio-1", entityType: "workflow_definition", name: "Weekly digest" } as ExtensionStudioEntry;
    const props = paneProps({
      approvalForWorkflow: () => approval,
      studioEntryForWorkflowRun: () => studioEntry,
      workflowLatestBranchRun: () => branchRun,
      workflowRecoveryAuthority: (workflow) => ({ allowed: true, reason: "", workflow: workflow ?? null, approval }),
      workflowRunsWithArtifacts: [run],
    });
    render(<WorkflowTimelinePane {...props} />);

    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Deny" }));
    fireEvent.click(screen.getByRole("button", { name: "Plan rerun" }));
    fireEvent.click(screen.getByRole("button", { name: "Retry step" }));
    fireEvent.click(screen.getByRole("button", { name: "Repair step" }));
    fireEvent.click(screen.getByRole("button", { name: "Studio" }));
    fireEvent.click(screen.getByRole("button", { name: "Open Latest Branch" }));

    expect(props.actions.continueWorkflowRun).toHaveBeenCalledWith(run);
    expect(props.actions.handleApprovalDecision).toHaveBeenNthCalledWith(1, approval, "approve");
    expect(props.actions.handleApprovalDecision).toHaveBeenNthCalledWith(2, approval, "deny");
    expect(props.actions.queueLiveWorkflowResumePlan).toHaveBeenNthCalledWith(1, run, {
      action: "replay",
      fallbackDraft: "Replay the digest",
      label: "Weekly digest",
    });
    expect(props.actions.queueLiveWorkflowResumePlan).toHaveBeenNthCalledWith(2, run, {
      action: "retry",
      stepId: "compile",
      fallbackDraft: "Retry the compile step",
      label: "Weekly digest",
    });
    expect(props.actions.runCapabilityActions).toHaveBeenCalledWith(
      [{ type: "toggle_workflow", label: "Re-enable digest" }],
      "Weekly digest compile",
      run,
    );
    expect(props.actions.openExtensionStudio).toHaveBeenCalledWith(studioEntry);
    expect(props.actions.inspectWorkflowRun).toHaveBeenCalledWith(branchRun);
  });

  it("shows the replay-blocked copy and routes Repair replay", () => {
    const blockedRun = normalizeWorkflowRun({
      id: "run-4",
      workflow_name: "Secret sync",
      status: "failed",
      summary: "Replay needs review",
      updated_at: "2026-12-01T09:00:00Z",
      replay_allowed: false,
      replay_block_reason: "pending_approval",
      replay_recommended_actions: [{ type: "toggle_workflow", label: "Re-enable sync" }],
    });
    const props = paneProps({
      workflowRecoveryAuthority: (workflow) => ({ allowed: true, reason: "", workflow: workflow ?? null, approval: null }),
      workflowRunsWithArtifacts: [blockedRun],
    });
    render(<WorkflowTimelinePane {...props} />);

    expect(screen.getByText("Replay blocked: pending approval")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Plan rerun" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Repair replay" }));

    expect(props.actions.repairWorkflowReplay).toHaveBeenCalledWith(blockedRun);
  });

  it("marks the row of the inspected workflow active", () => {
    const { rerender } = render(<WorkflowTimelinePane {...paneProps()} />);
    expect(screen.getByRole("button", { name: /Daily brief/ })).not.toHaveClass("active");

    rerender(<WorkflowTimelinePane {...paneProps({ selectedInspector: { kind: "workflow", workflow: failedRun } })} />);

    expect(screen.getByRole("button", { name: /Daily brief/ })).toHaveClass("active");
  });

  it("re-renders with the new output when a render-time helper changes", () => {
    const props = paneProps();
    const { rerender } = render(<WorkflowTimelinePane {...props} />);
    expect(screen.getByText(/supervision first label/)).toBeInTheDocument();

    rerender(<WorkflowTimelinePane {...props} workflowSupervisionLabel={() => "second label"} />);

    expect(screen.getByText(/supervision second label/)).toBeInTheDocument();
    expect(screen.queryByText(/supervision first label/)).not.toBeInTheDocument();
  });

  it("does not re-render for an unrelated parent update", () => {
    const renderDeepLoadState = vi.fn((pane: string) => `state ${pane}`);
    const props = paneProps({ renderDeepLoadState });
    function Parent() {
      const [ticks, setTicks] = useState(0);
      return (
        <>
          <button type="button" onClick={() => setTicks((value) => value + 1)}>tick {ticks}</button>
          <WorkflowTimelinePane {...props} />
        </>
      );
    }
    render(<Parent />);
    const callsAfterMount = renderDeepLoadState.mock.calls.length;
    expect(callsAfterMount).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: "tick 0" }));

    expect(screen.getByRole("button", { name: "tick 1" })).toBeInTheDocument();
    expect(renderDeepLoadState).toHaveBeenCalledTimes(callsAfterMount);
  });
});
