import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AccountsConnectorCard } from "./AccountsConnectorCard";
import { connectorsApi, type ConnectorConnection, type ConnectorItem, type ConnectorSend, type SendReview } from "../../lib/connectorsApi";

const CONNECTION_ID = "c0ffee00c0ffee00c0ffee00c0ffee00";
const GRANT_ID = "grant-1234-abcd";
const SCOPES = [
  { scope: "channels:history", why: "Read messages in channels you pick." },
  { scope: "channels:read", why: "List channels so you can pick them." },
  { scope: "chat:write", why: "Post the exact message you approve." },
];

function item(overrides: Partial<ConnectorItem> = {}, connections: ConnectorConnection[] = []): ConnectorItem {
  return {
    connector_id: "slack", display_name: "Slack", enabled: true, profile_row: "seraph.connectors.v1#provider_slack",
    runtime: true, available: true, unavailable_reason: null,
    auth_methods: [{ id: "oauth", kind: "oauth2_pkce", revoke_supported: true }],
    scopes: SCOPES, data_classes: ["channel_list", "channel_message"],
    capabilities: [
      { id: "slack.messages.read", kind: "read", grant_selectors: ["channel", "how_far_back"], evidence: true, effect_readback: false,
        data_classes: ["channel_message"], drafts_for: null, readback: null, payload_fields: [], target_fields: [] },
      { id: "slack.message.observe", kind: "read", grant_selectors: ["channel"], evidence: false, effect_readback: true,
        data_classes: ["channel_message"], drafts_for: null, readback: null, payload_fields: [], target_fields: [] },
      { id: "slack.message.post", kind: "send", grant_selectors: [], evidence: false, effect_readback: false,
        data_classes: ["channel_message"], drafts_for: null, readback: "slack.message.observe",
        payload_fields: ["channel", "text"], target_fields: ["channel"] },
    ],
    connections, ...overrides,
  };
}

function connection(overrides: Partial<ConnectorConnection> = {}): ConnectorConnection {
  return {
    connection_id: CONNECTION_ID, connector_id: "slack", auth_method: "oauth", account_label: "nat@acme",
    granted_scopes: ["channels:history"], state: "ready", revision: 2, login_pending: false, provider_revoke: null,
    grants: [], reads: [], sends: [], ...overrides,
  };
}

const reading = () => connection({ grants: [
  { grant_id: GRANT_ID, capability_id: "slack.messages.read", selectors: { channel: ["C1", "C2", "C3"], how_far_back: 7 },
    model_egress_allowed: false, state: "active", revision: 1 },
  { grant_id: "grant-2", capability_id: "slack.message.observe", selectors: { channel: ["C1"] },
    model_egress_allowed: false, state: "active", revision: 1 },
] });

function send(overrides: Partial<ConnectorSend> = {}): ConnectorSend {
  return { job_id: "connector-send:" + "a".repeat(32), connector_id: "slack", connection_id: CONNECTION_ID,
    capability_id: "slack.message.post", approval_id: "approval-1", approval_status: "pending",
    payload_digest: "d".repeat(64), status: "accepted", revision: 3, effect: null, resolved_by: null, reason: null,
    late_readback: null, drafted_here: true, ...overrides };
}

function fakeApi() {
  return {
    ...connectorsApi,
    connect: vi.fn(async () => ({ connection_id: CONNECTION_ID, revision: 1, authorize_url: "https://slack.com/oauth?state=x" })),
    cancelConnect: vi.fn(async () => ({})),
    disconnect: vi.fn(async () => ({ message: "Disconnected. Seraph deleted its key.", provider_revoke: "revoked" })),
    createGrant: vi.fn(async () => ({ grant: reading().grants[0] })),
    revokeGrant: vi.fn(async () => ({ grant: reading().grants[0] })),
    replaceGrants: vi.fn(async () => ({ grants: reading().grants })),
    cancelRead: vi.fn(async () => ({ read: { job_id: "r", capability_id: null, status: "cancelled", revision: 4, reason: null } })),
    getSend: vi.fn(async (): Promise<SendReview> => ({ send: send(), review: { payload: { channel: "team", text: "Ship it on Friday." }, payload_digest: "e".repeat(64) } })),
    approveShown: vi.fn(async () => ({})),
    send: vi.fn(async () => ({ send: send({ status: "succeeded" }) })),
    discard: vi.fn(async () => ({ send: send({ status: "cancelled" }) })),
    checkAgain: vi.fn(async () => ({ send: send() })),
    verdict: vi.fn(async () => ({ send: send() })),
  };
}

