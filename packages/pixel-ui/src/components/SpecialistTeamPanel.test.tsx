import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { SpecialistTeamPanel } from "./SpecialistTeamPanel";

function jsonResp(data: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => data } as unknown as Response;
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"], mobilePaired = false): SeraphHostBridge {
  return {
    apiFetch,
    getMobilePairingStatus: mobilePaired ? async () => ({ configured: true }) : undefined,
  } as unknown as SeraphHostBridge;
}

const validPayload = {
  delegation_enabled: true,
  max_children: 4,
  manifest: {
    team_id: "seraph_default_specialists",
    max_children: 4,
    roles: [
      {
        role_id: "web_researcher",
        preset_id: "specialist.web_researcher",
        domain: "research",
        description: "Searches web",
        allowed_tools: ["web_search", "browse_webpage"],
        max_steps: 8,
      },
    ],
    handoffs: [{ from_role: "web_researcher", to_role: "file_worker", reason: "Save notes" }],
  },
  validation: { valid: true, issues: [] },
  mcp_specialists: [{ name: "mcp_notes", description: "Local notes MCP" }],
  lineage: [
    {
      run_identity: "run-1",
      specialist: "web_researcher",
      preset_id: "specialist.web_researcher",
      workflow_name: "web_researcher",
      tool_name: "specialist.web_researcher",
      status: "failed",
    },
  ],
};

const mutatingPayload = {
  ...validPayload,
  manifest: {
    ...validPayload.manifest,
    roles: [
      ...validPayload.manifest.roles,
      {
        role_id: "file_worker",
        preset_id: "specialist.file_worker",
        domain: "files",
        description: "Edits files",
        allowed_tools: ["read_file", "write_file"],
        max_steps: 6,
      },
    ],
  },
};

