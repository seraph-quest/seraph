import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { ExtensionsTab } from "./ExtensionsTab";

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
  return { apiFetch } as unknown as SeraphHostBridge;
}

describe("ExtensionsTab", () => {
  it("lists skills and catalog items and installs a bundled catalog item", async () => {
    const apiFetch = vi.fn().mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/skills") {
        return new Response(
          JSON.stringify({ skills: [{ name: "daily-briefing", description: "Morning summary", enabled: true }] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/catalog") {
        return new Response(
          JSON.stringify({
            items: [
              { name: "research-pack", type: "extension_pack", description: "Research pack", installed: false, bundled: true },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url === "/api/catalog/install/research-pack" && init?.method === "POST") {
        return new Response(JSON.stringify({ status: "installed" }), {
          status: 201,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("{}", { status: 404 });
    });

    render(<ExtensionsTab bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("daily-briefing")).toBeInTheDocument();
    expect(await screen.findByText("research-pack")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Install" }));
    await waitFor(() => {
      expect(screen.getByTestId("extensions-notice")).toHaveTextContent('Installed "research-pack".');
    });
  });

  it("surfaces HTTP 401/500 errors instead of showing a silent empty state", async () => {
    const apiFetch = vi.fn().mockResolvedValue(new Response("Unauthorized", { status: 401 }));
    render(<ExtensionsTab bridge={makeBridge(apiFetch)} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("HTTP 401");
  });
});
