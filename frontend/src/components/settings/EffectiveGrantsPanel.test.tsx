import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { EffectiveGrantsPanel, READ_STOPPED, REVOKE_STOPPED } from "./EffectiveGrantsPanel";
import { apiFetch } from "../../lib/api";
vi.mock("../../lib/api", () => ({ apiFetch: vi.fn() }));
const grant = { grant_id: "goal:a", kind: "goal", record_id: "a", boundary: "observation", purpose: "proactive_goal_work", source: "goal", destination: "governed_jobs", state: "active", revision: 3, expires_at: null, origin: "current_authenticated_root", affected_jobs: [{ job_id: "task-a", state: "queued", kind: "work_board_task" }], controls: ["revoke"], limits: {} };
const inventory = { grants: [grant], unavailable: [], truncated: [], snapshot_digest: "abc" };
function response(value: unknown) { return { ok: true, json: async () => value } as Response; }
beforeEach(() => { vi.resetAllMocks(); vi.unstubAllGlobals(); });
describe("Effective grant bindings", () => {
  it("shows the NEAR TEE policy row the backend sends: flat per-slot limits and a revoke control (#1368)", async () => {
    // The row shape from backend/src/model_fabric/effective_policy.py.
    const nearTee = { kind: "provider_policy", grant_id: "provider_policy:near_tee", record_id: "near_tee", boundary: "inference_egress",
      purpose: "NEAR TEE-hosted slot inference; NEAR gateway receives plaintext", source: "explicitly consented current-root capability inputs",
      destination: "https://near.example/v1", state: "active", revision: 8, expires_at: null, origin: "deployment_policy",
      limits: { scope: "deployment", revoke_scope: "OpenRouter and NEAR", slot_text: "active", slot_vision: "near_tee_purpose_consent_required", accounting_status: "ready" },
      affected_jobs: [], controls: ["revoke"], authority_cache: false };
    vi.mocked(apiFetch).mockResolvedValueOnce(response({ ...inventory, grants: [grant, nearTee] }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const row = (await screen.findByText("Record reference: near_tee · Grant: provider_policy:near_tee")).closest("article")!;
    expect(row).toHaveTextContent("slot text: active");
    expect(row).toHaveTextContent("slot vision: near_tee_purpose_consent_required");
    expect(within(row).getByRole("button", { name: "Revoke local authority" })).toBeEnabled();
    expect(screen.getByText("Record reference: a · Grant: goal:a")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });
  it("describes what observation grants cover without narrowing them to the screen (#1368)", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const panel = screen.getByRole("region", { name: "Permissions" });
    expect(within(panel).getByRole("heading", { name: "Permissions" })).toBeInTheDocument();
    expect(panel).toHaveTextContent("Watching your sources, accounts or devices, sending data to a model, and changing things outside Seraph each need their own permission.");
    expect(panel).not.toHaveTextContent(/screen/i);
  });
  it("still discards an inventory whose limit is nested, and offers no control from it", async () => {
    const nested = { ...grant, grant_id: "provider_policy:near_tee", record_id: "near_tee", limits: { slots: { text: "active" } } };
    vi.mocked(apiFetch).mockResolvedValueOnce(response({ ...inventory, grants: [grant, nested] }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Authority metadata is incomplete");
    expect(screen.queryByRole("button", { name: "Revoke local authority" })).toBeNull();
  });
  it("keeps waiting for a slow read with no clock deciding, and lets the operator stop and refresh (#1368)", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(apiFetch).mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
        (init as RequestInit).signal!.addEventListener("abort", () => reject(new DOMException("signal is aborted without reason", "AbortError")));
      }));
      render(<EffectiveGrantsPanel sessionId="root-a" />);
      // Two minutes on a busy host: still waiting, nothing aborted, no error.
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
      expect(screen.getByRole("status")).toHaveTextContent("Loading grants…");
      expect(screen.queryByRole("alert")).toBeNull();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Stop waiting" })); });
      const alert = screen.getByRole("alert");
      expect(alert).toHaveTextContent(READ_STOPPED);
      expect(alert).not.toHaveTextContent("aborted");
      expect(screen.queryByText("Loading grants…")).toBeNull();
      expect(screen.queryByRole("button", { name: "Stop waiting" })).toBeNull();
      vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Refresh grants" })); });
      expect(screen.getByText("Record reference: a · Grant: goal:a")).toBeInTheDocument();
      expect(screen.queryByRole("alert")).toBeNull();
    } finally { vi.useRealTimers(); }
  });
  it("says the same plain words when the operator stops while the response body is still being read", async () => {
    vi.mocked(apiFetch).mockImplementationOnce(async (_input, init) => ({ ok: true, json: () => new Promise((_resolve, reject) => {
      (init as RequestInit).signal!.addEventListener("abort", () => reject(new DOMException("signal is aborted without reason", "AbortError")));
    }) }) as unknown as Response);
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const stop = await screen.findByRole("button", { name: "Stop waiting" });
    await act(async () => { fireEvent.click(stop); });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(READ_STOPPED);
    expect(alert).not.toHaveTextContent("aborted");
  });
  it("tells the operator to refresh grants first after stopping a revoke", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const revoke = await screen.findByRole("button", { name: "Revoke local authority" });
    vi.mocked(apiFetch).mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
      (init as RequestInit).signal!.addEventListener("abort", () => reject(new DOMException("signal is aborted without reason", "AbortError")));
    }));
    await act(async () => { fireEvent.click(revoke); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Stop waiting" })); });
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(REVOKE_STOPPED);
    expect(alert).toHaveTextContent(/press Refresh grants first/);
    expect(alert).not.toHaveTextContent("aborted");
    // Retrying is blocked until a refresh has shown the current state.
    expect(screen.getByRole("button", { name: "Retry exact revoke" })).toBeDisabled();
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Refresh grants" })); });
    expect(screen.getByRole("button", { name: "Retry exact revoke" })).toBeEnabled();
  });
  it("moves focus to Refresh grants when Stop waiting disappears, not to the page body (#1368)", async () => {
    vi.mocked(apiFetch).mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
      (init as RequestInit).signal!.addEventListener("abort", () => reject(new DOMException("signal is aborted without reason", "AbortError")));
    }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const stop = await screen.findByRole("button", { name: "Stop waiting" });
    stop.focus();
    await act(async () => { fireEvent.click(stop); });
    expect(screen.queryByRole("button", { name: "Stop waiting" })).toBeNull();
    expect(screen.getByRole("button", { name: "Refresh grants" })).toHaveFocus();
  });
  it("forgets Stop waiting's focus once the operator moves focus elsewhere", async () => {
    vi.mocked(apiFetch).mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
      (init as RequestInit).signal!.addEventListener("abort", () => reject(new DOMException("signal is aborted without reason", "AbortError")));
    }));
    const outside = document.createElement("input"); document.body.appendChild(outside);
    try {
      render(<EffectiveGrantsPanel sessionId="root-a" />);
      const stop = await screen.findByRole("button", { name: "Stop waiting" });
      stop.focus();
      outside.focus();            // the operator tabs away (blur with a new target)
      outside.blur();             // and later focus is left on the page body
      await act(async () => { fireEvent.click(stop); });
      expect(screen.getByRole("button", { name: "Refresh grants" })).not.toHaveFocus();
      expect(document.activeElement).toBe(document.body);
    } finally { outside.remove(); }
  });
  it("finds Refresh grants by its own reference, not by its position next to Stop waiting", async () => {
    vi.mocked(apiFetch).mockImplementationOnce((_input, init) => new Promise<Response>((_resolve, reject) => {
      (init as RequestInit).signal!.addEventListener("abort", () => reject(new DOMException("signal is aborted without reason", "AbortError")));
    }));
    const sibling = Object.getOwnPropertyDescriptor(Element.prototype, "previousElementSibling")!;
    Object.defineProperty(Element.prototype, "previousElementSibling", { configurable: true, get: () => null });
    try {
      render(<EffectiveGrantsPanel sessionId="root-a" />);
      const stop = await screen.findByRole("button", { name: "Stop waiting" });
      stop.focus();
      await act(async () => { fireEvent.click(stop); });
      expect(screen.getByRole("button", { name: "Refresh grants" })).toHaveFocus();
    } finally { Object.defineProperty(Element.prototype, "previousElementSibling", sibling); }
  });
  it("offers no revoke for a policy whose configuration is not ready, and says why (#1368)", async () => {
    const blocked = { ...grant, kind: "provider_policy", grant_id: "provider_policy:near_tee", record_id: "near_tee", boundary: "inference_egress", state: "blocked_configuration", origin: "deployment_policy", controls: [] };
    vi.mocked(apiFetch).mockResolvedValueOnce(response({ ...inventory, grants: [blocked] }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const row = (await screen.findByText("Record reference: near_tee · Grant: provider_policy:near_tee")).closest("article")!;
    expect(within(row).queryByRole("button")).toBeNull();
    expect(row).toHaveTextContent("configuration is not ready, so there is nothing active to revoke");
  });
  it("identifies identical grants and revokes only the chosen record", async () => {
    const second={...grant,grant_id:"goal:b",record_id:"b"};
    vi.mocked(apiFetch).mockResolvedValueOnce(response({...inventory,grants:[grant,second]})).mockResolvedValueOnce(response({status:"local_revocation_confirmed",readback:inventory}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const reference=await screen.findByText("Record reference: b · Grant: goal:b");
    const row=reference.closest("article")!;
    fireEvent.click(within(row).getByText("Revoke local authority"));
    await screen.findByText(/Local revocation confirmed/);
    expect(JSON.parse(String(vi.mocked(apiFetch).mock.calls[1][1]?.body)).grant_id).toBe("goal:b");
  });
  it("supports browsers without randomUUID and keeps the random gesture key", async () => {
    const random=vi.fn((bytes:Uint8Array) => { bytes.fill(13); return bytes; });
    vi.stubGlobal("crypto",{getRandomValues:random});
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({status:"partial_failure",local_state:"blocked_cleanup",readback:inventory})).mockResolvedValueOnce(response({status:"local_revocation_confirmed",readback:inventory}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    fireEvent.click(await screen.findByText("Revoke local authority"));
    await screen.findByText(/External cleanup is unconfirmed/);
    fireEvent.click(screen.getByText("Retry exact revoke"));
    await screen.findByText(/Local revocation confirmed/);
    expect(random).toHaveBeenCalledTimes(1);
    expect(vi.mocked(apiFetch).mock.calls[1][1]?.body).toEqual(vi.mocked(apiFetch).mock.calls[2][1]?.body);
  });
  it("retains safe metadata and sends no revoke after malformed partial metadata", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({...inventory,grants:[{...grant,affected_jobs:null}]}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    await screen.findByText("Revoke local authority");
    fireEvent.click(screen.getByText("Refresh grants"));
    await screen.findByRole("alert");
    expect(screen.getByText(/task-a: queued/)).toBeTruthy();
    fireEvent.click(screen.getByText("Revoke local authority"));
    expect(vi.mocked(apiFetch).mock.calls.length).toBe(2);
  });
  it("rejects malformed revoke readback without replacing the last view", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({status:"local_revocation_confirmed",readback:{grants:[]}}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    fireEvent.click(await screen.findByText("Revoke local authority"));
    await screen.findByRole("alert");
    expect(screen.getByText(/task-a: queued/)).toBeTruthy();
    expect(screen.queryByText(/Local revocation confirmed/)).toBeNull();
    expect((screen.getByText("Retry exact revoke") as HTMLButtonElement).disabled).toBe(true);
  });
  it("reports a consumed approval without claiming undo", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({status:"already_consumed",readback:{...inventory,grants:[]}}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    fireEvent.click(await screen.findByText("Revoke local authority"));
    await screen.findByText(/approval was already consumed/);
    expect(screen.queryByText(/Local revocation confirmed/)).toBeNull();
    expect(screen.queryByText("Retry exact revoke")).toBeNull();
  });
  it("uses server revision and presents local-only revoke readback", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({ status: "local_revocation_confirmed", readback: { ...inventory, grants: [{ ...grant, state: "denied" }] } }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    await screen.findByText(/Related work: work_board_task task-a: queued/);
    fireEvent.click(screen.getByText("Revoke local authority"));
    await screen.findByText(/Local revocation confirmed/);
    const init = vi.mocked(apiFetch).mock.calls[1][1]!;
    const body = JSON.parse(String(init.body));
    expect(body.expected_revision).toBe(3);
    expect(body.grant_id).toBe("goal:a");
    expect(body.owner_principal_id).toBeUndefined();
    expect(screen.getByText(/External account access was not universally revoked/)).toBeTruthy();
  });
  it("retains last-known inventory while disabling stale controls", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockRejectedValueOnce(new Error("metadata unavailable"));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    await screen.findByText("Revoke local authority");
    fireEvent.click(screen.getByText("Refresh grants"));
    await screen.findByRole("alert");
    expect(screen.getByText(/Last confirmed view is stale/)).toBeTruthy();
    expect((screen.getByText("Revoke local authority") as HTMLButtonElement).disabled).toBe(true);
  });
  it("keeps the exact key across partial failures", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({status:"partial_failure",local_state:"blocked_cleanup",readback:inventory})).mockResolvedValueOnce(response({status:"local_revocation_confirmed",readback:inventory}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    fireEvent.click(await screen.findByText("Revoke local authority"));
    await screen.findByText(/External cleanup is unconfirmed/);
    fireEvent.click(screen.getByText("Retry exact revoke"));
    await screen.findByText(/Local revocation confirmed/);
    expect(vi.mocked(apiFetch).mock.calls[1][1]?.body).toEqual(vi.mocked(apiFetch).mock.calls[2][1]?.body);
  });
  it("clears another root's private cached inventory", async () => {
    vi.mocked(apiFetch).mockResolvedValueOnce(response(inventory)).mockResolvedValueOnce(response({...inventory,grants:[]}));
    const view=render(<EffectiveGrantsPanel sessionId="root-a" />);
    await screen.findByText("Revoke local authority");
    view.rerender(<EffectiveGrantsPanel sessionId="root-b" />);
    await screen.findByText("No grants in this login scope.");
    expect(screen.queryByText(/task-a/)).toBeNull();
  });
  it("says that stored results remain after a disconnect and lets the operator delete them", async () => {
    const left={...grant,grant_id:"mail_connection:a",kind:"mail_connection",state:"revoked",limits:{stored_results_remaining:2}};
    const clean={...left,limits:{}};
    vi.mocked(apiFetch).mockResolvedValueOnce(response({...inventory,grants:[{...left,state:"active",limits:{}}]}))
      .mockResolvedValueOnce(response({status:"partial_failure",local_state:"revoked",stored_results_remaining:2,readback:{...inventory,grants:[left]}}))
      .mockResolvedValueOnce(response({status:"local_revocation_confirmed",readback:{...inventory,grants:[clean]}}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    fireEvent.click(await screen.findByText("Revoke local authority"));
    await screen.findByText(/Disconnected\. 2 stored results could not be deleted/);
    expect(screen.queryByText(/Local revocation confirmed/)).toBeNull();
    fireEvent.click(screen.getByText("Delete stored results"));
    await screen.findByText(/Local revocation confirmed/);
    expect(screen.queryByText("Delete stored results")).toBeNull();
    expect((screen.getByText("Revoke local authority") as HTMLButtonElement).disabled).toBe(true);
  });
  it("deletes stored results without claiming that the credential was cleaned up", async () => {
    const left={...grant,grant_id:"mail_connection:a",kind:"mail_connection",state:"blocked_cleanup",limits:{stored_results_remaining:1}};
    vi.mocked(apiFetch).mockResolvedValueOnce(response({...inventory,grants:[left]}))
      .mockResolvedValueOnce(response({status:"partial_failure",local_state:"blocked_cleanup",stored_results_remaining:0,readback:{...inventory,grants:[{...left,limits:{}}]}}));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    fireEvent.click(await screen.findByText("Delete stored results"));
    await screen.findByText(/Its stored results are deleted\. Its saved credential may still be stored/);
    expect(screen.queryByText(/Local revocation confirmed/)).toBeNull();
  });
  it("shows each MCP server's allow list with its revision and no revoke control (#1553)", async () => {
    // The row shape from backend/src/extensions/effective_grants.py.
    const mcp = { kind: "mcp_server", grant_id: "mcp_server:tracker", record_id: "tracker", boundary: "external_mutation",
      capability_id: "mcp_server", purpose: "connector_card_allow_list", source: "mcp_server", destination: "external_service", state: "active",
      revision: 2, expires_at: null, origin: "current_authenticated_root", affected_jobs: [], controls: [],
      limits: { allowed_tools: "create_issue, search_issues", allowed_tool_count: 2, server_enabled: true, server_connected: false } };
    vi.mocked(apiFetch).mockResolvedValueOnce(response({ ...inventory, grants: [grant, mcp] }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const row = (await screen.findByText("Record reference: tracker · Grant: mcp_server:tracker")).closest("article")!;
    expect(row).toHaveTextContent("Tools allowed on this server: create_issue, search_issues. Each one asks you first, every time.");
    expect(row).toHaveTextContent("mcp_server · connector card allow list · active · revision 2");
    expect(row).toHaveTextContent("allowed tool count: 2");
    expect(row).not.toHaveTextContent("allowed tools: create_issue");
    expect(within(row).queryByRole("button")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
  it("says none yet for an MCP server with an empty allow list (#1553)", async () => {
    const mcp = { kind: "mcp_server", grant_id: "mcp_server:tracker", record_id: "tracker", boundary: "external_mutation",
      capability_id: "mcp_server", purpose: "connector_card_allow_list", source: "mcp_server", destination: "external_service", state: "active",
      revision: 0, expires_at: null, origin: "current_authenticated_root", affected_jobs: [], controls: [],
      limits: { allowed_tools: "", allowed_tool_count: 0, server_enabled: false, server_connected: false } };
    vi.mocked(apiFetch).mockResolvedValueOnce(response({ ...inventory, grants: [mcp] }));
    render(<EffectiveGrantsPanel sessionId="root-a" />);
    const row = (await screen.findByText("Record reference: tracker · Grant: mcp_server:tracker")).closest("article")!;
    expect(row).toHaveTextContent("Tools allowed on this server: none yet. Each one asks you first, every time.");
    expect(row).toHaveTextContent("revision 0");
  });
});
