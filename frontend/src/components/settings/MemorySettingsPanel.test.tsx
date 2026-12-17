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
    mockApiFetch.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          items: [
            { id: "m1", kind: "goal", summary: "Build AGI research workflow" },
            { id: "m2", kind: "preference", summary: "Prefer RPG pixel HUD" },
          ],
        }),
        { status: 200 },
      ),
    );

    render(<MemorySettingsPanel />);
    expect(await screen.findByText(/Showing 2 recent saved memory items/)).toBeInTheDocument();
    expect(screen.getByText("Build AGI research workflow")).toBeInTheDocument();
    expect(screen.getByText("[goal]")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open Library" }));
    expect(useCockpitLayoutStore.getState().activeSection).toBe("library");
    expect(useChatStore.getState().settingsPanelOpen).toBe(false);
  });

  it("renders empty and degraded fallback states cleanly", async () => {
    mockApiFetch.mockResolvedValueOnce(new Response(JSON.stringify({ records: [] }), { status: 200 }));
    const { rerender } = render(<MemorySettingsPanel />);
    expect(await screen.findByText(/No memories saved yet/)).toBeInTheDocument();

    mockApiFetch.mockResolvedValueOnce(new Response("{}", { status: 503 }));
    rerender(<MemorySettingsPanel key="err" />);
    expect(await screen.findByText(/Keyword and sourced-fact memory run automatically/)).toBeInTheDocument();

    const abortErr = new DOMException("Aborted", "AbortError");
    mockApiFetch.mockRejectedValueOnce(abortErr);
    rerender(<MemorySettingsPanel key="abort" />);
    await waitFor(() => {
      expect(screen.getByTestId("memory-settings-panel")).toBeInTheDocument();
    });
  });
});
