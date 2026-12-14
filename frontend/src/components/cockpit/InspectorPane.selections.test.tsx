import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { InspectorPane, type InspectorPaneProps } from "./InspectorPane";
import type { PendingApproval } from "./cockpitViewTypes";
import type { BoardArtifactRecord } from "./boardBoundResults";
import type { WorkflowRunRecord } from "./inspector";
import type { Approvals } from "../../hooks/useApprovals";
import type { ArtifactActions } from "../../hooks/useArtifactActions";
import type { ArtifactLineage } from "../../hooks/useArtifactLineage";
import type { CapabilityActions } from "../../hooks/useCapabilityActions";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { ExtensionStudioState } from "../../hooks/useExtensionStudio";
import type { WorkflowRuns } from "../../hooks/useWorkflowRuns";

// The pane only reads a few members of each hook object. Members a case does not name answer
// with an empty list, which is what the hooks return when there is nothing related to show.
function stub<T>(members: Record<string, unknown>): T {
  return new Proxy(members, {
    get(target, key) {
      if (typeof key === "string" && key in target) return target[key];
      return () => [];
    },
  }) as unknown as T;
}

const workflowRun: WorkflowRunRecord = {
  id: "run-weekly-digest",
  toolName: "workflow_weekly_digest",
  workflowName: "weekly-digest",
  sessionId: "session-1",
  status: "failed",
  startedAt: "2026-12-14T09:00:00Z",
  updatedAt: "2026-12-14T09:05:00Z",
  summary: "Weekly digest stopped at the summarize step",
  stepTools: ["read_file", "summarize"],
  artifactPaths: ["notes/digest.md"],
  continuedErrorSteps: [],
  artifacts: [],
  replayAllowed: false,
  replayBlockReason: "approval_context_changed",
};

const artifact: BoardArtifactRecord = {
  id: "artifact-digest",
  source: "workflow_weekly_digest",
  filePath: "notes/digest.md",
  sessionId: "session-1",
  createdAt: "2026-12-14T09:05:00Z",
  summary: "Digest draft for the week",
  artifactType: "markdown",
  contentSha256: "abc123",
};

const approval: PendingApproval = {
  id: "approval-shell",
  session_id: "session-1",
  thread_label: "Release prep",
  tool_name: "shell_execute",
  risk_level: "high",
  status: "pending",
  summary: "Run the release script",
  created_at: "2026-12-14T09:10:00Z",
};

function props(overrides: Partial<InspectorPaneProps>): InspectorPaneProps {
  return {
    wfRuns: stub<WorkflowRuns>({
      resolveWorkflowRun: (workflow: WorkflowRunRecord) => workflow,
      workflowRecoveryAuthority: () => ({ allowed: false, reason: "locked", workflow: null, approval: null }),
      workflowLatestBranchRun: () => null,
      workflowBestContinuationRun: () => null,
      workflowSupervisionLabel: () => "needs repair",
      workflowCanContinue: () => false,
      failedWorkflowStep: () => null,
      workflowPrimaryOutputPath: () => null,
      workflowLatestFailureContext: () => null,
      workflowOwnFailureContext: () => null,
      workflowRunByIdentity: new Map(),
      workflowDefinitionByName: new Map(),
    }),
    approvals: stub<Approvals>({
      approvalForWorkflow: () => null,
      approvalState: {},
      approvalActionAllowed: () => false,
      approvalActionDisabled: () => true,
      handleApprovalDecision: vi.fn(),
    }),
    studio: stub<ExtensionStudioState>({
      studioEntryForWorkflowRun: () => null,
      studioBusy: false,
    }),
    capActions: stub<CapabilityActions>({}),
    cockpitData: stub<CockpitData>({
      auditEvents: [],
      operatorAuth: { sessionId: "operator-session", expiresAt: null },
    }),
    artifactActions: stub<ArtifactActions>({
      artifactLatestFailureContext: () => null,
      artifactSourceOutputSurfaceTypes: () => undefined,
    }),
    artifactLineage: stub<ArtifactLineage>({
      resolveArtifactLineage: () => ({
        sourceWorkflow: null,
        candidateWorkflows: [],
        ambiguous: false,
        unresolvedReason: "unavailable",
      }),
    }),
    selectedInspector: null,
    setSelectedInspector: vi.fn(),
    feedbackState: {},
    partialReceiptElement: { current: null },
    renderWorkflowCheckpointControls: () => null,
    renderWorkflowRecoveryControls: () => null,
    queueComposerDraft: vi.fn(),
    queueArtifactWorkflowDraft: vi.fn(),
    openThread: vi.fn(async () => true),
    interventionsForWorkflow: () => [],
    setSettingsPanelOpen: vi.fn(),
    ...overrides,
  };
}

function inspector(container: HTMLElement) {
  const pane = container.querySelector<HTMLElement>(".cockpit-inspector");
  expect(pane).not.toBeNull();
  return within(pane ?? container);
}

describe("InspectorPane selections", () => {
  it("opens a workflow with its name, status and summary", () => {
    const { container } = render(
      <InspectorPane {...props({ selectedInspector: { kind: "workflow", workflow: workflowRun } })} />,
    );
    const pane = inspector(container);
    expect(pane.getAllByText("weekly-digest").length).toBeGreaterThan(0);
    expect(pane.getByText("failed · 0 artifacts")).toBeInTheDocument();
    expect(pane.getByText("Weekly digest stopped at the summarize step")).toBeInTheDocument();
    expect(screen.queryByText("Pick a run, approval, event or recent result and its details appear here.")).toBeNull();
  });

  it("opens an artifact with its path, source and summary", () => {
    const { container } = render(
      <InspectorPane {...props({ selectedInspector: { kind: "artifact", artifact } })} />,
    );
    const pane = inspector(container);
    expect(pane.getAllByText("notes/digest.md").length).toBeGreaterThan(0);
    expect(pane.getAllByText("workflow_weekly_digest").length).toBeGreaterThan(0);
    expect(pane.getByText("Digest draft for the week")).toBeInTheDocument();
  });

  it("opens an approval with its tool, risk and redacted request", () => {
    const { container } = render(
      <InspectorPane {...props({ selectedInspector: { kind: "approval", approval } })} />,
    );
    const pane = inspector(container);
    expect(pane.getAllByText("shell_execute").length).toBeGreaterThan(0);
    expect(pane.getByText("high approval")).toBeInTheDocument();
    expect(pane.getByText("approval request · Run the release script")).toBeInTheDocument();
  });
});
