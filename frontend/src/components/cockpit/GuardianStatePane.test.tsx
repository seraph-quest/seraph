import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { GuardianStatePane, type GuardianStateActions, type GuardianStatePaneProps } from "./GuardianStatePane";

function paneProps(renderDeepLoadState: GuardianStatePaneProps["renderDeepLoadState"]): GuardianStatePaneProps {
  const actionStubs = new Map<string, ReturnType<typeof vi.fn>>();
  const actions = new Proxy({}, {
    get: (_target, key: string) => {
      if (!actionStubs.has(key)) actionStubs.set(key, vi.fn());
      return actionStubs.get(key);
    },
  }) as GuardianStateActions;
  return {
    actions,
    renderDeepLoadButton: (pane, label, onClick) => (
      <button type="button" aria-label={`load ${label}`} data-pane={pane} onClick={onClick}>load</button>
    ),
    renderDeepLoadState,
    setFocusTaskId: vi.fn(),
    setQuestPanelOpen: vi.fn(),
    setSelectedInspector: vi.fn(),
    setSelectedGuardianCandidate: vi.fn(),
    refreshSelectedGuardianCandidate: vi.fn(),
    // The inbox section hides the embedded inbox panel, which would fetch on mount.
    activeSection: "inbox",
    advancedWorkspaceOpen: false,
    approvalAuthorityReady: false,
    approvalLoadState: "ready",
    attentionOwner: null,
    attentionOwnerKey: null,
    capacityInspection: null,
    capacityScope: "principal:session:undefined",
    githubConnectionLoaded: false,
    githubConnectionReady: false,
    githubFollowthrough: null,
    latestArtifact: null,
    observerState: null,
    operatorAuth: { status: "authenticated", principalId: "principal", sessionId: "session", expiresAt: null },
    operatorGuardianState: null,
    operatorM8GuardianBrain: null,
    outcomeApproval: null,
    outcomeApprovalSummary: null,
    outcomeCheckpoint: null,
    outcomeEvidence: {
      state: "empty",
      label: "No artifact receipt",
      summary: "No artifact receipt is available in the current audit window.",
      source: "audit endpoint",
      provenance: null,
      handle: null,
    },
    outcomeFailedStep: null,
    outcomeGoal: null,
    outcomeResult: {
      state: "empty",
      label: "No outcome receipt",
      summary: "The goal loop endpoint has not supplied a backend outcome receipt.",
      source: "goal loop endpoint",
      execution: "unknown",
      verification: "unknown",
      usefulness: "unknown",
      learning: "unknown",
    },
    outcomeRoute: { state: "partial_metadata", provider: "unknown", model: "unknown", route: "unknown" },
    outcomeWork: null,
    outcomeWorkflow: null,
    recoveryAuthorityReady: false,
    selectedGuardianCandidate: null,
    workflowLoadState: "idle",
  };
}

describe("GuardianStatePane", () => {
  it("renders the guardian state fallbacks and routes the proof controls to the actions", () => {
    const props = paneProps((pane) => `state ${pane}`);
    render(<GuardianStatePane {...props} />);

    expect(screen.getByText("state benchmark · state m8")).toBeInTheDocument();
    expect(screen.getByText("No guardian focus synthesized yet.")).toBeInTheDocument();
    expect(screen.getByText("M8 guardian-brain receipts pending.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "load guardian proof" }));
    fireEvent.click(screen.getByRole("button", { name: "load M8 guardian brain" }));

    expect(props.actions.loadBenchmarkProof).toHaveBeenCalledTimes(1);
    expect(props.actions.loadM8GuardianBrain).toHaveBeenCalledTimes(1);
  });

  it("re-renders with the new output when a render-time helper changes", () => {
    const props = paneProps((pane) => `first ${pane}`);
    const { rerender } = render(<GuardianStatePane {...props} />);
    expect(screen.getByText("first benchmark · first m8")).toBeInTheDocument();

    rerender(<GuardianStatePane {...props} renderDeepLoadState={(pane) => `second ${pane}`} />);

    expect(screen.getByText("second benchmark · second m8")).toBeInTheDocument();
    expect(screen.queryByText("first benchmark · first m8")).not.toBeInTheDocument();
  });

  it("does not re-render for an unrelated parent update", () => {
    const renderDeepLoadState = vi.fn((pane: string) => `state ${pane}`);
    const props = paneProps(renderDeepLoadState);
    function Parent() {
      const [ticks, setTicks] = useState(0);
      return (
        <>
          <button type="button" onClick={() => setTicks((value) => value + 1)}>tick {ticks}</button>
          <GuardianStatePane {...props} />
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
