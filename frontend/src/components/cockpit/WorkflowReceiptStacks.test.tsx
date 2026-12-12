import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { WorkflowReceiptStacks, type WorkflowReceiptStacksProps } from "./WorkflowReceiptStacks";
import { normalizeWorkflowRun } from "./cockpitViewShared";
import type { CapabilityAction, PendingApproval } from "./cockpitViewTypes";
import type { WorkflowInfo } from "../settings/workflowDraft";
import type { WorkflowRunRecord } from "./inspector";

function baseWorkflow(overrides: Record<string, unknown> = {}): WorkflowRunRecord {
  return normalizeWorkflowRun({
    id: "run-1",
    workflow_name: "Daily brief",
    status: "awaiting_approval",
    summary: "Brief waiting on approval",
    updated_at: "2026-12-01T09:00:00Z",
    session_id: "session-1",
    risk_level: "medium",
    ...overrides,
  });
}

function pendingApproval(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return {
    id: "approval-1",
    tool_name: "web_search",
    risk_level: "medium",
    status: "pending",
    summary: "Run the daily brief",
    created_at: "2026-12-01T09:00:00Z",
    ...overrides,
  };
}

function compatibleWorkflow(name = "weekly-review"): WorkflowInfo {
  return {
    name,
    tool_name: "web_search",
    description: "Reviews the week",
    inputs: {},
    requires_tools: [],
    requires_skills: [],
    user_invocable: true,
    enabled: true,
    step_count: 1,
    file_path: `workflows/${name}.json`,
    policy_modes: [],
    execution_boundaries: [],
    risk_level: "low",
    requires_approval: false,
    approval_behavior: "none",
  };
}

function stacksProps(overrides: Partial<WorkflowReceiptStacksProps> = {}): WorkflowReceiptStacksProps {
  return {
    workflow: baseWorkflow(),
    workflowName: "Daily brief",
    approval: null,
    recoveryAllowed: true,
    checkpointDraftByStep: new Map(),
    stepFocusRecords: [],
    workflowDefinitionByName: new Map(),
    compatibleArtifactWorkflows: () => [],
    onInspectArtifact: vi.fn(),
    onQueueComposerDraft: vi.fn(),
    onQueueArtifactWorkflowDraft: vi.fn(),
    onQueueLiveResumePlan: vi.fn(async () => {}),
    onOpenThread: vi.fn(async () => true),
    onApprovalDecision: vi.fn(async () => {}),
    approvalActionDisabled: () => false,
    onQueueWorkflowStepContext: vi.fn(),
    onRunCapabilityActions: vi.fn(async () => {}),
    ...overrides,
  };
}

