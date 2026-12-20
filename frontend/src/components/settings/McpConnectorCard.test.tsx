import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { McpConnectorCard } from "./McpConnectorCard";
import { ConnectorAccounts } from "./ConnectorAccounts";
import { connectorsApi, ConnectorRequestError, type McpCard } from "../../lib/connectorsApi";

const SERVER = "tracker-7f3a";

function card(overrides: Partial<McpCard> = {}): McpCard {
  return {
    server: SERVER, connector_id: "mcp_tracker_7f3a", display_name: "Issue Tracker", state: "installed_off",
    enabled: false, connected: false, card_managed: true, sends_always_ask: true, packaged: false, package: null,
    allowed_count: 0, left_off: { name_collisions: 0, unshowable: 0, look_alike: 0 }, tools: [],
    manifest: { provider_kind: "mcp", data_classes: [], scopes: [], egress: [] }, ...overrides,
  };
}

const TOOLS = [
  { name: "create_issue", kind: "send" as const, allowed: false },
  { name: "search_issues", kind: "send" as const, allowed: false },
];

function fakeApi() {
  return {
    ...connectorsApi,
    list: vi.fn(async () => ({ connectors: [] })),
    mcpCards: vi.fn(async () => ({ cards: [card()] })),
    installMcp: vi.fn(async () => ({ card: card() })),
    turnOnMcp: vi.fn(async () => ({ card: card({ state: "on_no_tools" }) })),
    chooseMcpTools: vi.fn(async () => ({ card: card({ state: "on", allowed_count: 1 }) })),
    checkMcpAgain: vi.fn(async () => ({ card: card({ state: "on_no_tools" }) })),
  };
}

function aboveTheFold(container: HTMLElement): string {
  const clone = container.cloneNode(true) as HTMLElement;
  clone.querySelectorAll("details").forEach((node) => node.remove());
  return clone.textContent ?? "";
}

const STATES: Array<[string, McpCard, string, string | null]> = [
  ["installed, off", card(), "Installed. It can't do anything until you allow it.", "Turn on"],
  ["on, no tools allowed", card({ state: "on_no_tools", enabled: true, connected: true, tools: TOOLS }),
    "Connected. No tools allowed yet.", "Choose tools"],
  ["on", card({ state: "on", enabled: true, connected: true, allowed_count: 2,
    tools: TOOLS.map((tool) => ({ ...tool, allowed: true })) }), "2 tools allowed. Sends always ask you first.", "Change"],
  ["server down", card({ state: "server_down", enabled: true }), "The server isn't answering. Nothing was sent.", "Check again"],
  ["off in this setup", card({ state: "off_in_setup", enabled: true }), "Off in this setup.", null],
];

