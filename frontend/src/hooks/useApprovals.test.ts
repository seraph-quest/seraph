import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useApprovals, type ApprovalsInputs } from "./useApprovals";
import { appEventBus } from "../lib/appEventBus";
import { openSettingsSection } from "../lib/settingsNavigation";
import type {
  OperatorAuthState,
  PendingApproval,
} from "../components/cockpit/cockpitViewTypes";
import type { WorkflowRunRecord } from "../components/cockpit/inspector";

vi.mock("../lib/settingsNavigation", () => ({
  openSettingsSection: vi.fn(),
}));

function mockResponse(data: unknown, ok = true, status = ok ? 200 : 500) {
  return { ok, status, json: async () => data };
}

const authenticatedOperator: OperatorAuthState = {
  status: "authenticated",
  principalId: "operator:harness",
  sessionId: "session-1",
  expiresAt: null,
};

function workflowRun(overrides: Partial<WorkflowRunRecord> = {}): WorkflowRunRecord {
  return {
    id: "run-1",
    toolName: "review",
    workflowName: "review-workflow",
    sessionId: "session-1",
    status: "awaiting_approval",
    startedAt: "2026-12-01T09:00:00Z",
    updatedAt: "2026-12-01T09:05:00Z",
    summary: "Review waiting on approval",
    stepTools: ["review"],
    artifactPaths: [],
    continuedErrorSteps: [],
    artifacts: [],
    ...overrides,
  };
}

function pendingApproval(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return {
    id: "approval-1",
    tool_name: "write_file",
    risk_level: "high",
    status: "pending",
    summary: "Write a file",
    created_at: "2026-12-01T09:00:00Z",
    ...overrides,
  } as PendingApproval;
}

function boundApproval(overrides: Partial<PendingApproval> = {}): PendingApproval {
  return pendingApproval({
    approval_owner_principal_id: "operator:harness",
    approval_owner_operator_session_id: "session-1",
    approval_conversation_id: "session-1",
    session_id: "session-1",
    thread_id: "session-1",
    approval_scope: { tool: "write_file" },
    approval_expires_at: "2030-01-01T00:00:00Z",
    decision_expires_at: "2030-01-01T00:00:00Z",
    expires_at: "2030-01-01T00:00:00Z",
    ...overrides,
  });
}

const fetchMock = vi.fn();

