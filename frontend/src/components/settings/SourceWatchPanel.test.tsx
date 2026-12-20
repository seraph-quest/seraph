import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SourceWatchPanel } from "./SourceWatchPanel";

function response(payload: unknown, ok = true) {
  return { ok, json: async () => payload };
}

describe("SourceWatchPanel", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("uses loaded goal labels and revisions instead of asking the operator for IDs", async () => {
    fetchMock
      .mockResolvedValueOnce(response([{
        id: "goal-1",
        title: "Ship the report",
        revision: 6,
        status: "active",
        children: [],
      }]))
      .mockResolvedValueOnce(response([]));

    render(<SourceWatchPanel />);
    expect(await screen.findByRole("combobox", { name: "Guardian goal" })).toHaveValue("goal-1");
    expect(screen.queryByLabelText("Guardian goal id")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Guardian goal revision")).not.toBeInTheDocument();
    expect(screen.getByText(/Ship the report · revision 6/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Guardian source"), { target: { value: "notes/plan.md" } });
    fireEvent.click(screen.getByRole("button", { name: "Add watch" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === "POST")).toBe(true));
    const postCall = fetchMock.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === "POST");
    expect(JSON.parse(String((postCall?.[1] as RequestInit).body))).toMatchObject({
      goal_id: "goal-1",
      expected_goal_revision: 6,
      schedule: { cron: "0 * * * *", timezone: expect.any(String) },
    });
  });
  it("works out the next run again each minute", async () => {
    // Only the clock and the minute interval are fake; the reads still resolve normally.
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
    vi.setSystemTime(new Date("2026-12-09T10:59:30Z"));
    const watch = {
      id: "w1", goal_id: "goal-1", goal_revision: 6, plan_revision: 1, state: "active", write_mode: "approval_each_run",
      sources: [{ source_key: "primary", kind: "workspace_text", target: "notes/plan.md" }],
      schedule: { cron: "0 * * * *", timezone: "UTC", enabled: true }, last_status: null,
    };
    fetchMock.mockImplementation(async (input: unknown) => (String(input).endsWith("/api/goals/tree")
      ? response([{ id: "goal-1", title: "Ship the report", revision: 6, status: "active", children: [] }])
      : response([watch])));
    const format = (iso: string) => new Intl.DateTimeFormat(undefined, { timeZone: "UTC", dateStyle: "medium", timeStyle: "short" }).format(new Date(iso));
    const before = `Ship the report, watching notes/plan.md: next run ${format("2026-12-09T11:00:00Z")}.`;
    const after = `Ship the report, watching notes/plan.md: next run ${format("2026-12-09T12:00:00Z")}.`;
    render(<SourceWatchPanel />);
    // findByText still works with setInterval faked: it re-checks on DOM changes
    // through its MutationObserver, and its own timeout uses the real setTimeout.
    expect(await screen.findByText(before)).toBeInTheDocument();
    act(() => { vi.advanceTimersByTime(60_000); });
    expect(screen.getByText(after)).toBeInTheDocument();
    expect(screen.queryByText(before)).not.toBeInTheDocument();
  });
});
