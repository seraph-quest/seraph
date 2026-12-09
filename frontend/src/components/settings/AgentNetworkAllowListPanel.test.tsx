import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { API_URL } from "../../config/constants";
import { AgentNetworkAllowListPanel, draftEntry } from "./AgentNetworkAllowListPanel";

const TCP = { kind: "this_computer", protocol: "tcp", port: 11434 } as const;
const LAN = { kind: "local_network", address: "192.168.1.50" } as const;

function payload(entries: unknown[], extra: Record<string, unknown> = {}) {
  return {
    schema_version: "seraph.agent-network-allowlist.v1", entries, effective_entries: entries, inactive_entries: [],
    status: entries.length ? "active" : "empty", inactive_reason: null, inactive_detail: null, error_code: null,
    consent_note: entries.length ? "You also allowed: 127.0.0.1:11434 (TCP) on this computer." : null,
    refused_ports: [80, 443, 2019, 8003, 8004], ...extra,
  };
}
function response(value: unknown, status = 200) {
  return { ok: status < 400, status, json: async () => value } as Response;
}
afterEach(() => vi.unstubAllGlobals());

describe("AgentNetworkAllowListPanel", () => {
  it("is empty by default and saves an added port as the full list", async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
      response(init?.method === "PUT" ? payload([TCP]) : payload([])));
    vi.stubGlobal("fetch", fetch);
    render(<AgentNetworkAllowListPanel />);
    expect(await screen.findByText("None allowed (default).")).toBeInTheDocument();
    expect(screen.getByText("Always refused ports: 80, 443, 2019, 8003, 8004.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Allow-list entry value"), { target: { value: "11434" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText("127.0.0.1:11434 (TCP) on this computer")).toBeInTheDocument();
    const put = fetch.mock.calls.find(([, init]) => init?.method === "PUT")!;
    expect(put[0]).toBe(`${API_URL}/api/settings/agent-network-allowlist`);
    expect(JSON.parse(String(put[1]?.body))).toEqual({ entries: [TCP] });
    expect(screen.getByText(/Approvals say: You also allowed: 127\.0\.0\.1:11434 \(TCP\)/)).toBeInTheDocument();
  });

  it("shows the validator's refusal, inactive entries and an allow-list that is off without internet", async () => {
    const stored = payload([TCP, LAN], {
      status: "inactive", inactive_reason: "internet_off", effective_entries: [], consent_note: null,
      inactive_detail: "Internet: off. Reason: pasta is not installed (install the passt package to allow it).",
      inactive_entries: [{ entry: LAN, reason: "address_this_computer" }],
    });
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === "PUT"
      ? response({ detail: { code: "agent_network_allowlist_invalid", reason: "seraph_port", entry: 2,
          message: "port 8004 is Seraph's own (or its ingress's) and can never be allowed" } }, 422)
      : response(stored));
    vi.stubGlobal("fetch", fetch);
    render(<AgentNetworkAllowListPanel />);
    expect(await screen.findByText(/Inactive: Internet: off\. Reason: pasta is not installed/)).toBeInTheDocument();
    expect(screen.getByText("not in effect: this address now belongs to this computer")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Allow-list entry value"), { target: { value: "8004" } });
    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: port 8004 is Seraph's own");
    expect(screen.getByText("192.168.1.50 on your local network (all ports)")).toBeInTheDocument();
  });

  it("removes an entry by saving the rest and checks the add form before any request", async () => {
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
      response(init?.method === "PUT" ? payload([LAN]) : payload([TCP, LAN])));
    vi.stubGlobal("fetch", fetch);
    render(<AgentNetworkAllowListPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Remove 127.0.0.1:11434 (TCP) on this computer" }));
    await waitFor(() => expect(screen.queryByText("127.0.0.1:11434 (TCP) on this computer")).not.toBeInTheDocument());
    const put = fetch.mock.calls.find(([, init]) => init?.method === "PUT")!;
    expect(JSON.parse(String(put[1]?.body))).toEqual({ entries: [LAN] });
    expect(draftEntry("local_network", "printer.lan")).toBe("Enter one IPv4 address, for example 192.168.1.50.");
    expect(draftEntry("udp", "70000")).toBe("Enter a port from 1 to 65535.");
    expect(draftEntry("udp", " 5353 ")).toEqual({ kind: "this_computer", protocol: "udp", port: 5353 });
  });
});