function makeInputs(overrides: Partial<ApprovalsInputs> = {}): ApprovalsInputs {
  return {
    pendingApprovals: [],
    setPendingApprovals: vi.fn(),
    approvalLoadState: "ready",
    setApprovalLoadState: vi.fn(),
    operatorAuth: authenticatedOperator,
    fetchCockpitJson: vi.fn(async () => ({ ok: false, payload: null })),
    focusPane: vi.fn(),
    setSelectedInspector: vi.fn(),
    setPaneVisible: vi.fn(),
    bringToFront: vi.fn(),
    setWindowsMenuOpen: vi.fn(),
    setAdvancedWorkspaceOpen: vi.fn(),
    refreshCockpit: vi.fn(async () => {}),
    setOperatorStatus: vi.fn(),
    openThread: vi.fn(async () => true),
    githubFollowthrough: null,
    setGithubFollowthrough: vi.fn(),
    ...overrides,
  };
}

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(() => Promise.resolve(mockResponse({})));
  vi.stubGlobal("fetch", fetchMock);
  vi.mocked(openSettingsSection).mockClear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("useApprovals", () => {
  it("selects no approval for a run without approval candidates", () => {
    const { result } = renderHook(() => useApprovals(makeInputs()));
    expect(result.current.approvalForWorkflow(workflowRun())).toBeNull();
    expect(result.current.approvalActionAllowed(null)).toBe(false);
    expect(result.current.approvalActionDisabled(null)).toBe(true);
  });

  it("locks decisions while the approval list is stale", async () => {
    const setApprovalLoadState = vi.fn();
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useApprovals(
      makeInputs({ approvalLoadState: "stale", setApprovalLoadState, setOperatorStatus }),
    ));
    await act(async () => {
      await result.current.handleApprovalDecision(pendingApproval(), "approve");
    });
    expect(setOperatorStatus).toHaveBeenCalledWith(
      "Approval decision locked until the backend owner, scope, and expiry are current.",
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("routes connector-send approvals to the Accounts settings section", async () => {
    const { result } = renderHook(() => useApprovals(makeInputs()));
    await act(async () => {
      await result.current.handleApprovalDecision(
        boundApproval({ tool_name: "connector.send" }),
        "approve",
      );
    });
    expect(openSettingsSection).toHaveBeenCalledWith("connectors");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("approves a bound approval, filters the queue and emits the resume event", async () => {
    const setPendingApprovals = vi.fn();
    const openThread = vi.fn(async () => true);
    const emitSpy = vi.spyOn(appEventBus, "emit");
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/approvals/approval-1/approve")) {
        return Promise.resolve(mockResponse({ status: "approved", resume_message: "Continue the review.", session_id: "session-1" }));
      }
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useApprovals(
      makeInputs({ setPendingApprovals, openThread }),
    ));
    await act(async () => {
      await result.current.handleApprovalDecision(boundApproval(), "approve");
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toContain("/api/approvals/approval-1/approve");
    expect(setPendingApprovals).toHaveBeenCalledTimes(1);
    expect(openThread).toHaveBeenCalledWith("session-1");
    expect(emitSpy).toHaveBeenCalledWith("approval-resume", {
      sessionId: "session-1",
      message: expect.any(String),
    });
  });

  it("focuses the approvals pane and refreshes before selecting", async () => {
    const setPaneVisible = vi.fn();
    const setAdvancedWorkspaceOpen = vi.fn();
    const setWindowsMenuOpen = vi.fn();
    const refreshCockpit = vi.fn(async () => {});
    const { result } = renderHook(() => useApprovals(
      makeInputs({ setPaneVisible, setAdvancedWorkspaceOpen, setWindowsMenuOpen, refreshCockpit }),
    ));
    act(() => {
      result.current.openApprovalsPane();
    });
    expect(setAdvancedWorkspaceOpen).toHaveBeenCalledWith(true);
    expect(setPaneVisible).toHaveBeenCalledWith("approvals_pane", true);
    expect(setWindowsMenuOpen).toHaveBeenCalledWith(false);
    expect(refreshCockpit).toHaveBeenCalled();
    expect(result.current.exactApprovalLoadState).toBe("idle");
  });

  it("loads the exact owner-bound approval after the pane refresh", async () => {
    const refreshCockpit = vi.fn(async () => {});
    const setPendingApprovals = vi.fn();
    const setApprovalLoadState = vi.fn();
    const rawApproval = {
      id: "approval-9",
      tool_name: "write_file",
      risk_level: "high",
      status: "pending",
      summary: "Exact approval",
      created_at: "2026-12-01T09:00:00Z",
    };
    const fetchCockpitJson = vi.fn(async (url: string) => {
      if (url.includes("approval_id=approval-9")) {
        return { ok: true, payload: [rawApproval], status: 200 };
      }
      return { ok: false, payload: null };
    });
    const { result } = renderHook(() => useApprovals(
      makeInputs({
        refreshCockpit,
        setPendingApprovals,
        setApprovalLoadState,
        fetchCockpitJson,
      }),
    ));
    act(() => {
      result.current.openApprovalsPane("approval-9");
    });
    expect(result.current.exactApprovalLoadState).toBe("loading");
    await act(async () => {
      await refreshCockpit.mock.results[0].value;
    });
    expect(fetchCockpitJson).toHaveBeenCalled();
    expect(setApprovalLoadState).toHaveBeenCalledWith("ready");
    expect(result.current.exactApprovalLoadState).toBe("ready");
  });
});