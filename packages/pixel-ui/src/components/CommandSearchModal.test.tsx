import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone } from "../types";
import { CommandSearchModal, statusBadgeTone } from "./CommandSearchModal";

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  return {
    apiFetch,
  } as unknown as SeraphHostBridge;
}

describe("CommandSearchModal", () => {
  it("fetches index once with limit=500, filters tabs and queries client-side in 0ms, and dispatches selection via keyboard", async () => {
    const apiFetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          query: "",
          total: 5,
          items: [
            {
              id: "tool:web_search",
              kind: "tool",
              title: "web_search",
              subtitle: "Native Tool · web",
              description: "Search the web.",
              installed: true,
              target_view: "armory",
              focus_target: "tool:web_search",
            },
            {
              id: "skill:daily-briefing",
              kind: "skill",
              title: "daily-briefing",
              subtitle: "Installed Skill",
              description: "Daily briefing skill.",
              installed: true,
              status: "enabled",
              target_section: "extensions",
              focus_target: "skill:daily-briefing",
            },
            {
              id: "setting.interruption_mode",
              kind: "setting",
              title: "Interruption Mode",
              subtitle: "Settings · General",
              description: "Control focus interruptions.",
              target_section: "general",
              focus_target: "setting.interruption_mode",
              tags: ["setting", "quiet"],
            },
            {
              id: "connection:telegram",
              kind: "connection",
              title: "Telegram",
              subtitle: "Built-in Connection",
              description: "Telegram bot pairing.",
              target_section: "connectors",
              focus_target: "connector:telegram",
            },
            {
              id: "mcp:disabled-server",
              kind: "connection",
              title: "Disabled MCP",
              subtitle: "MCP Server",
              description: "Configured but disabled MCP server.",
              installed: true,
              status: "disabled",
              target_section: "connectors",
              focus_target: "mcp:disabled-server",
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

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

    // Fetched exactly once with limit=500
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(apiFetch.mock.calls[0][0]).toBe("/api/catalog/search?limit=500");

    // Centered Spotlight modal classes
    const backdrop = screen.getByTestId("command-search-modal");
    expect(backdrop).toHaveClass("px-search-modal-backdrop");
    expect(screen.getByRole("dialog", { name: "Universal Search" })).toHaveClass("px-search-modal");

    // Empty-query kind priority: connections before settings before skills before tools
    const resultIds = screen
      .getAllByRole("option")
      .map((el) => el.getAttribute("data-testid"));
    expect(resultIds).toEqual([
      "search-result-mcp:disabled-server",
      "search-result-connection:telegram",
      "search-result-setting.interruption_mode",
      "search-result-skill:daily-briefing",
      "search-result-tool:web_search",
    ]);

    // Subtitle rendered cleanly
    expect(screen.getByText("Built-in Connection")).toBeInTheDocument();
    expect(screen.getByText("MCP Server")).toBeInTheDocument();

    // False-green badge fix: disabled MCP with installed=true must NOT be green (px-badge--ready)
    const disabledRow = screen.getByTestId("search-result-mcp:disabled-server");
    const disabledStatusBadge = disabledRow.querySelector(".px-badge");
    expect(disabledStatusBadge).toHaveTextContent("disabled");
    expect(disabledStatusBadge).toHaveClass("px-badge--off");
    expect(disabledStatusBadge).not.toHaveClass("px-badge--ready");

    // Category pill ("connection") must be neutral px-badge--off, NOT green
    const telegramRow = screen.getByTestId("search-result-connection:telegram");
    const categoryBadge = telegramRow.querySelector(".px-badge");
    expect(categoryBadge).toHaveTextContent("connection");
    expect(categoryBadge).toHaveClass("px-badge--off");
    expect(categoryBadge).not.toHaveClass("px-badge--ready");

    // Enabled skill status badge IS green (px-badge--ready)
    const skillRow = screen.getByTestId("search-result-skill:daily-briefing");
    const skillStatusBadge = skillRow.querySelector(".px-badge");
    expect(skillStatusBadge).toHaveTextContent("enabled");
    expect(skillStatusBadge).toHaveClass("px-badge--ready");

    // Switch kind filter to Settings — 0ms client-side, zero extra fetches
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    expect(screen.getByTestId("search-result-setting.interruption_mode")).toBeInTheDocument();
    expect(screen.queryByTestId("search-result-connection:telegram")).not.toBeInTheDocument();
    expect(apiFetch).toHaveBeenCalledTimes(1);

    // Filter by query — still zero extra fetches
    fireEvent.change(
      screen.getByRole("searchbox", { name: /Search connections/i }),
      { target: { value: "quiet" } },
    );
    expect(screen.getByTestId("search-result-setting.interruption_mode")).toBeInTheDocument();
    expect(apiFetch).toHaveBeenCalledTimes(1);

    // Press Enter to activate selected entry
    fireEvent.keyDown(backdrop, { key: "Enter" });
    expect(onSelectEntry).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "setting.interruption_mode",
        target_section: "general",
      }),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("maps status strings to explicit badge tones without false-green badges", () => {
    expect(statusBadgeTone("connected")).toBe(BadgeTone.Ready);
    expect(statusBadgeTone("ready")).toBe(BadgeTone.Ready);
    expect(statusBadgeTone("active")).toBe(BadgeTone.Ready);
    expect(statusBadgeTone("enabled")).toBe(BadgeTone.Ready);
    expect(statusBadgeTone("disabled")).toBe(BadgeTone.Off);
    expect(statusBadgeTone("off")).toBe(BadgeTone.Off);
    expect(statusBadgeTone("available")).toBe(BadgeTone.Off);
    expect(statusBadgeTone("not_configured")).toBe(BadgeTone.Off);
    expect(statusBadgeTone("degraded")).toBe(BadgeTone.NeedsYou);
    expect(statusBadgeTone("error")).toBe(BadgeTone.Blocked);
    expect(statusBadgeTone("blocked")).toBe(BadgeTone.Blocked);
  });

  it("matches extra tag keywords client-side and renders truncation notice when total exceeds items", async () => {
    const apiFetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          query: "",
          total: 525,
          items: [
            {
              id: "pack:seraph.hermes-session-memory",
              kind: "pack",
              title: "Hermes Session Memory",
              subtitle: "Extension Pack",
              description: "Session memory pack.",
              status: "available",
              tags: ["pack", "extension", "plugin", "seraph.hermes-session-memory"],
            },
            {
              id: "routine:daily_briefing",
              kind: "routine",
              title: "Daily Briefing",
              subtitle: "Proactive Routine",
              description: "Morning summary.",
              tags: ["routine", "briefing", "daily", "proactive", "morning", "evening", "schedule"],
            },
            {
              id: "routine:source_watches",
              kind: "routine",
              title: "Source Watches & Feeds",
              subtitle: "Proactive Routine",
              description: "Scheduled monitoring.",
              tags: ["routine", "watch", "source", "feeds", "feed", "monitor", "research"],
            },
          ],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    render(
      <CommandSearchModal
        bridge={makeBridge(apiFetch)}
        open
        onClose={vi.fn()}
        onSelectEntry={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("command-search-truncated")).toHaveTextContent(
        "Showing 3 of 525 indexed items.",
      );
    });

    const input = screen.getByRole("searchbox", { name: /Search connections/i });

    fireEvent.change(input, { target: { value: "plugin" } });
    expect(screen.getByTestId("search-result-pack:seraph.hermes-session-memory")).toBeInTheDocument();
    expect(screen.queryByTestId("search-result-routine:daily_briefing")).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "evening" } });
    expect(screen.getByTestId("search-result-routine:daily_briefing")).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "schedule" } });
    expect(screen.getByTestId("search-result-routine:daily_briefing")).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "research" } });
    expect(screen.getByTestId("search-result-routine:source_watches")).toBeInTheDocument();

    expect(apiFetch).toHaveBeenCalledTimes(1);
  });
});