describe("SpecialistTeamPanel", () => {
  it("renders specialist roles, MCP specialists, handoffs, runnable role summary, and lineage status", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async () => jsonResp(validPayload));
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();
    expect(screen.getByText("Least-Privilege Valid")).toBeInTheDocument();
    expect(screen.getByTestId("specialist-team-selected-roles")).toHaveTextContent("web_researcher");
    expect(screen.getByTestId("specialist-team-prompt-input")).toHaveAttribute("maxLength", "4000");
    expect(screen.getByTestId("specialist-team-mcp")).toHaveTextContent("mcp_notes");
    expect(screen.getByText(/web_researcher → file_worker: Save notes/)).toBeInTheDocument();
    expect(screen.getByTestId("specialist-team-lineage")).toHaveTextContent("failed");
  });

  it("clears stale Delegation badge, activeRun, and runError when refresh fails with 401", async () => {
    const runningRun = {
      run_id: "teamrun-clearme",
      team_id: "seraph_default_specialists",
      status: "running",
      prompt: "Check state",
      role_ids: ["web_researcher"],
      role_artifacts: [],
      handoff_trace: [],
      total_steps: 0,
      total_handoffs: 0,
    };
    let rosterCalls = 0;
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (url) => {
      if (url === "/api/agent/teams/roster") {
        rosterCalls += 1;
        return rosterCalls === 1 ? jsonResp(validPayload) : jsonResp({}, false, 401);
      }
      return jsonResp(runningRun);
    });
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("specialist-team-run-btn"));
    expect(await screen.findByTestId("specialist-team-active-run")).toHaveTextContent("teamrun-clearme");

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => {
      expect(screen.getByText(/Operator sign-in required/)).toBeInTheDocument();
      expect(screen.queryByText("Delegation On")).not.toBeInTheDocument();
      expect(screen.queryByTestId("specialist-team-active-run")).not.toBeInTheDocument();
    });
  });

  it("shows desktop-only scope note when mobile is paired", async () => {
    const apiFetch = vi.fn();
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch, true)} />);
    expect(await screen.findByTestId("specialist-team-mobile-note")).toBeInTheDocument();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("fails closed cleanly on malformed nested roster payloads and missing team_id", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async () =>
      jsonResp({
        delegation_enabled: true,
        max_children: 4,
        manifest: { roles: validPayload.manifest.roles },
        validation: { valid: true },
      }),
    );
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText(/metadata is currently unavailable/)).toBeInTheDocument();
  });

  it("rejects malformed nested role_artifacts / handoff_trace in run responses", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (url) => {
      if (url === "/api/agent/teams/roster") return jsonResp(validPayload);
      return jsonResp({
        run_id: "teamrun-bad",
        team_id: "seraph_default_specialists",
        status: "running",
        prompt: "hi",
        role_ids: [123],
        role_artifacts: [{ broken: true }],
        handoff_trace: [{ bad: true }],
        total_steps: 0,
        total_handoffs: 0,
      });
    });
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("specialist-team-run-btn"));
    expect(await screen.findByTestId("specialist-team-run-error")).toHaveTextContent("malformed");
    expect(screen.queryByTestId("specialist-team-active-run")).not.toBeInTheDocument();
  });

  it("requires explicit operator approval checkbox for mutating roles and sends approved_mutating_roles", async () => {
    const receivedBodies: Array<Record<string, unknown>> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (url, init) => {
      if (url === "/api/agent/teams/roster") return jsonResp(mutatingPayload);
      if (init?.body && typeof init.body === "string") {
        receivedBodies.push(JSON.parse(init.body) as Record<string, unknown>);
      }
      return jsonResp({
        run_id: "teamrun-mut-1",
        team_id: "seraph_default_specialists",
        status: "completed",
        prompt: "Coordinate specialist team review",
        role_ids: ["web_researcher", "file_worker"],
        role_artifacts: [],
        handoff_trace: [],
        total_steps: 2,
        total_handoffs: 1,
      });
    });
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByTestId("specialist-team-approve-mutating")).toBeInTheDocument();
    expect(screen.getByTestId("specialist-team-run-btn")).toBeDisabled();

    fireEvent.click(screen.getByTestId("specialist-team-approve-mutating"));
    expect(screen.getByTestId("specialist-team-run-btn")).not.toBeDisabled();
    fireEvent.click(screen.getByTestId("specialist-team-run-btn"));

    expect(await screen.findByTestId("specialist-team-active-run")).toHaveTextContent("teamrun-mut-1");
    expect(receivedBodies).toEqual([
      { prompt: "Coordinate specialist team review", approved_mutating_roles: ["file_worker"] },
    ]);
  });

  it("starts a live team run, refreshes status, cancels cleanly, and passes AbortSignal", async () => {
    const runningRun = {
      run_id: "teamrun-abc123",
      team_id: "seraph_default_specialists",
      status: "running",
      prompt: "Audit quarterly goals",
      role_ids: ["web_researcher", "file_worker"],
      role_artifacts: [],
      handoff_trace: [],
      total_steps: 0,
      total_handoffs: 0,
    };
    const progressedRun = {
      ...runningRun,
      role_artifacts: [
        {
          role_id: "web_researcher",
          preset_id: "specialist.web_researcher",
          status: "completed",
          output: "Gathered 3 references",
          steps_used: 2,
        },
      ],
      handoff_trace: [
        {
          handoff_index: 1,
          from_role: "web_researcher",
          to_role: "file_worker",
          reason: "Save notes",
        },
      ],
      total_steps: 2,
      total_handoffs: 1,
    };
    const cancelledRun = {
      ...progressedRun,
      status: "cancelled",
      error: "team_run_cancelled",
    };

    const signals: Array<AbortSignal | undefined> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (url, init) => {
      signals.push(init?.signal ?? undefined);
      if (url === "/api/agent/teams/roster") return jsonResp(validPayload);
      if (url === "/api/teams/seraph_default_specialists/runs" && init?.method === "POST") {
        return jsonResp(runningRun);
      }
      if (url === "/api/teams/runs/teamrun-abc123" && (!init?.method || init.method === "GET")) {
        return jsonResp(progressedRun);
      }
      if (url === "/api/teams/runs/teamrun-abc123/cancel" && init?.method === "POST") {
        return jsonResp(cancelledRun);
      }
      return jsonResp({}, false, 404);
    });

    const { unmount } = render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();

    const promptInput = screen.getByTestId("specialist-team-prompt-input");
    fireEvent.change(promptInput, { target: { value: "Audit quarterly goals" } });
    fireEvent.click(screen.getByTestId("specialist-team-run-btn"));

    expect(await screen.findByTestId("specialist-team-active-run")).toHaveTextContent("teamrun-abc123");
    expect(screen.getByTestId("specialist-team-active-run")).toHaveTextContent("running");

    fireEvent.click(screen.getByTestId("specialist-team-run-refresh-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("specialist-team-run-artifacts")).toHaveTextContent("Gathered 3 references");
      expect(screen.getByTestId("specialist-team-run-handoffs")).toHaveTextContent("web_researcher → file_worker");
    });

    fireEvent.click(screen.getByTestId("specialist-team-run-cancel-btn"));
    await waitFor(() => {
      expect(screen.getByTestId("specialist-team-active-run")).toHaveTextContent("cancelled");
      expect(screen.queryByTestId("specialist-team-run-cancel-btn")).not.toBeInTheDocument();
    });

    expect(signals.every((sig) => sig instanceof AbortSignal)).toBe(true);
    unmount();
    expect(signals[signals.length - 1]?.aborted).toBe(true);
  });

  it("disables Run Team when delegation is off and shows errors without clearing roster", async () => {
    const disabledPayload = { ...validPayload, delegation_enabled: false };
    const apiFetchDisabled: SeraphHostBridge["apiFetch"] = vi.fn(async () => jsonResp(disabledPayload));
    const { unmount } = render(<SpecialistTeamPanel bridge={makeBridge(apiFetchDisabled)} />);
    expect(await screen.findByText("Delegation Off")).toBeInTheDocument();
    expect(screen.getByTestId("specialist-team-run-btn")).toBeDisabled();
    unmount();

    const apiFetchFail: SeraphHostBridge["apiFetch"] = vi.fn(async (url) => {
      if (url === "/api/agent/teams/roster") return jsonResp(validPayload);
      return jsonResp({}, false, 422);
    });
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetchFail)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("specialist-team-run-btn"));
    expect(await screen.findByTestId("specialist-team-run-error")).toHaveTextContent("HTTP 422");
    expect(screen.getByText("Least-Privilege Valid")).toBeInTheDocument();
  });
});
