import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useCockpitData } from "./useCockpitData";

function mockResponse(data: unknown, ok = true, status = ok ? 200 : 500) {
  return { ok, status, json: async () => data };
}

const rawApproval = {
  id: "approval-1",
  tool_name: "write_file",
  risk_level: "high",
  status: "pending",
  summary: "Write a file",
  created_at: "2026-12-01T09:00:00Z",
};

const workflowFixture = {
  name: "review-workflow",
  tool_name: "review",
  description: "Review workflow",
  inputs: {},
  requires_tools: [],
  requires_skills: [],
  user_invocable: true,
  enabled: true,
  step_count: 2,
  file_path: "workflows/review.yaml",
  policy_modes: [],
  execution_boundaries: [],
  risk_level: "medium",
  requires_approval: false,
  approval_behavior: "auto",
};

const fetchMock = vi.fn();

function installFetch() {
  fetchMock.mockReset();
  fetchMock.mockImplementation((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/api/auth/session")) {
      return Promise.resolve(mockResponse({
        authenticated: true,
        principal_id: "operator:harness",
        session_id: "session-1",
        absolute_expires_at: "2030-01-01T00:00:00Z",
      }));
    }
    if (url.includes("/api/runtime/status")) {
      return Promise.resolve(mockResponse({
        version: "test",
        build_id: "test",
        provider: "test",
        model: "test",
        model_label: "test",
      }));
    }
    if (url.includes("/api/observer/state")) return Promise.resolve(mockResponse({}));
    if (url.includes("/api/audit/events")) return Promise.resolve(mockResponse([]));
    if (url.includes("/api/approvals/pending")) return Promise.resolve(mockResponse([rawApproval]));
    if (url.includes("/api/capabilities/overview")) {
      return Promise.resolve(mockResponse({
        workflows: [workflowFixture],
        skills: [],
        mcp_servers: [],
        native_tools: [],
        starter_packs: [],
        catalog_items: [],
        recommendations: [],
        runbooks: [],
        marketplace_flows: [],
      }));
    }
    if (url.includes("/api/extensions")) return Promise.resolve(mockResponse({ extensions: [] }));
    if (url.includes("/api/browser/providers")) return Promise.resolve(mockResponse({ providers: [] }));
    if (url.includes("/api/operator/browser-computer-use-control")) {
      return Promise.resolve(mockResponse({ providers: [], sessions: [] }));
    }
    if (url.includes("/api/browser/sessions")) return Promise.resolve(mockResponse({ sessions: [] }));
    if (url.includes("/api/settings/tool-policy-mode")) return Promise.resolve(mockResponse({ mode: "balanced" }));
    if (url.includes("/api/settings/mcp-policy-mode")) return Promise.resolve(mockResponse({ mode: "approval" }));
    if (url.includes("/api/settings/approval-mode")) return Promise.resolve(mockResponse({ mode: "high_risk" }));
    return Promise.resolve(mockResponse({}));
  });
  vi.stubGlobal("fetch", fetchMock);
}

beforeEach(() => {
  installFetch();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("useCockpitData", () => {
  it("starts from an empty shell state", () => {
    const { result } = renderHook(() => useCockpitData({ sessionId: null }));
    expect(result.current.pendingApprovals).toEqual([]);
    expect(result.current.approvalLoadState).toBe("loading");
    expect(result.current.operatorAuth.status).toBe("loading");
    expect(result.current.deepPaneLoadState.presence).toBe("idle");
    expect(result.current.deepPaneLoadState.workflows).toBe("idle");
    expect(result.current.workflows).toEqual([]);
    expect(result.current.toolPolicyMode).toBe("unknown");
  });

  it("tracks deep-pane load state through the owned helpers", () => {
    const { result } = renderHook(() => useCockpitData({ sessionId: null }));
    act(() => {
      result.current.updateDeepPaneState("workflows", "loading");
    });
    expect(result.current.deepPaneLoadState.workflows).toBe("loading");
    act(() => {
      result.current.markDeepPaneLoaded("workflows", true);
    });
    expect(result.current.deepPaneLoadState.workflows).toBe("loaded");
    act(() => {
      result.current.markDeepPaneLoaded("workflows", false);
    });
    expect(result.current.deepPaneLoadState.workflows).toBe("stale");
  });

  it("applies the cockpit refresh to auth, approvals, capabilities and modes", async () => {
    const { result } = renderHook(() => useCockpitData({ sessionId: "session-1" }));
    await act(async () => {
      await result.current.refreshCockpitNow();
    });
    expect(result.current.operatorAuth.status).toBe("authenticated");
    expect(result.current.operatorAuth.principalId).toBe("operator:harness");
    expect(result.current.operatorAuth.sessionId).toBe("session-1");
    expect(result.current.pendingApprovals).toHaveLength(1);
    expect(result.current.approvalLoadState).toBe("ready");
    expect(result.current.workflows).toHaveLength(1);
    expect(result.current.workflows[0].name).toBe("review-workflow");
    expect(result.current.toolPolicyMode).toBe("balanced");
    expect(result.current.mcpPolicyMode).toBe("approval");
    expect(result.current.approvalMode).toBe("high_risk");
    expect(Array.isArray(result.current.runtimeOwners.domains)).toBe(true);
  });

  it("keeps a failed approval read stale instead of actionable", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/approvals/pending")) return Promise.resolve(mockResponse(null, false, 500));
      return Promise.resolve(mockResponse({}));
    });
    const { result } = renderHook(() => useCockpitData({ sessionId: "session-1" }));
    await act(async () => {
      await result.current.refreshCockpitNow();
    });
    expect(result.current.pendingApprovals).toEqual([]);
    expect(result.current.approvalLoadState).toBe("stale");
  });

  it("serves repeat refreshes through the coalescing gate", async () => {
    const { result } = renderHook(() => useCockpitData({ sessionId: "session-1" }));
    await act(async () => {
      await result.current.refreshCockpit();
    });
    expect(result.current.approvalLoadState).toBe("ready");
    await act(async () => {
      await result.current.refreshCockpit();
    });
    expect(result.current.pendingApprovals).toHaveLength(1);
    expect(result.current.approvalLoadState).toBe("ready");
  });

  it("guards stale shell writes with the generation counter", () => {
    const { result } = renderHook(() => useCockpitData({ sessionId: null }));
    const generation = result.current.beginShellDataRead();
    expect(result.current.claimShellDataWrite(generation)).toBe(true);
    expect(result.current.claimShellDataWrite(0)).toBe(false);
  });
});