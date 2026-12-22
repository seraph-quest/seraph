import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { CommandSearchModal } from "./CommandSearchModal";

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  return {
    apiFetch,
  } as unknown as SeraphHostBridge;
}

describe("CommandSearchModal", () => {
  it("queries /api/catalog/search, filters by kind, and dispatches selection via keyboard", async () => {
    const apiFetch = vi.fn().mockImplementation(async (url: string) => {
      if (url.includes("kind=setting")) {
        return new Response(
          JSON.stringify({
            query: "quiet",
            kind: "setting",
            total: 1,
            items: [
              {
                id: "setting.interruption_mode",
                kind: "setting",
                title: "Interruption Mode",
                description: "Control focus interruptions.",
                target_section: "general",
                focus_target: "setting.interruption_mode",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          query: "",
          total: 2,
          items: [
            {
              id: "connection:telegram",
              kind: "connection",
              title: "Telegram",
              description: "Telegram bot pairing.",
              target_section: "connectors",
              focus_target: "connector:telegram",
            },
            {
              id: "skill:daily-briefing",
              kind: "skill",
              title: "daily-briefing",
              description: "Daily briefing skill.",
              installed: true,
              status: "enabled",
              target_section: "extensions",
              focus_target: "skill:daily-briefing",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    const onClose = vi.fn();
    const onSelectEntry = vi.fn();
    render(
      <CommandSearchModal
        bridge={makeBridge(apiFetch)}
        open
        onClose={onClose}
        onSelectEntry={onSelectEntry}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("search-result-connection:telegram")).toBeInTheDocument();
    });

    // Switch kind filter to Settings
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    await waitFor(() => {
      expect(screen.getByTestId("search-result-setting.interruption_mode")).toBeInTheDocument();
    });

    // Press Enter to activate selected entry
    fireEvent.keyDown(screen.getByTestId("command-search-modal"), { key: "Enter" });
    expect(onSelectEntry).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "setting.interruption_mode",
        target_section: "general",
      }),
    );
    expect(onClose).toHaveBeenCalled();
  });
});
