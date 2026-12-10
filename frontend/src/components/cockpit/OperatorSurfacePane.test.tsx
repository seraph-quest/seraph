import { useState } from "react";
import { fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  OperatorSurfacePane,
  useLatestCallbacks,
  useOperatorSurfaceState,
  type OperatorSurfaceActions,
  type OperatorSurfacePaneProps,
  type OperatorSurfaceState,
} from "./OperatorSurfacePane";

function surfaceState(): OperatorSurfaceState {
  return {
    operatorControlPlane: null,
    setOperatorControlPlane: vi.fn(),
    operatorWorkflowOrchestration: null,
    setOperatorWorkflowOrchestration: vi.fn(),
    operatorBackgroundSessions: null,
    setOperatorBackgroundSessions: vi.fn(),
    operatorM5OperatingLayer: null,
    setOperatorM5OperatingLayer: vi.fn(),
    operatorM6MemorySuperiority: null,
    setOperatorM6MemorySuperiority: vi.fn(),
    operatorM7Cockpit: null,
    setOperatorM7Cockpit: vi.fn(),
    operatorEngineeringMemory: null,
    setOperatorEngineeringMemory: vi.fn(),
    operatorContinuityGraph: null,
    setOperatorContinuityGraph: vi.fn(),
    browserWorkbenchUrl: "",
    setBrowserWorkbenchUrl: vi.fn(),
    browserWorkbenchProvider: "",
    setBrowserWorkbenchProvider: vi.fn(),
    browserWorkbenchCapture: "extract",
    setBrowserWorkbenchCapture: vi.fn(),
  };
}

function paneProps(renderDeepLoadState: OperatorSurfacePaneProps["renderDeepLoadState"]): OperatorSurfacePaneProps {
  const actionStubs = new Map<string, ReturnType<typeof vi.fn>>();
  const actions = new Proxy({}, {
    get: (_target, key: string) => {
      if (!actionStubs.has(key)) actionStubs.set(key, vi.fn());
      return actionStubs.get(key);
    },
  }) as OperatorSurfaceActions;
  return {
    surfaceState: surfaceState(),
    actions,
    approvalActionDisabled: () => false,
    failedWorkflowStep: () => null,
    renderDeepLoadButton: () => null,
    renderDeepLoadState,
    workflowBestContinuationRun: () => null,
    workflowCanContinue: () => false,
    workflowLatestBranchRun: () => null,
    workflowLatestFailureContext: () => null,
    workflowPrimaryOutputPath: () => null,
    activitySummary: null,
    approvalMode: "unknown",
    artifacts: [],
    auditEvents: [],
    browserJournal: [],
    browserProviders: [],
    browserSessions: [],
    capabilityPackReadback: null,
    capabilityPackReadbackError: null,
    capabilityRecommendations: [],
    catalogItems: [],
    continuityPresenceSurfaces: null,
    doctorPlans: [],
    extensionPackages: [],
    guardianMemoryLiveControl: null,
    knownSessionIds: new Set<string>(),
    m7PrimaryWorkflow: null,
    marketplaceFlows: [],
    mcpPolicyMode: "unknown",
    mcpServers: [],
    operatorBenchmarkProof: null,
    operatorEvidenceEntries: [],
    operatorMacros: [],
    operatorRunbooks: [],
    operatorStatus: null,
    operatorTriageEntries: [],
    operatorWorkflowEntries: [],
    pendingApprovals: [],
    primaryApprovalTriageEntry: null,
    primaryEvidenceEntry: null,
    primaryWorkflowTriageEntry: null,
    runtimeReceipt: null,
    savedRunbooks: [],
    setOperatorStatus: vi.fn(),
    setPaletteOpen: vi.fn(),
    setRuntimeReceipt: vi.fn(),
    setSavedRunbooks: vi.fn(),
    setSelectedInspector: vi.fn(),
    setStudioOpen: vi.fn(),
    setStudioSelectedId: vi.fn(),
    skills: [],
    starterPacks: [],
    studioEntries: [],
    toolPolicyMode: "unknown",
    tools: [],
    workflowRunByIdentity: new Map(),
    workflowRunsWithArtifacts: [],
    workflows: [],
  };
}

describe("OperatorSurfacePane memo boundary", () => {
  it("re-renders with the new output when a render-time helper changes", () => {
    const first = vi.fn((pane: string) => `first ${pane}`);
    const props = paneProps(first);
    const { rerender } = render(<OperatorSurfacePane {...props} />);
    const benchmark = () => within(screen.getByRole("region", { name: "Benchmark proof" }));
    expect(benchmark().getByText("first benchmark")).toBeInTheDocument();

    const second = vi.fn((pane: string) => `second ${pane}`);
    rerender(<OperatorSurfacePane {...props} renderDeepLoadState={second} />);

    expect(benchmark().getByText("second benchmark")).toBeInTheDocument();
    expect(benchmark().queryByText("first benchmark")).not.toBeInTheDocument();
  });

  it("does not re-render for an unrelated parent update", () => {
    const renderDeepLoadState = vi.fn((pane: string) => `state ${pane}`);
    const props = paneProps(renderDeepLoadState);
    function Parent() {
      const [ticks, setTicks] = useState(0);
      return (
        <>
          <button type="button" onClick={() => setTicks((value) => value + 1)}>tick {ticks}</button>
          <OperatorSurfacePane {...props} />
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

describe("useLatestCallbacks", () => {
  it("keeps each wrapper stable across renders and calls the latest callback", () => {
    const first = vi.fn((value: string) => `first ${value}`);
    const second = vi.fn((value: string) => `second ${value}`);
    const { result, rerender } = renderHook(
      ({ run }: { run: (value: string) => string }) => useLatestCallbacks({ run }),
      { initialProps: { run: first } },
    );
    const initial = result.current;

    rerender({ run: second });

    expect(result.current).toBe(initial);
    expect(result.current.run).toBe(initial.run);
    expect(result.current.run("call")).toBe("second call");
    expect(second).toHaveBeenCalledWith("call");
    expect(first).not.toHaveBeenCalled();
  });

  // RTL's rerender flushes effects inside act, so this proves the latest callback is
  // reached after an update; it does not by itself prove the commit-phase timing.
  it("calls the new callback, not the old one, on a click after the rerender", () => {
    function Button({ onPress }: { onPress: () => void }) {
      const { onPress: stablePress } = useLatestCallbacks({ onPress });
      return <button type="button" onClick={() => stablePress()}>press</button>;
    }
    const first = vi.fn();
    const second = vi.fn();
    const { rerender } = render(<Button onPress={first} />);

    rerender(<Button onPress={second} />);
    fireEvent.click(screen.getByRole("button", { name: "press" }));

    expect(second).toHaveBeenCalledTimes(1);
    expect(first).not.toHaveBeenCalled();
  });
});

describe("useOperatorSurfaceState", () => {
  it("keeps the same object until a value changes", () => {
    const { result, rerender } = renderHook(() => useOperatorSurfaceState());
    const initial = result.current;

    rerender();

    expect(result.current).toBe(initial);
    expect(initial.operatorControlPlane).toBeNull();
    expect(initial.browserWorkbenchCapture).toBe("extract");
  });
});
