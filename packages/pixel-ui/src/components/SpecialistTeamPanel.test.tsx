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

describe("SpecialistTeamPanel", () => {
  it("renders specialist roles, MCP specialists, handoffs, and lineage status", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async () => jsonResp(validPayload));
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();
    expect(screen.getByText("Least-Privilege Valid")).toBeInTheDocument();
    expect(screen.getByTestId("specialist-team-mcp")).toHaveTextContent("mcp_notes");
    expect(screen.getByText(/web_researcher → file_worker: Save notes/)).toBeInTheDocument();
    expect(screen.getByTestId("specialist-team-lineage")).toHaveTextContent("failed");
  });

  it("clears stale Delegation badge when refresh fails with 401", async () => {
    let callCount = 0;
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async () => {
      callCount += 1;
      return callCount === 1 ? jsonResp(validPayload) : jsonResp({}, false, 401);
    });
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Delegation On")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => {
      expect(screen.getByText(/Operator sign-in required/)).toBeInTheDocument();
      expect(screen.queryByText("Delegation On")).not.toBeInTheDocument();
    });
  });

  it("shows desktop-only scope note when mobile is paired", async () => {
    const apiFetch = vi.fn();
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch, true)} />);
    expect(await screen.findByTestId("specialist-team-mobile-note")).toBeInTheDocument();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("fails closed cleanly on malformed nested roster payloads", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async () =>
      jsonResp({
        delegation_enabled: true,
        max_children: 4,
        manifest: { roles: [{}] },
        validation: { valid: true },
      }),
    );
    render(<SpecialistTeamPanel bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText(/metadata is currently unavailable/)).toBeInTheDocument();
  });
});
