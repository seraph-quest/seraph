import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { McpInstallForm } from "./McpInstallForm";
import { connectorsApi, ConnectorRequestError, type McpCard } from "../../lib/connectorsApi";

function fakeApi() {
  return { ...connectorsApi, installMcp: vi.fn(async () => ({ card: {} as McpCard })) };
}

function fill(name: string, url: string) {
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: name } });
  fireEvent.change(screen.getByLabelText("URL"), { target: { value: url } });
  fireEvent.click(screen.getByRole("button", { name: "Add MCP server" }));
}

describe("McpInstallForm", () => {
  it("sits under a closed fold and says adding gives Seraph nothing", () => {
    const { container } = render(<McpInstallForm onInstalled={() => {}} api={fakeApi()} />);
    const details = container.querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(details.textContent).toContain("It starts off, with no tools allowed. Adding it gives Seraph nothing.");
  });

  it("adds through the card's install route with the name and URL only", async () => {
    const api = fakeApi();
    const onInstalled = vi.fn();
    render(<McpInstallForm onInstalled={onInstalled} api={api} />);
    fill(" tracker ", " https://mcp.example.com/mcp ");
    await waitFor(() => expect(api.installMcp).toHaveBeenCalledWith("tracker", "https://mcp.example.com/mcp"));
    expect(onInstalled).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status").textContent)
      .toBe("Added. It's off and can't do anything until you allow it on its Accounts card.");
    expect((screen.getByLabelText("Name") as HTMLInputElement).value).toBe("");
  });

  it("checks the name and URL before sending anything", () => {
    const api = fakeApi();
    render(<McpInstallForm onInstalled={() => {}} api={api} />);
    fill("bad name!", "https://mcp.example.com/mcp");
    fill("tracker", "  ");
    expect(api.installMcp).not.toHaveBeenCalled();
    expect(screen.getByRole("status").textContent)
      .toBe("A name (letters, numbers, dots, dashes or underscores) and a URL are both needed.");
  });

  it.each([
    [new ConnectorRequestError(409, "mcp_server_exists"), "A server with that name is already added. Nothing changed."],
    [new ConnectorRequestError(400, "mcp_endpoint_refused"), "Seraph won't connect to that address. Nothing changed."],
    [new TypeError("offline"), "Couldn't reach Seraph to add the server. Nothing changed."],
  ])("says plainly when adding is refused: %s", async (failure, text) => {
    const api = fakeApi();
    api.installMcp.mockRejectedValueOnce(failure);
    const onInstalled = vi.fn();
    render(<McpInstallForm onInstalled={onInstalled} api={api} />);
    fill("tracker", "https://mcp.example.com/mcp");
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe(text));
    expect(onInstalled).not.toHaveBeenCalled();
  });
});
