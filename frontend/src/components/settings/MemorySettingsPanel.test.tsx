import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemorySettingsPanel } from "./MemorySettingsPanel";
import { useChatStore } from "../../stores/chatStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";

vi.mock("../../lib/api", () => ({
  apiFetch: vi.fn(),
}));

import { apiFetch } from "../../lib/api";

const mockApiFetch = vi.mocked(apiFetch);

describe("MemorySettingsPanel", () => {
  afterEach(() => {
    vi.clearAllMocks();
    useCockpitLayoutStore.setState({ activeSection: "home" });
    useChatStore.setState({ settingsPanelOpen: true });
  });

  it("renders fetched memory items and opens Library on click", async () => {
    mockApiFetch.mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/memory/records")) {
        return new Response(
          JSON.stringify({
            items: [
              { id: "m1", kind: "goal", summary: "Build AGI research workflow" },
              { id: "m2", kind: "preference", summary: "Prefer RPG pixel HUD" },
            ],
          }),
          { status: 200 },
        );
      }
      if (url.includes("/api/memory/dreaming/status")) {
        return new Response(
          JSON.stringify({
            summary: null,
            last_run_at: null,
            created_count: 0,
            merged_count: 0,
            capability_suggestions: [],
          }),
          { status: 200 },
        );
      }
      return new Response("{}", { status: 404 });
    });

    render(<MemorySettingsPanel />);
    expect(await screen.findByText(/Showing 2 recent saved memory items/)).toBeInTheDocument();
    expect(screen.getByText("Build AGI research workflow")).toBeInTheDocument();
    expect(screen.getByText("[goal]")).toBeInTheDocument();
    expect(await screen.findByText(/No Dreaming synthesis run recorded yet/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open Library" }));
    expect(useCockpitLayoutStore.getState().activeSection).toBe("library");
    expect(useChatStore.getState().settingsPanelOpen).toBe(false);
  });

  it("renders Dreaming status, review suggestions, and refreshes after Run synthesis now", async () => {
    let synthesized = false;
    mockApiFetch.mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/memory/records")) {
        return new Response(
          JSON.stringify({
            items: synthesized
              ? [{ id: "m3", kind: "pattern", summary: "Morning deep-work block" }]
              : [{ id: "m1", kind: "goal", summary: "Initial note" }],
          }),
          { status: 200 },
        );
      }
      if (url.includes("/api/memory/dreaming/status")) {
        return new Response(
          JSON.stringify(
            synthesized
              ? {
                  summary: "Consolidated 2 daily reflections into a recurring morning focus pattern.",
                  last_run_at: "2026-12-17T10:30:00Z",
                  created_count: 1,
                  merged_count: 2,
                  capability_suggestions: [
                    { title: "Calendar morning block", summary: "Suggest protecting 09:00-11:00" },
                  ],
                }
              : {
                  summary: "Initial synthesis complete.",
                  last_run_at: "2026-12-16T03:00:00Z",
                  created_count: 0,
                  merged_count: 1,
                  capability_suggestions: [],
                },
          ),
          { status: 200 },
        );
      }
      if (url.includes("/api/memory/dreaming/run") && init?.method === "POST") {
        synthesized = true;
        return new Response(JSON.stringify({ outcome: "succeeded" }), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    });

    render(<MemorySettingsPanel />);
    expect(await screen.findByText("Initial synthesis complete.")).toBeInTheDocument();
    expect(screen.getByTestId("dreaming-status-text")).toHaveTextContent("Created 0 · Merged 1");

    fireEvent.click(screen.getByRole("button", { name: "Run synthesis now" }));

    expect(
      await screen.findByText("Consolidated 2 daily reflections into a recurring morning focus pattern."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("dreaming-status-text")).toHaveTextContent("Created 1 · Merged 2");
    expect(screen.getByText("Capability suggestions (for review)")).toBeInTheDocument();
    expect(screen.getByText("Calendar morning block: Suggest protecting 09:00-11:00")).toBeInTheDocument();
    expect(await screen.findByText("Morning deep-work block")).toBeInTheDocument();
  });

  it("renders empty and degraded fallback states cleanly", async () => {
    mockApiFetch.mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/api/memory/records")) {
        return new Response(JSON.stringify({ records: [] }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    const { rerender } = render(<MemorySettingsPanel />);
    expect(await screen.findByText(/No memories saved yet/)).toBeInTheDocument();

    mockApiFetch.mockImplementation(async () => new Response("{}", { status: 503 }));
    rerender(<MemorySettingsPanel key="err" />);
    expect(await screen.findByText(/Keyword and sourced-fact memory run automatically/)).toBeInTheDocument();
    expect(await screen.findByText(/Dreaming synthesis status is unavailable right now/)).toBeInTheDocument();

    const abortErr = new DOMException("Aborted", "AbortError");
    mockApiFetch.mockRejectedValue(abortErr);
    rerender(<MemorySettingsPanel key="abort" />);
    await waitFor(() => {
      expect(screen.getByTestId("memory-settings-panel")).toBeInTheDocument();
    });
  });

  it("reports failure or skip accurately when Dreaming run returns 200 with failed or skipped outcome", async () => {
    let runOutcome: { outcome: string; reason?: string } = { outcome: "failed", reason: "ValueError" };
    mockApiFetch.mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/api/memory/records")) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      if (url.includes("/api/memory/dreaming/status")) {
        return new Response(JSON.stringify({ has_run: false, capability_suggestions: [] }), { status: 200 });
      }
      if (url.includes("/api/memory/dreaming/run") && init?.method === "POST") {
        return new Response(JSON.stringify(runOutcome), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    });

    render(<MemorySettingsPanel />);
    await screen.findByText(/No Dreaming synthesis run recorded yet/);

    fireEvent.click(screen.getByRole("button", { name: "Run synthesis now" }));
    expect(await screen.findByText(/Dreaming synthesis failed/)).toBeInTheDocument();
    expect(screen.queryByText("Dreaming synthesis complete.")).toBeNull();

    runOutcome = { outcome: "skipped", reason: "insufficient_signals" };
    fireEvent.click(screen.getByRole("button", { name: "Run synthesis now" }));
    expect(await screen.findByText(/Dreaming synthesis skipped: not enough new cross-source signals yet\./)).toBeInTheDocument();
    expect(screen.queryByText("Dreaming synthesis complete.")).toBeNull();
  });
});