/** Everything outside the closed Details: what the operator sees without opening anything. */
function aboveTheFold(container: HTMLElement): string {
  const clone = container.cloneNode(true) as HTMLElement;
  clone.querySelectorAll("details").forEach((node) => node.remove());
  return clone.textContent ?? "";
}

const STATES: Array<[string, ConnectorItem, string, string | null]> = [
  ["not connected", item(), "Not connected.", "Connect Slack"],
  ["connected, nothing shared", item({}, [connection()]), "Connected as nat@acme. Seraph can't read anything yet.", "Choose channels"],
  ["reading", item({}, [reading()]), "Reading 3 channels.", "Change"],
  ["needs reconnect", item({}, [connection({ state: "needs_reconnect" })]), "Slack stopped accepting Seraph's key.", "Reconnect"],
  ["disconnecting", item({}, [connection({ state: "revoking" })]), "Disconnecting…", null],
  ["disconnected", item({}, [connection({ state: "revoked", provider_revoke: "revoked" })]), "Disconnected. Seraph deleted its key.", "Connect again"],
  ["turned off in this profile", item({ enabled: false }), "Off in this setup.", null],
];

describe("AccountsConnectorCard", () => {
  it.each(STATES)("shows the %s state with its exact status line and button", (_name, value, status, button) => {
    const { container } = render(<AccountsConnectorCard item={value} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe(status);
    const buttons = within(container).queryAllByRole("button").filter((node) => !node.closest("details"));
    expect(buttons.map((node) => node.textContent)).toEqual(button ? [button] : []);
    const visible = aboveTheFold(container);
    for (const hidden of [CONNECTION_ID, GRANT_ID, "seraph.connectors.v1", "channels:history", "chat:write", "oauth2_pkce", "C1"]) {
      expect(visible).not.toContain(hidden);
    }
    expect((container.querySelector("details") as HTMLDetailsElement).open).toBe(false);
  });

  it("says which profile row turned it off, under Details only", () => {
    const { container } = render(<AccountsConnectorCard item={item({ enabled: false })} onChanged={() => {}} api={fakeApi()} />);
    const details = container.querySelector("details") as HTMLElement;
    expect(details.textContent).toContain("seraph.connectors.v1#provider_slack");
    expect(aboveTheFold(container)).not.toContain("provider_slack");
  });

  it("keeps scopes with their reasons and Disconnect under Details", async () => {
    const api = fakeApi();
    const onChanged = vi.fn();
    const { container } = render(<AccountsConnectorCard item={item({}, [connection()])} onChanged={onChanged} api={api} />);
    const details = container.querySelector("details") as HTMLElement;
    expect(details.textContent).toContain("chat:write: Post the exact message you approve.");
    expect(details.textContent).toContain("messages in channels you picked");
    const disconnect = within(details).getByRole("button", { name: "Disconnect" });
    fireEvent.click(disconnect);
    await waitFor(() => expect(api.disconnect).toHaveBeenCalledWith(CONNECTION_ID, 2));
    await waitFor(() => expect(screen.getAllByRole("status").map((node) => node.textContent)).toContain("Disconnected. Seraph deleted its key."));
    expect(onChanged).toHaveBeenCalled();
  });

  it("says plainly when the provider may still list the app after Disconnect", () => {
    render(<AccountsConnectorCard item={item({}, [connection({ state: "revoked", provider_revoke: "failed" })])} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByRole("status").textContent).toBe("Seraph deleted its key. Slack may still list the app. Remove it in Slack.");
  });

  it("connects by leaving for the provider's sign-in page", async () => {
    const api = fakeApi();
    const navigate = vi.fn();
    render(<AccountsConnectorCard item={item()} onChanged={() => {}} api={api} navigate={navigate} />);
    fireEvent.click(screen.getByRole("button", { name: "Connect Slack" }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("https://slack.com/oauth?state=x"));
    expect(api.connect).toHaveBeenCalledWith("slack", "oauth", undefined);  // a plain Connect replaces nothing
  });

  it("Reconnect names the one connection the new sign-in replaces", async () => {
    const api = fakeApi();
    render(<AccountsConnectorCard item={item({}, [connection({ state: "needs_reconnect" })])} onChanged={() => {}} api={api} navigate={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    await waitFor(() => expect(api.connect).toHaveBeenCalledWith("slack", "oauth", CONNECTION_ID));
  });

  it("Stop reading revokes each grant on its own, never through a gated change", async () => {
    const api = fakeApi();
    render(<AccountsConnectorCard item={item({}, [reading()])} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop reading" }));
    await waitFor(() => expect(api.revokeGrant).toHaveBeenCalledTimes(2));
    expect(api.revokeGrant).toHaveBeenCalledWith(GRANT_ID, 1);
    expect(api.replaceGrants).not.toHaveBeenCalled();
  });

  it("in another session, says where a draft can be approved instead of offering it", () => {
    const pending = send({ job_id: "pending-elsewhere", drafted_here: false });
    const approved = send({ job_id: "approved-elsewhere", approval_status: "approved", drafted_here: false });
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [pending, approved] })])} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByText("Waiting for your OK. Open Seraph where you drafted it to approve or send it.")).toBeTruthy();
    expect(screen.getByText("Approved. Not sent yet. Open Seraph where you drafted it to approve or send it.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Read it first" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Send now" })).toBeNull();
  });

  it("shows a check that finished after the operator's answer, without changing it", () => {
    const settled = send({ status: "failed", effect: "not_sent", reason: "connector_send_operator_not_sent", resolved_by: "operator_verdict", late_readback: "observed" });
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [settled] })])} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByText("Not sent. You checked. A later check found the message.")).toBeTruthy();
  });

  it("offers Disconnect under Details for a connection stuck disconnecting", async () => {
    const api = fakeApi();
    const { container } = render(<AccountsConnectorCard item={item({}, [connection({ state: "revoking", revision: 4 })])} onChanged={() => {}} api={api} />);
    expect(screen.getByRole("status").textContent).toBe("Disconnecting…");
    fireEvent.click(within(container.querySelector("details") as HTMLElement).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(api.disconnect).toHaveBeenCalledWith(CONNECTION_ID, 4));
  });

  it("asks the read and model consent sentences, one per tick, before granting", async () => {
    const api = fakeApi();
    render(<AccountsConnectorCard item={item({}, [connection()])} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose channels" }));
    expect(screen.getByLabelText("Seraph may read messages in these channels. It sends nothing.")).toBeTruthy();
    expect(screen.getByLabelText("Seraph may send this text to the NEAR model, which sees it as plain text.")).toBeTruthy();
    const allow = screen.getByRole("button", { name: "Allow" });
    expect(allow.hasAttribute("disabled")).toBe(true);
    fireEvent.change(screen.getByLabelText(/Channels/), { target: { value: "#C1, C2" } });
    fireEvent.click(screen.getByLabelText("Seraph may read messages in these channels. It sends nothing."));
    fireEvent.click(allow);
    await waitFor(() => expect(api.replaceGrants).toHaveBeenCalledTimes(1));
    expect(api.replaceGrants).toHaveBeenCalledWith(CONNECTION_ID, { expected_connection_revision: 2, grants: [
      { capability_id: "slack.messages.read", selectors: { channel: ["C1", "C2"], how_far_back: 7 } },
      { capability_id: "slack.message.observe", selectors: { channel: ["C1", "C2"] } },
    ], replace: [], model_egress_allowed: false });
    expect(api.createGrant).not.toHaveBeenCalled();
    expect(api.revokeGrant).not.toHaveBeenCalled();
  });

  it("changes what Seraph reads in one all-or-nothing request that names the grants it replaces", async () => {
    const api = fakeApi();
    api.replaceGrants.mockRejectedValueOnce(new Error("offline"));
    render(<AccountsConnectorCard item={item({}, [reading()])} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Change" }));
    fireEvent.change(screen.getByLabelText(/Channels/), { target: { value: "C9" } });
    fireEvent.click(screen.getByLabelText("Seraph may read messages in these channels. It sends nothing."));
    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(api.replaceGrants).toHaveBeenCalledTimes(1));
    const body = (api.replaceGrants.mock.calls as unknown as Array<[string, { replace: unknown[] }]>)[0][1];
    expect(body.replace).toEqual([{ grant_id: GRANT_ID, expected_revision: 1 }, { grant_id: "grant-2", expected_revision: 1 }]);
    await screen.findByText("Seraph couldn't reach its backend. Nothing changed.");
    expect(api.createGrant).not.toHaveBeenCalled();
    expect(api.revokeGrant).not.toHaveBeenCalled();
  });

  it("lists every connection still holding a key, each with its own Disconnect", async () => {
    const api = fakeApi();
    const older = connection({ connection_id: "older-connection-id", state: "needs_reconnect", revision: 5 });
    const newer = connection({ connection_id: "newer-connection-id", revision: 2 });
    const { container } = render(<AccountsConnectorCard item={item({}, [older, newer])} onChanged={() => {}} api={api} />);
    expect(screen.getByRole("status").textContent).toBe("Connected as nat@acme. Seraph can't read anything yet.");
    const details = container.querySelector("details") as HTMLElement;
    fireEvent.click(within(details).getByRole("button", { name: "Disconnect the older connection" }));
    await waitFor(() => expect(api.disconnect).toHaveBeenCalledWith("older-connection-id", 5));
    // The card holds every button while one change runs, so a click before the first
    // disconnect has answered is dropped. Wait for its answer, not just its call.
    await screen.findByText("Disconnected. Seraph deleted its key.");
    expect(within(details).getByRole("button", { name: "Disconnect" })).toBeEnabled();
    fireEvent.click(within(details).getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(api.disconnect).toHaveBeenCalledWith("newer-connection-id", 2));
  });

  it("always shows sends that need the operator and caps only the ended ones", () => {
    const unknown = send({ job_id: "unknown-send", status: "unknown_external_effect", effect: "unknown", approval_status: "consumed" });
    const dropped = Array.from({ length: 6 }, (_, index) => send({ job_id: `dropped-${index}`, status: "cancelled", reason: "connector_draft_discarded" }));
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [unknown, ...dropped] })])} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByText("Seraph can't tell if this was sent. It won't try again on its own.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "It was sent" })).toBeTruthy();
    expect(screen.getAllByText("Not sent. You dropped this draft.")).toHaveLength(5);
  });

  it("shows an empty payload field as (none), never null", async () => {
    const api = fakeApi();
    api.getSend.mockResolvedValueOnce({ send: send(), review: { payload: { channel: "team", text: "Hi", thread_ts: null }, payload_digest: "e".repeat(64) } });
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [send()] })])} onChanged={() => {}} api={api} />);
    fireEvent.click(screen.getByRole("button", { name: "Read it first" }));
    const shown = await screen.findByLabelText("Exact message");
    expect(within(shown).getByText("(none)")).toBeTruthy();
    expect(shown.textContent).not.toContain("null");
  });

  it("shows the exact message before approving and approves the digest of what it showed", async () => {
    const api = fakeApi();
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [send()] })])} onChanged={() => {}} api={api} />);
    expect(screen.getByText("Waiting for your OK.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Send it" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Read it first" }));
    await screen.findByText("Send this exact message to #team? It goes once.");
    expect(within(screen.getByLabelText("Exact message")).getByText("Ship it on Friday.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Send it" }));
    await waitFor(() => expect(api.send).toHaveBeenCalledWith(send().job_id));
    expect(api.approveShown).toHaveBeenCalledWith("approval-1", "e".repeat(64));
  });

  it("asks the operator about a send whose outcome is unknown and never resends", async () => {
    const api = fakeApi();
    const unknown = send({ status: "unknown_external_effect", effect: "unknown", approval_status: "consumed", revision: 9 });
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [unknown] })])} onChanged={() => {}} api={api} />);
    expect(screen.getByText("Seraph can't tell if this was sent. It won't try again on its own.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "It was not sent" }));
    await waitFor(() => expect(api.verdict).toHaveBeenCalledWith(unknown.job_id, "not_sent", 9));
    // Buttons stay disabled until that answer has settled; a click before then is dropped.
    await waitFor(() => expect(screen.getByRole("button", { name: "Check again" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Check again" }));
    await waitFor(() => expect(api.checkAgain).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("button", { name: "It was sent" })).toBeTruthy();
    expect(api.send).not.toHaveBeenCalled();
  });

  it.each([
    [{ status: "failed", effect: "not_sent", reason: "connector_needs_reconnect" }, "Not sent. Slack stopped accepting Seraph's key, so nothing went out. Write the message again."],
    [{ status: "failed", effect: "not_sent", reason: "connector_refresh_failed" }, "Not sent. Seraph couldn't renew its access to Slack, so nothing went out."],
    [{ status: "failed", effect: "not_sent", reason: "connector_connection_changed" }, "Not sent. The connection changed before it went out, so nothing went out."],
    [{ status: "failed", effect: "not_sent", reason: "connector_credential_revoked" }, "Not sent. The connection was disconnected before it went out."],
    [{ status: "cancelled", effect: null, reason: "connector_draft_discarded" }, "Not sent. You dropped this draft."],
    [{ status: "cancelled", effect: "not_sent", reason: "connector_connection_revoked" }, "Not sent. Disconnecting cancelled it."],
    [{ status: "failed", effect: "rejected", reason: "connector_send_rejected" }, "Not sent. Slack refused it."],
    [{ status: "failed", effect: "not_sent", reason: "connector_send_operator_not_sent" }, "Not sent. You checked."],
    [{ status: "failed", effect: "not_sent", reason: "connector_send_lease_lost" }, "Not sent. Nothing left Seraph."],
  ])("says plainly that a send %j was not sent", (overrides, text) => {
    render(<AccountsConnectorCard item={item({}, [connection({ ...reading(), sends: [send(overrides as Partial<ConnectorSend>)] })])} onChanged={() => {}} api={fakeApi()} />);
    expect(screen.getByText(text)).toBeTruthy();
  });

  it("stops a read in progress from Details", async () => {
    const api = fakeApi();
    const running = connection({ ...reading(), reads: [{ job_id: "connector-read:" + "b".repeat(32), capability_id: "slack.messages.read", status: "running", revision: 3, reason: null }] });
    const { container } = render(<AccountsConnectorCard item={item({}, [running])} onChanged={() => {}} api={api} />);
    expect(aboveTheFold(container)).not.toContain("Stop the read");
    fireEvent.click(within(container.querySelector("details") as HTMLElement).getByRole("button", { name: "Stop the read in progress" }));
    await waitFor(() => expect(api.cancelRead).toHaveBeenCalledWith("connector-read:" + "b".repeat(32)));
  });
});