describe("McpConnectorCard", () => {
  it.each(STATES)("shows the %s state with its exact status line and button", (_name, value, status, button) => {
    const { container } = render(<McpConnectorCard card={value} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe(status);
    const buttons = within(container).queryAllByRole("button").filter((node) => !node.closest("details"));
    expect(buttons.map((node) => node.textContent)).toEqual(button ? [button] : []);
    const visible = aboveTheFold(container);
    for (const hidden of [SERVER, "mcp_tracker_7f3a", "create_issue", "external_tool_data", "mcp_server"]) {
      expect(visible).not.toContain(hidden);
    }
    expect((container.querySelector("details") as HTMLDetailsElement).open).toBe(false);
  });

  it("says one tool, not one tools", () => {
    render(<McpConnectorCard card={card({ state: "on", allowed_count: 1, tools: [{ ...TOOLS[1], allowed: true }] })}
      onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe("1 tool allowed. Sends always ask you first.");
  });

  it("does not claim every send asks for a server the card does not manage", () => {
    render(<McpConnectorCard card={card({ state: "on", allowed_count: 2, card_managed: false, sends_always_ask: false, tools: TOOLS })}
      onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe("2 tools allowed. Sends ask you first when approvals are on.");
  });

  it("turns on through its own route and refreshes", async () => {
    const api = fakeApi();
    const onChanged = vi.fn();
    render(<McpConnectorCard card={card()} onChanged={onChanged} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(api.turnOnMcp).toHaveBeenCalledWith(SERVER));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(api.chooseMcpTools).not.toHaveBeenCalled();
  });

  it("checks a server that isn't answering again", async () => {
    const api = fakeApi();
    render(<McpConnectorCard card={card({ state: "server_down", enabled: true })} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(api.checkMcpAgain).toHaveBeenCalledWith(SERVER));
  });

  it("lists every tool as asking first and allows only the ticked ones", async () => {
    const api = fakeApi();
    render(<McpConnectorCard card={card({ state: "on_no_tools", enabled: true, connected: true, tools: TOOLS })}
      onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose tools" }));
    const form = screen.getByRole("form", { name: "Choose tools" });
    expect(form.textContent).toContain("create_issue: asks you first, every time");
    expect(form.textContent).toContain("search_issues: asks you first, every time");
    expect(form.textContent).not.toContain("only the tools you pick");  // already card-managed
    const boxes = within(form).getAllByRole("checkbox") as HTMLInputElement[];
    expect(boxes.map((box) => box.checked)).toEqual([false, false]);
    fireEvent.click(boxes[1]);
    fireEvent.click(within(form).getByRole("button", { name: "Allow these" }));
    await waitFor(() => expect(api.chooseMcpTools).toHaveBeenCalledWith(SERVER, ["search_issues"]));
    await waitFor(() => expect(screen.getAllByRole("status").map((node) => node.textContent)).toContain("Saved."));
  });

  it("Change starts from the tools already allowed", () => {
    render(<McpConnectorCard card={card({ state: "on", enabled: true, connected: true, allowed_count: 1,
      tools: [TOOLS[0], { ...TOOLS[1], allowed: true }] })} onChanged={() => {}} api={fakeApi()} />);
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    const boxes = within(screen.getByRole("form", { name: "Choose tools" })).getAllByRole("checkbox") as HTMLInputElement[];
    expect(boxes.map((box) => box.checked)).toEqual([false, true]);
  });

  it("says plainly when a choice is refused and nothing changed", async () => {
    const api = fakeApi();
    api.chooseMcpTools.mockRejectedValueOnce(new ConnectorRequestError(409, "mcp_tool_not_listed"));
    render(<McpConnectorCard card={card({ state: "on_no_tools", enabled: true, connected: true, tools: TOOLS })}
      onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose tools" }));
    fireEvent.click(screen.getByRole("button", { name: "Allow these" }));
    await waitFor(() => expect(screen.getAllByRole("status").map((node) => node.textContent))
      .toContain("The server no longer lists one of those tools. Nothing changed."));
  });

  it("offers no button for a packaged server and says where to change it, under Details", () => {
    const { container } = render(<McpConnectorCard card={card({ packaged: true, package: "Hermes GitHub MCP" })}
      onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe("Installed. It can't do anything until you allow it.");
    expect(within(container).queryAllByRole("button").filter((node) => !node.closest("details"))).toEqual([]);
    expect((container.querySelector("details") as HTMLElement).textContent).toContain("Managed by Hermes GitHub MCP.");
  });

  it("keeps the data class words and the MCP path under Details", () => {
    const { container } = render(<McpConnectorCard card={card({ state: "on", allowed_count: 1, tools: [{ ...TOOLS[1], allowed: true }],
      manifest: { provider_kind: "mcp", data_classes: ["external_tool_data"], scopes: [], egress: [] } })}
      onChanged={() => {}} api={fakeApi()} />);
    const details = container.querySelector("details") as HTMLElement;
    expect(details.textContent).toContain("whatever this server's tools read and send");
    expect(details.textContent).toContain("only through your MCP settings, with your approvals and the audit log");
  });
});

describe("McpConnectorCard taking over a server added elsewhere", () => {
  const legacy = (overrides: Partial<McpCard> = {}) => card({ card_managed: false, sends_always_ask: false, ...overrides });

  it("says what changes before Turn on, and turns on only when confirmed", async () => {
    const api = fakeApi();
    render(<McpConnectorCard card={legacy()} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    const group = screen.getByRole("group", { name: "Turn on with the card" });
    expect(group.textContent).toContain("From now on, only the tools you pick here are available, and each one asks you first, every time.");
    expect(api.turnOnMcp).not.toHaveBeenCalled();
    fireEvent.click(within(group).getByRole("button", { name: "Turn on with no tools" }));
    await waitFor(() => expect(api.turnOnMcp).toHaveBeenCalledWith(SERVER));
  });

  it("Not now leaves it as it was", () => {
    const api = fakeApi();
    render(<McpConnectorCard card={legacy()} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Turn on" }));
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(screen.queryByRole("group", { name: "Turn on with the card" })).not.toBeInTheDocument();
    expect(api.turnOnMcp).not.toHaveBeenCalled();
  });

  it("says the same in Change before the first choice", () => {
    render(<McpConnectorCard card={legacy({ state: "on", enabled: true, connected: true, allowed_count: 2,
      tools: TOOLS.map((tool) => ({ ...tool, allowed: true })) })} onChanged={() => {}} api={fakeApi()} />);
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    expect(screen.getByRole("form", { name: "Choose tools" }).textContent).toContain("From now on, only the tools you pick here are available");
  });

  it("counts tools left off the card and says they are still available until tools are chosen", () => {
    const { container } = render(<McpConnectorCard card={legacy({ state: "on", enabled: true, connected: true, allowed_count: 4,
      left_off: { name_collisions: 2, unshowable: 1, look_alike: 0 }, tools: [{ ...TOOLS[1], allowed: true }] })} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe("4 tools allowed. Sends ask you first when approvals are on.");
    const details = (container.querySelector("details") as HTMLElement).textContent;
    expect(details).toContain("2 tools left off because their names collide. They are still available until you choose tools here.");
    expect(details).toContain("1 tool left off because their names can't be shown plainly.");
  });

  it("on a card-managed server, tools left off can't be allowed", () => {
    const { container } = render(<McpConnectorCard card={card({ state: "on_no_tools", enabled: true, connected: true,
      left_off: { name_collisions: 2, unshowable: 0, look_alike: 0 } })} onChanged={() => {}} api={fakeApi()} />);
    expect((container.querySelector("details") as HTMLElement).textContent)
      .toContain("2 tools left off because their names collide. They can't be allowed.");
  });

  it("says a confusable name is left off because it can pass for letters of another script", () => {
    const { container } = render(<McpConnectorCard card={card({ state: "on_no_tools", enabled: true, connected: true,
      left_off: { name_collisions: 0, unshowable: 0, look_alike: 1 } })} onChanged={() => {}} api={fakeApi()} />);
    expect((container.querySelector("details") as HTMLElement).textContent)
      .toContain("1 tool left off because their names can pass for letters of another script. They can't be allowed.");
  });
});

describe("ConnectorAccounts with MCP cards", () => {
  it("shows each installed MCP server as a card next to the SDK connectors", async () => {
    const api = fakeApi();
    render(<ConnectorAccounts api={api} />);
    expect(await screen.findByRole("region", { name: "Issue Tracker" })).toBeInTheDocument();
    expect(api.list).toHaveBeenCalledTimes(1);
    expect(api.mcpCards).toHaveBeenCalledTimes(1);
  });

  it("offers Add an MCP server under Accounts", async () => {
    render(<ConnectorAccounts api={fakeApi()} />);
    expect(await screen.findByRole("form", { name: "Add an MCP server" })).toBeInTheDocument();
  });

  it("still shows the MCP cards when the connector list fails", async () => {
    const api = fakeApi();
    api.list.mockRejectedValueOnce(new Error("offline"));
    render(<ConnectorAccounts api={api} />);
    expect(await screen.findByRole("region", { name: "Issue Tracker" })).toBeInTheDocument();
    expect(screen.getByText("Couldn't refresh connectors. Showing what Seraph last knew.")).toBeInTheDocument();
  });
});
