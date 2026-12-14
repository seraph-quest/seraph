import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { PendingApprovalsPane, type PendingApprovalsPaneProps } from "./PendingApprovalsPane";
import type { PendingApproval } from "./cockpitViewTypes";

const searchApproval: PendingApproval = {
  id: "approval-search",
  tool_name: "web_search",
  risk_level: "medium",
  status: "pending",
  summary: "Search for the release notes",
  thread_label: "Release prep",
  created_at: "2026-12-14T09:00:00Z",
};

const writeApproval: PendingApproval = {
  id: "approval-write",
  tool_name: "write_file",
  risk_level: "high",
  status: "pending",
  summary: "Write the changelog",
  created_at: "2026-12-14T09:01:00Z",
};

function paneProps(overrides: Partial<PendingApprovalsPaneProps> = {}): PendingApprovalsPaneProps {
  return {
    approvals: [searchApproval, writeApproval],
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

function rowFor(toolName: string): HTMLElement {
  const row = screen.getByText(toolName).closest<HTMLElement>(".cockpit-row");
  expect(row).not.toBeNull();
  return row ?? document.body;
}

describe("PendingApprovalsPane decisions", () => {
  it("lists one row per approval with its tool, request, risk and state", () => {
    render(<PendingApprovalsPane {...paneProps({ approvalStateById: { "approval-write": "approving" } })} />);

    const search = within(rowFor("web_search"));
    expect(search.getByText("Search for the release notes")).toBeInTheDocument();
    expect(search.getByText("medium risk · Release prep")).toBeInTheDocument();
    expect(search.getByText("pending")).toBeInTheDocument();

    const write = within(rowFor("write_file"));
    expect(write.getByText("Write the changelog")).toBeInTheDocument();
    expect(write.getByText("high risk")).toBeInTheDocument();
    expect(write.getByText("approving")).toBeInTheDocument();
    expect(screen.queryByText("No pending approvals.")).toBeNull();
  });

  it("approves the approval whose row was used", () => {
    const onApprovalDecision = vi.fn(async () => {});
    render(<PendingApprovalsPane {...paneProps({ onApprovalDecision })} />);

    fireEvent.click(within(rowFor("write_file")).getByRole("button", { name: "Approve" }));

    expect(onApprovalDecision).toHaveBeenCalledTimes(1);
    expect(onApprovalDecision).toHaveBeenCalledWith(writeApproval, "approve");
  });

  it("denies the approval whose row was used", () => {
    const onApprovalDecision = vi.fn(async () => {});
    render(<PendingApprovalsPane {...paneProps({ onApprovalDecision })} />);

    fireEvent.click(within(rowFor("web_search")).getByRole("button", { name: "Deny" }));

    expect(onApprovalDecision).toHaveBeenCalledTimes(1);
    expect(onApprovalDecision).toHaveBeenCalledWith(searchApproval, "deny");
  });

  it("disables both decisions only for rows the operator may not decide", () => {
    const onApprovalDecision = vi.fn(async () => {});
    render(<PendingApprovalsPane {...paneProps({
      onApprovalDecision,
      approvalActionDisabled: (approval) => approval?.id === "approval-write",
    })} />);

    const write = within(rowFor("write_file"));
    expect(write.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(write.getByRole("button", { name: "Deny" })).toBeDisabled();
    fireEvent.click(write.getByRole("button", { name: "Approve" }));
    expect(onApprovalDecision).not.toHaveBeenCalled();

    const search = within(rowFor("web_search"));
    expect(search.getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(search.getByRole("button", { name: "Deny" })).toBeEnabled();
  });
});