describe("WorkflowReceiptStacks", () => {
  it("renders nothing when there is no approval, artifacts, receipts or step focus", () => {
    const { container } = render(<WorkflowReceiptStacks {...stacksProps()} />);
    expect(container.querySelector(".cockpit-inspector-stack")).toBeNull();
  });

  it("renders the pending approval context with its decision controls", () => {
    render(<WorkflowReceiptStacks {...stacksProps({
      approval: pendingApproval({
        thread_label: "review thread",
        thread_id: "thread-abc123",
        resume_message: "Continue the brief after review",
      }),
    })} />);

    expect(screen.getByText("pending approval")).toBeInTheDocument();
    expect(screen.getByText(/approval context · Run the daily brief · review thread · medium risk/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Continue approval context for Daily brief" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open approval thread for Daily brief" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve approval context for Daily brief" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Deny approval context for Daily brief" })).toBeInTheDocument();
  });

  it("omits the thread and resume controls when the approval has neither", () => {
    render(<WorkflowReceiptStacks {...stacksProps({ approval: pendingApproval() })} />);
    expect(screen.queryByRole("button", { name: /Open approval thread/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Continue approval context/ })).not.toBeInTheDocument();
  });

  it("queues the resume plan when Continue is pressed", () => {
    const onQueueLiveResumePlan = vi.fn(async () => {});
    const workflow = baseWorkflow();
    render(<WorkflowReceiptStacks {...stacksProps({
      workflow,
      approval: pendingApproval({
        thread_id: "thread-abc123",
        resume_message: "Continue the brief after review",
      }),
      onQueueLiveResumePlan,
    })} />);

    fireEvent.click(screen.getByRole("button", { name: "Continue approval context for Daily brief" }));

    expect(onQueueLiveResumePlan).toHaveBeenCalledWith(workflow, {
      action: "resume",
      fallbackDraft: "Continue the brief after review",
      fallbackThreadId: "thread-abc123",
      label: "Daily brief",
    });
  });

  it("routes approval decisions through the decision handler", () => {
    const onApprovalDecision = vi.fn(async () => {});
    const approval = pendingApproval();
    render(<WorkflowReceiptStacks {...stacksProps({ approval, onApprovalDecision })} />);

    fireEvent.click(screen.getByRole("button", { name: "Approve approval context for Daily brief" }));
    expect(onApprovalDecision).toHaveBeenCalledWith(approval, "approve");

    fireEvent.click(screen.getByRole("button", { name: "Deny approval context for Daily brief" }));
    expect(onApprovalDecision).toHaveBeenCalledWith(approval, "deny");
  });

  it("renders artifact outputs with inspect, use and compatible run controls", () => {
    const onInspectArtifact = vi.fn();
    const onQueueComposerDraft = vi.fn();
    const onQueueArtifactWorkflowDraft = vi.fn();
    const workflow = baseWorkflow({
      artifact_registry: [{ artifact_id: "artifact-1", file_path: "outputs/brief.md" }],
    });
    const followOn = compatibleWorkflow("weekly-review");
    render(<WorkflowReceiptStacks {...stacksProps({
      workflow,
      compatibleArtifactWorkflows: () => [followOn],
      onInspectArtifact,
      onQueueComposerDraft,
      onQueueArtifactWorkflowDraft,
    })} />);

    expect(screen.getByText(/artifact output · outputs\/brief\.md · workflow artifact registry/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Inspect artifact output outputs/brief.md" }));
    expect(onInspectArtifact).toHaveBeenCalledTimes(1);
    expect(onInspectArtifact.mock.calls[0][0].filePath).toBe("outputs/brief.md");

    fireEvent.click(screen.getByRole("button", { name: "Use artifact output outputs/brief.md" }));
    expect(onQueueComposerDraft).toHaveBeenCalledWith('Use the workspace file "outputs/brief.md" as context for the next action.');

    fireEvent.click(screen.getByRole("button", { name: "Run weekly-review from artifact output outputs/brief.md" }));
    expect(onQueueArtifactWorkflowDraft).toHaveBeenCalledWith(followOn, "outputs/brief.md");
  });

  it("summarizes artifact outputs beyond the first three", () => {
    const workflow = baseWorkflow({
      artifact_registry: [
        { artifact_id: "artifact-1", file_path: "outputs/one.md" },
        { artifact_id: "artifact-2", file_path: "outputs/two.md" },
        { artifact_id: "artifact-3", file_path: "outputs/three.md" },
        { artifact_id: "artifact-4", file_path: "outputs/four.md" },
      ],
    });
    render(<WorkflowReceiptStacks {...stacksProps({ workflow })} />);

    expect(screen.getByText("1 more artifact outputs remain available in Recent outputs.")).toBeInTheDocument();
    expect(screen.queryByText("outputs/four.md")).not.toBeInTheDocument();
  });

  it("renders effect and readback receipts with their digests", () => {
    const workflow = baseWorkflow({
      effect_receipts: [{
        receipt_kind: "readback",
        effect_type: "file_write",
        status: "succeeded",
        reconciliation_status: "confirmed",
        reconciled: true,
        exists: true,
        effect_id_digest: "d".repeat(64),
        artifact_id: "artifact-1",
        child_job_id: "child-run-1",
        target_path: "outputs/brief.md",
        target_digest: "e".repeat(64),
        content_sha256: "a".repeat(64),
        readback_digest: "b".repeat(64),
        recorded_at: "2026-12-01T09:05:00Z",
      }],
    });
    render(<WorkflowReceiptStacks {...stacksProps({ workflow })} />);

    expect(screen.getByLabelText("Workflow effect and readback receipts")).toBeInTheDocument();
    expect(screen.getByText("readback receipt")).toBeInTheDocument();
    expect(screen.getByText(/file_write · succeeded · reconciliation confirmed · reconciled · target exists/)).toBeInTheDocument();
    expect(screen.getByText(`effect reference digest ${"d".repeat(64)}`)).toBeInTheDocument();
    expect(screen.getByText("artifact artifact-1")).toBeInTheDocument();
    expect(screen.getByText("child workflow run child-run-1")).toBeInTheDocument();
    expect(screen.getByText("readback path outputs/brief.md")).toBeInTheDocument();
    expect(screen.getByText(`target SHA-256 ${"e".repeat(64)}`)).toBeInTheDocument();
    expect(screen.getByText(`artifact SHA-256 ${"a".repeat(64)}`)).toBeInTheDocument();
    expect(screen.getByText(`readback SHA-256 ${"b".repeat(64)}`)).toBeInTheDocument();
    expect(screen.getByText(/^recorded /)).toBeInTheDocument();
  });

  it("renders step focus rows with context, retry, repair and output controls", () => {
    const onQueueWorkflowStepContext = vi.fn();
    const onQueueComposerDraft = vi.fn();
    const onQueueLiveResumePlan = vi.fn(async () => {});
    const onRunCapabilityActions = vi.fn(async (
      _actions: CapabilityAction[],
      _label: string,
      _workflow?: WorkflowRunRecord | null,
    ) => {});
    const workflow = baseWorkflow({
      step_records: [{
        id: "fetch",
        index: 0,
        tool: "web_search",
        status: "failed",
        artifact_paths: ["outputs/brief.md"],
        recovery_actions: [{ type: "repair_fetch" }],
        is_recoverable: true,
      }],
    });
    const step = workflow.stepRecords?.find((record) => record.id === "fetch")!;
    render(<WorkflowReceiptStacks {...stacksProps({
      workflow,
      stepFocusRecords: [step],
      checkpointDraftByStep: new Map([["fetch", "Retry the fetch step"]]),
      compatibleArtifactWorkflows: () => [compatibleWorkflow("weekly-review")],
      onQueueWorkflowStepContext,
      onQueueComposerDraft,
      onQueueLiveResumePlan,
      onRunCapabilityActions,
    })} />);

    expect(screen.getByText("step 1")).toBeInTheDocument();
    expect(screen.getByText(/web_search/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Use step context fetch for Daily brief" }));
    expect(onQueueWorkflowStepContext).toHaveBeenCalledWith(workflow, step);

    fireEvent.click(screen.getByRole("button", { name: "Plan retry for step fetch in Daily brief" }));
    expect(onQueueLiveResumePlan).toHaveBeenCalledWith(workflow, {
      action: "retry",
      stepId: "fetch",
      fallbackDraft: "Retry the fetch step",
      label: "Daily brief",
    });

    fireEvent.click(screen.getByRole("button", { name: "Repair step fetch in Daily brief" }));
    expect(onRunCapabilityActions).toHaveBeenCalledTimes(1);
    expect(onRunCapabilityActions.mock.calls[0][1]).toBe("Daily brief fetch");
    expect(onRunCapabilityActions.mock.calls[0][2]).toBe(workflow);

    fireEvent.click(screen.getByRole("button", { name: "Use step output outputs/brief.md" }));
    expect(onQueueComposerDraft).toHaveBeenCalledWith('Use the workspace file "outputs/brief.md" as context for the next action.');

    fireEvent.click(screen.getByRole("button", { name: "Run weekly-review from step output outputs/brief.md" }));
  });

  it("disables the step repair control when recovery is not allowed", () => {
    const workflow = baseWorkflow({
      step_records: [{
        id: "fetch",
        index: 0,
        tool: "web_search",
        status: "failed",
        artifact_paths: [],
        recovery_actions: [{ type: "repair_fetch" }],
        is_recoverable: true,
      }],
    });
    const step = workflow.stepRecords?.find((record) => record.id === "fetch")!;
    render(<WorkflowReceiptStacks {...stacksProps({
      workflow,
      stepFocusRecords: [step],
      recoveryAllowed: false,
    })} />);

    expect(screen.getByRole("button", { name: "Repair step fetch in Daily brief" })).toBeDisabled();
  });

  it("omits the retry control when the step has no checkpoint draft", () => {
    const workflow = baseWorkflow({
      step_records: [{
        id: "fetch",
        index: 0,
        tool: "web_search",
        status: "failed",
        artifact_paths: [],
      }],
    });
    const step = workflow.stepRecords?.find((record) => record.id === "fetch")!;
    render(<WorkflowReceiptStacks {...stacksProps({ workflow, stepFocusRecords: [step] })} />);

    expect(screen.getByRole("button", { name: "Use step context fetch for Daily brief" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Plan retry/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Repair step/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Use step output/ })).not.toBeInTheDocument();
  });
});