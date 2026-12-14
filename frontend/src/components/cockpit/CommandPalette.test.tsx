import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { CommandPalette, type CommandPaletteProps } from "./CommandPalette";
import type { CapabilityAction, CapabilityRecommendation, RunbookInfo } from "./cockpitViewTypes";
import type { WorkflowInfo } from "../settings/workflowDraft";

function workflowInfo(overrides: Partial<WorkflowInfo> = {}): WorkflowInfo {
  return {
    name: "daily-brief",
    tool_name: "web_search",
    description: "Collects the daily brief",
    inputs: {},
    requires_tools: [],
    requires_skills: [],
    user_invocable: true,
    enabled: true,
    step_count: 1,
    file_path: "workflows/daily-brief.json",
    policy_modes: [],
    execution_boundaries: [],
    risk_level: "low",
    requires_approval: false,
    approval_behavior: "none",
    ...overrides,
  };
}

function paletteProps(overrides: Partial<CommandPaletteProps> = {}): CommandPaletteProps {
  return {
    onClose: vi.fn(),
    query: "",
    onQueryChange: vi.fn(),
    capabilityRecommendations: [],
    operatorRunbooks: [],
    operatorMacros: [],
    starterPacks: [],
    workflows: [],
    skills: [],
    mcpServers: [],
    tools: [],
    catalogItems: [],
    executeRunbook: vi.fn(),
    queueComposerDraft: vi.fn(),
    runCapabilityAction: vi.fn(async () => true),
    ...overrides,
  };
}

describe("CommandPalette", () => {
  it("renders palette rows from recommendations, runbooks and workflows", () => {
    const recommendation: CapabilityRecommendation = {
      id: "rec-1",
      label: "Repair the fetch tool",
      description: "The fetch tool is blocked",
      action: { type: "toggle_skill", label: "Repair", name: "fetch" },
    };
    const runbook: RunbookInfo = {
      id: "rb-1",
      label: "Restart guardian",
      description: "Restarts the guardian service",
      source: "workflow",
      command: "Run restart guardian",
      availability: "ready",
    };
    render(<CommandPalette {...paletteProps({
      capabilityRecommendations: [recommendation],
      operatorRunbooks: [runbook],
      workflows: [workflowInfo()],
    })} />);

    expect(screen.getByText("Repair the fetch tool")).toBeInTheDocument();
    expect(screen.getByText("Restart guardian")).toBeInTheDocument();
    expect(screen.getByText("daily-brief")).toBeInTheDocument();
    expect(screen.getByText("recommendation")).toBeInTheDocument();
    expect(screen.getByText("runbook")).toBeInTheDocument();
    expect(screen.getByText("workflow")).toBeInTheDocument();
  });

  it("filters palette rows by the query across kind, label and detail", () => {
    render(<CommandPalette {...paletteProps({
      query: "guardian",
      operatorRunbooks: [{
        id: "rb-1",
        label: "Restart guardian",
        description: "Restarts the guardian service",
        source: "workflow",
        command: "Run restart guardian",
      }],
      workflows: [workflowInfo({ name: "daily-brief", description: "Collects the daily brief" })],
    })} />);

    expect(screen.getByText("Restart guardian")).toBeInTheDocument();
    expect(screen.queryByText("daily-brief")).not.toBeInTheDocument();
    expect(screen.queryByText("No matching capabilities or repair actions.")).not.toBeInTheDocument();
  });

  it("shows the empty state when nothing matches the query", () => {
    render(<CommandPalette {...paletteProps({
      query: "nothing-matches-this",
      workflows: [workflowInfo()],
    })} />);
    expect(screen.getByText("No matching capabilities or repair actions.")).toBeInTheDocument();
  });

  it("executes the matching runbook and closes when Draft is pressed on a runbook row", () => {
    const runbook: RunbookInfo = {
      id: "rb-1",
      label: "Restart guardian",
      description: "Restarts the guardian service",
      source: "workflow",
      command: "Run restart guardian",
      availability: "ready",
    };
    const onClose = vi.fn();
    const executeRunbook = vi.fn(async () => {});
    const queueComposerDraft = vi.fn();
    render(<CommandPalette {...paletteProps({
      operatorRunbooks: [runbook],
      onClose,
      executeRunbook,
      queueComposerDraft,
    })} />);

    fireEvent.click(screen.getByRole("button", { name: "Draft" }));

    expect(executeRunbook).toHaveBeenCalledWith(runbook);
    expect(queueComposerDraft).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
  });

  it("runs the row capability action through runCapabilityAction", () => {
    const action: CapabilityAction = { type: "install_catalog_item", label: "Install", name: "catalog-item-1" };
    const runCapabilityAction = vi.fn(async () => true);
    render(<CommandPalette {...paletteProps({
      capabilityRecommendations: [{
        id: "rec-1",
        label: "Install the pack",
        description: "The pack is available",
        action,
      }],
      runCapabilityAction,
    })} />);

    fireEvent.click(screen.getByRole("button", { name: "Install" }));

    expect(runCapabilityAction).toHaveBeenCalledWith(action);
  });

  it("closes from the backdrop and the close control, and reports query edits", () => {
    const onClose = vi.fn();
    const onQueryChange = vi.fn();
    render(<CommandPalette {...paletteProps({ onClose, onQueryChange })} />);

    fireEvent.click(screen.getByLabelText("Close capability palette"));
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(document.querySelector(".cockpit-overlay-backdrop") as Element);
    expect(onClose).toHaveBeenCalledTimes(2);

    fireEvent.change(screen.getByPlaceholderText(/Search commands/), { target: { value: "guardian" } });
    expect(onQueryChange).toHaveBeenCalledWith("guardian");
  });

  it("caps the rendered rows at forty entries", () => {
    const runbooks: RunbookInfo[] = Array.from({ length: 45 }, (_, index) => ({
      id: `rb-${index}`,
      label: `Runbook ${index}`,
      description: `Runbook number ${index}`,
      source: "workflow",
      command: `Run runbook ${index}`,
    }));
    render(<CommandPalette {...paletteProps({ operatorRunbooks: runbooks })} />);
    expect(screen.getByText("Runbook 0")).toBeInTheDocument();
    expect(screen.getByText("Runbook 39")).toBeInTheDocument();
    expect(screen.queryByText("Runbook 40")).not.toBeInTheDocument();
  });

  it("lists Coach records above the capability rows and opens the picked record", () => {
    const onOpenCoachRecord = vi.fn();
    const coachRecords = [{
      id: "coach-1", title: "Test assumptions", confirmed: 1, type: "principle", status: "active",
      data: "{}", thread_id: null, due_at: null, created_at: 1700000000000, updated_at: 1700000000000,
    }] as unknown as NonNullable<CommandPaletteProps["coachRecords"]>;
    render(<CommandPalette {...paletteProps({ query: "test", coachRecords, onOpenCoachRecord })} />);

    expect(screen.getByText("Test assumptions")).toBeTruthy();
    expect(screen.getByText("Coach record")).toBeTruthy();
    expect(screen.queryByText("No matching capabilities or repair actions.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open record" }));
    expect(onOpenCoachRecord).toHaveBeenCalledWith("coach-1");
  });

  it("keeps the empty state when there are no Coach records either", () => {
    render(<CommandPalette {...paletteProps({ query: "nothing", coachRecords: [] })} />);
    expect(screen.getByText("No matching capabilities or repair actions.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Open record" })).toBeNull();
  });
});
