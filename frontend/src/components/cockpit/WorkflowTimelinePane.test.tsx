import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { normalizeWorkflowRun } from "./cockpitViewShared";
import { WorkflowTimelinePane, type WorkflowTimelineActions, type WorkflowTimelinePaneProps } from "./WorkflowTimelinePane";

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
