import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { API_URL } from "../../config/constants";
import { ApprovalModeToggle } from "./ApprovalModeToggle";
import { InterruptionModeToggle } from "./InterruptionModeToggle";
import { McpPolicyModeToggle } from "./McpPolicyModeToggle";
import { ToolPolicyModeToggle } from "./ToolPolicyModeToggle";

const REASON = "Your saved settings could not be read when Seraph started.";

describe("mode toggles", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    fetchMock.mockReset();
    vi.unstubAllGlobals();
  });

  it.each([
    ["tool", ToolPolicyModeToggle, "safe"],
    ["MCP", McpPolicyModeToggle, "disabled"],
    ["approval", ApprovalModeToggle, "high_risk"],
    ["interruption", InterruptionModeToggle, "focus"],
  ])("shows why the %s mode is at its strictest value", async (_name, Toggle, mode) => {
    fetchMock.mockResolvedValue({ ok: true, json: async () => ({ mode, reason: REASON }) });
    render(<Toggle />);
    expect(await screen.findByRole("status")).toHaveTextContent(REASON);
  });

  it("drops the reason once the operator chooses a mode", async () => {
    fetchMock.mockResolvedValue({ ok: true, json: async () => ({ mode: "high_risk", reason: REASON }) });
    render(<ApprovalModeToggle />);
    await screen.findByRole("status");
    await userEvent.click(screen.getByText("Off"));
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  it.each([
    ["tool", ToolPolicyModeToggle, "/api/settings/tool-policy-mode", "full", "Safe", "safe"],
    ["MCP", McpPolicyModeToggle, "/api/settings/mcp-policy-mode", "full", "Ask First", "approval"],
    ["approval", ApprovalModeToggle, "/api/settings/approval-mode", "high_risk", "Off", "off"],
    ["interruption", InterruptionModeToggle, "/api/settings/interruption-mode", "balanced", "Active", "active"],
  ])("puts the chosen %s mode to its own endpoint", async (_name, Toggle, endpoint, current, label, mode) => {
    fetchMock.mockResolvedValue({ ok: true, json: async () => ({ mode: current }) });
    render(<Toggle />);
    await userEvent.click(screen.getByText(label));
    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
    const put = fetchMock.mock.calls.find(([, init]) => init?.method === "PUT");
    expect(put?.[0]).toBe(`${API_URL}${endpoint}`);
    expect(JSON.parse(String(put?.[1]?.body))).toEqual({ mode });
  });
});
