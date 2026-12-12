import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { PendingApprovalsPane, type PendingApprovalsPaneProps } from "./PendingApprovalsPane";
import type { PendingApproval } from "./cockpitViewTypes";

function approval(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return {
    id: "approval-1",
    tool_name: "web_search",
    risk_level: "medium",
    status: "pending",
    summary: "Run the daily brief",
    created_at: new Date(Date.now() - 60_000).toISOString(),
    ...overrides,
  };
}

function paneProps(overrides: Partial<PendingApprovalsPaneProps> = {}): PendingApprovalsPaneProps {
  return {
    approvals: [],
    loadState: "ready",
    pendingLifecycleApprovalId: null,
    exactApprovalLoadState: "idle",
    selectedApprovalId: null,
    approvalStateById: {},
    onSelectApproval: vi.fn(),
    onQueueThreadDraft: vi.fn(async () => {}),
    onOpenThread: vi.fn(async () => true),
    approvalActionDisabled: () => false,
    onApprovalDecision: vi.fn(async () => {}),
    ...overrides,
  };
}

describe("PendingApprovalsPane", () => {
  it("shows the refreshing status while the authoritative list loads", () => {
    render(<PendingApprovalsPane {...paneProps({ loadState: "loading" })} />);
    expect(screen.getByText("Refreshing the authoritative approval list…")).toBeInTheDocument();
  });

  it("shows the stale alert when the list could not be refreshed", () => {
    render(<PendingApprovalsPane {...paneProps({ loadState: "stale" })} />);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByText(/The approval list could not be refreshed/)).toBeInTheDocument();
  });

  it("shows the exact lifecycle approval read states", () => {
    const { rerender } = render(<PendingApprovalsPane {...paneProps({
      pendingLifecycleApprovalId: "approval-exact",
      exactApprovalLoadState: "loading",
    })} />);
    expect(screen.getByText("Reading the exact server-owned approval before selecting it…")).toBeInTheDocument();

    rerender(<PendingApprovalsPane {...paneProps({
      pendingLifecycleApprovalId: "approval-exact",
      exactApprovalLoadState: "unavailable",
    })} />);
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(screen.getByText(/could not be read for this owner session/)).toBeInTheDocument();

    rerender(<PendingApprovalsPane {...paneProps({
      pendingLifecycleApprovalId: "approval-exact",
      exactApprovalLoadState: "missing",
    })} />);
    expect(screen.getByText(/is unavailable for this owner session/)).toBeInTheDocument();
  });

  it("renders approval rows with redacted summary, risk and thread metadata", () => {
    render(<PendingApprovalsPane {...paneProps({
      approvals: [approval({
        thread_label: "review thread",
        resume_message: "Continue after review",
        thread_id: "thread-abc123",
        session_id: "session-1",
      })],
    })} />);

    expect(screen.getByText("web_search")).toBeInTheDocument();
    expect(screen.getByText("Run the daily brief")).toBeInTheDocument();
    expect(screen.getByText(/medium risk · review thread/)).toBeInTheDocument();
    expect(screen.getByText("Continue")).toBeInTheDocument();
    expect(screen.getByText("Open Thread")).toBeInTheDocument();
    expect(screen.getByText("Approve")).toBeInTheDocument();
    expect(screen.getByText("Deny")).toBeInTheDocument();
    expect(screen.getByText("pending")).toBeInTheDocument();
  });

  it("flags local-host execution approvals with the host-permission notice", () => {
    render(<PendingApprovalsPane {...paneProps({
      approvals: [approval({
        local_host_execution_required: true,
      })],
    })} />);
    expect(screen.getByText("Host permission · no isolation guarantee · review the exact host scope")).toBeInTheDocument();
    expect(screen.getByText("Approve local tests on this host")).toBeInTheDocument();
  });

  it("marks the selected approval row as active and reports selection", () => {
    const onSelectApproval = vi.fn();
    const theApproval = approval();
    render(<PendingApprovalsPane {...paneProps({
      approvals: [theApproval],
      selectedApprovalId: theApproval.id,
      onSelectApproval,
    })} />);

    const rowButton = document.querySelector(".cockpit-row-button");
    expect(rowButton?.className).toContain("active");
    fireEvent.click(rowButton as Element);
    expect(onSelectApproval).toHaveBeenCalledWith(theApproval);
  });

  it("queues the redacted resume draft and opens the thread through their handlers", () => {
    const onQueueThreadDraft = vi.fn(async () => {});
    const onOpenThread = vi.fn(async () => true);
    const theApproval = approval({
      resume_message: "Continue after review",
      thread_id: "thread-abc123",
      session_id: "session-1",
    });
    render(<PendingApprovalsPane {...paneProps({
      approvals: [theApproval],
      onQueueThreadDraft,
      onOpenThread,
    })} />);

    fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onQueueThreadDraft).toHaveBeenCalledWith("Continue after review", "thread-abc123");

    fireEvent.click(screen.getByRole("button", { name: "Open Thread" }));
    expect(onOpenThread).toHaveBeenCalledWith("thread-abc123");
  });

  it("routes decisions and respects the disabled state", () => {
    const onApprovalDecision = vi.fn(async () => {});
    const theApproval = approval();
    render(<PendingApprovalsPane {...paneProps({
      approvals: [theApproval],
      approvalStateById: { "approval-1": "saving" },
      approvalActionDisabled: () => true,
      onApprovalDecision,
    })} />);

    expect(screen.getByText("saving")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Deny" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(onApprovalDecision).not.toHaveBeenCalled();
  });

  it("shows the empty state only for a ready list with no lifecycle approval", () => {
    render(<PendingApprovalsPane {...paneProps()} />);
    expect(screen.getByText("No pending approvals.")).toBeInTheDocument();
  });

  it("keeps the empty state hidden while an exact lifecycle approval is pending", () => {
    render(<PendingApprovalsPane {...paneProps({
      pendingLifecycleApprovalId: "approval-exact",
      exactApprovalLoadState: "loading",
    })} />);
    expect(screen.queryByText("No pending approvals.")).not.toBeInTheDocument();
  });
});