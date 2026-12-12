import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useGithubFollowthrough, type GithubFollowthroughInputs } from "./useGithubFollowthrough";
import type {
  OperatorAuthState,
} from "../components/cockpit/cockpitViewTypes";
import type { GoalInfo } from "../types";

function mockResponse(data: unknown, ok = true, status = ok ? 200 : 500) {
  return { ok, status, json: async () => data };
}

const authenticatedOperator: OperatorAuthState = {
  status: "authenticated",
  principalId: "operator:harness",
  sessionId: "session-1",
  expiresAt: null,
};

function goalInfo(overrides: Partial<GoalInfo> = {}): GoalInfo {
  return {
    id: "goal-1",
    parent_id: null,
    path: "goal-1",
    level: "root",
    title: "Ship the cockpit",
    description: null,
    status: "active",
    domain: "product",
    start_date: null,
    due_date: null,
    sort_order: 0,
    revision: 2,
    ...overrides,
  };
}

const activeConnection = {
  mode: "active",
  credential_configured: true,
  repository: "seraph-quest/seraph",
  revision: 3,
  active_fence: "fence-1",
};

function makeInputs(overrides: Partial<GithubFollowthroughInputs> = {}): GithubFollowthroughInputs {
  return {
    operatorAuth: authenticatedOperator,
    sessionId: "session-1",
    currentGoal: null,
    currentGoalLoop: null,
    latestGuardianDossier: null,
    pendingApprovals: [],
    refreshCockpit: vi.fn(async () => {}),
    fetchCockpitJson: vi.fn(async () => ({ ok: false, payload: null })),
    setOperatorStatus: vi.fn(),
    ...overrides,
  };
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(() => Promise.resolve(mockResponse({})));
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("useGithubFollowthrough", () => {
  it("blocks preparation until the authenticated operator session is current", async () => {
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useGithubFollowthrough(
      makeInputs({
        setOperatorStatus,
        operatorAuth: { status: "degraded", principalId: null, sessionId: null, expiresAt: null },
      }),
    ));
    await act(async () => {
      await result.current.prepareGitHubFollowthrough("create_issue");
    });
    expect(setOperatorStatus).toHaveBeenCalledWith(
      "GitHub publication is blocked until the authenticated operator session is current.",
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("blocks preparation when no active repository connection is configured", async () => {
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useGithubFollowthrough(
      makeInputs({ setOperatorStatus }),
    ));
    await act(async () => {
      await result.current.prepareGitHubFollowthrough("create_comment");
    });
    expect(setOperatorStatus).toHaveBeenCalledWith(
      "GitHub publication is blocked: configure an active repository connection and vault credential first.",
    );
  });

  it("loads the connection and blocks preparation without a verified dossier", async () => {
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useGithubFollowthrough(
      makeInputs({
        setOperatorStatus,
        currentGoal: goalInfo(),
        fetchCockpitJson: vi.fn(async () => ({ ok: true, payload: activeConnection, status: 200 })),
      }),
    ));
    await act(async () => {
      await result.current.prepareGitHubFollowthrough("create_issue");
    });
    expect(setOperatorStatus).toHaveBeenCalledWith(
      "GitHub publication is blocked: a verified guardian dossier for the current goal is required.",
    );
    // The connection read landed and made the shell-ready flag true.
    expect(result.current.githubConnectionReady).toBe(true);
    expect(result.current.githubConnection?.repository).toBe("seraph-quest/seraph");
  });

  it("does not act on follow-through controls without a durable job", async () => {
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useGithubFollowthrough(makeInputs({ setOperatorStatus })));
    await act(async () => {
      await result.current.executeGitHubFollowthrough();
      await result.current.cancelGitHubFollowthrough();
      await result.current.closeGitHubCapacity(true);
      await result.current.reconcileGitHubFollowthrough();
    });
    expect(setOperatorStatus).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("reports the capacity-closure guard when the durable request is unavailable", async () => {
    const setOperatorStatus = vi.fn();
    const { result } = renderHook(() => useGithubFollowthrough(makeInputs({ setOperatorStatus })));
    // Without a follow-through job the capacity inspector stays inert.
    await act(async () => {
      await result.current.inspectGitHubCapacity();
    });
    expect(setOperatorStatus).not.toHaveBeenCalled();
    expect(result.current.capacityInspection).toBeNull();
    expect(result.current.capacityScope).toBe("operator:harness:session-1:undefined");
  });
});