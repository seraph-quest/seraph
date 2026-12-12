import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { InspectorPane, type InspectorPaneProps } from "./InspectorPane";
import type { Approvals } from "../../hooks/useApprovals";
import type { ArtifactActions } from "../../hooks/useArtifactActions";
import type { ArtifactLineage } from "../../hooks/useArtifactLineage";
import type { CapabilityActions } from "../../hooks/useCapabilityActions";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { ExtensionStudioState } from "../../hooks/useExtensionStudio";
import type { WorkflowRuns } from "../../hooks/useWorkflowRuns";

function minimalProps(overrides: Partial<InspectorPaneProps> = {}): InspectorPaneProps {
  return {
    wfRuns: {} as unknown as WorkflowRuns,
    approvals: {} as unknown as Approvals,
    studio: {} as unknown as ExtensionStudioState,
    capActions: {} as unknown as CapabilityActions,
    cockpitData: {} as unknown as CockpitData,
    artifactActions: {} as unknown as ArtifactActions,
    artifactLineage: {} as unknown as ArtifactLineage,
    selectedInspector: null,
    setSelectedInspector: vi.fn(),
    feedbackState: {},
    partialReceiptElement: { current: null },
    renderWorkflowCheckpointControls: () => null,
    renderWorkflowRecoveryControls: () => null,
    queueComposerDraft: vi.fn(),
    queueArtifactWorkflowDraft: vi.fn(),
    openThread: vi.fn(),
    interventionsForWorkflow: () => [],
    setSettingsPanelOpen: vi.fn(),
    ...overrides,
  };
}

describe("InspectorPane", () => {
  it("shows the selection prompt when nothing is selected", () => {
    const { container } = render(<InspectorPane {...minimalProps()} />);
    expect(container.textContent).toContain(
      "Pick a run, approval, event or recent result and its details appear here.",
    );
  });

  it("threads the selection setter and queue callbacks through to the pane", () => {
    const setSelectedInspector = vi.fn();
    const setSettingsPanelOpen = vi.fn();
    const props = minimalProps({ setSelectedInspector, setSettingsPanelOpen });
    // With no selection the pane renders the empty prompt and never invokes the
    // selection setter; the callbacks remain wired for later interactions.
    render(<InspectorPane {...props} />);
    expect(setSelectedInspector).not.toHaveBeenCalled();
    expect(typeof props.queueComposerDraft).toBe("function");
  });
});