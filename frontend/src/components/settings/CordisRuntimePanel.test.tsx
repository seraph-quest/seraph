import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { apiFetch } from "../../lib/api";
import { normalizeBoardWorkerRuntime, normalizeChatRuntime, normalizeCordisRuntime, normalizeGuardianRuntime, normalizeRuntimeDomains } from "../../lib/cordisRuntime";
import { CordisRuntimePanel } from "./CordisRuntimePanel";
vi.mock("../../lib/api", () => ({ apiFetch: vi.fn() }));
const snapshot = { state: "blocked", reason: "node_unsupported", profile_id: "core.cpu", cordis_version: "4.0.0-rc.10", node_version: "22.11.0", composition_digest: null, package_digest: null, plugins: [{ id: "authority", state: "blocked", reason: "host_unavailable" }], cleanup: { state: "not_started", process_reaped: false, resources_remaining: null, cordis_disposal: "not_started" } };
const response = (v: unknown, status = 200) => new Response(JSON.stringify(v), { status });
beforeEach(() => { vi.mocked(apiFetch).mockReset(); });
afterEach(() => { vi.restoreAllMocks(); });
it.each(["node_unsupported", "node_missing", "runtime_build_stale", "runtime_package_invalid_or_missing"])("shows actionable host block %s without inferring agent migration", async reason => {
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: { ...snapshot, reason } }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByText(`blocked · ${reason}`)).toBeInTheDocument();
  expect(screen.getByText(/Restore the reviewed host build/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /activate|restart/i })).toBeNull();
});
it("names the exact operator fix the backend reports for a blocked host", async () => {
  const recovery = "Install Node 22.12+ or 24.x and set CORDIS_NODE_PATH to it (or put it first on PATH), then run ./manage.sh -e dev cordis build and restart with ./manage.sh -e dev local up.";
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: { ...snapshot, recovery } }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByText(`Fix: ${recovery}`)).toBeInTheDocument();
});
it("accepts a fix text up to the shared 600-character bound in every runtime row (#1210)", () => {
  const chat = { loop: "blocked", route: "chat_agent", owner_epoch: null, owner_kind: null, reason: "management_only_node_missing" };
  for (const [length, accepted] of [[600, true], [601, false]] as const) {
    const recovery = "x".repeat(length);
    expect(normalizeCordisRuntime({ ...snapshot, recovery }) !== null).toBe(accepted);
    expect(normalizeChatRuntime({ ...chat, recovery }) !== null).toBe(accepted);
  }
});
it("preserves last confirmed state through failed metadata refresh", async () => {
  vi.mocked(apiFetch).mockResolvedValueOnce(response({ cordis_runtime: snapshot })).mockResolvedValueOnce(response({}, 503));
  render(<CordisRuntimePanel />); await screen.findByText("blocked · node_unsupported");
  fireEvent.click(screen.getByRole("button", { name: "Refresh Cordis host" }));
  expect(await screen.findByText(/Host readiness unknown · stale metadata/)).toBeInTheDocument();
  expect(screen.getByText(/Artifact settings remain usable/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Refresh Cordis host" })).toBeEnabled();
});
it("shows current verified readiness, then removes every active ready label after refresh failure", async () => {
  const ready = { ...snapshot, state: "ready", reason: null, readiness: { state: "verified", checked_at: 1700000000000 }, plugins: [{ id: "authority", state: "ready", reason: null }] };
  vi.mocked(apiFetch).mockResolvedValueOnce(response({ cordis_runtime: ready })).mockRejectedValueOnce(Error("timeout"));
  render(<CordisRuntimePanel />);
  await screen.findByText("ready");
  fireEvent.click(screen.getByRole("button", { name: "Refresh Cordis host" }));
  await screen.findByText("Host readiness unknown · stale metadata");
  expect(screen.queryByText("ready")).toBeNull();
  expect(screen.getByText("authority: unknown · stale metadata")).toBeInTheDocument();
  expect(screen.getByText(/Readiness: unknown · last verified: 2023-11-14/)).toBeInTheDocument();
});
it("treats legacy cached ready snapshots as unknown instead of current readiness", () => {
  const parsed = normalizeCordisRuntime({ ...snapshot, state: "ready", reason: null, plugins: [{ id: "authority", state: "ready", reason: null }] });
  expect(parsed?.state).toBe("blocked"); expect(parsed?.readiness.state).toBe("unknown");
  expect(parsed?.plugins[0].state).toBe("blocked");
});
it("strips unexpected sensitive fields from its retained public projection", async () => {
  const unsafe = { ...snapshot, api_key: "sensitive-token", pid: 123, nonce: "sensitive-nonce", environment: { SECRET: "value" }, plugins: [{ ...snapshot.plugins[0], stderr: "sensitive-stderr" }] };
  const parsed = normalizeCordisRuntime(unsafe);
  expect(JSON.stringify(parsed)).not.toMatch(/sensitive|environment|stderr|nonce|api_key|pid/);
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: unsafe }));
  render(<CordisRuntimePanel />); await screen.findByText("blocked · node_unsupported");
  expect(document.body.textContent).not.toMatch(/sensitive/);
});
it("reports missing host metadata as unavailable rather than ready", async () => {
  vi.mocked(apiFetch).mockResolvedValue(response({ model_fabric: {} }));
  render(<CordisRuntimePanel />);
  await waitFor(() => expect(screen.getByText("Host state unavailable")).toBeInTheDocument());
  expect(screen.queryByText("ready")).toBeNull();
});
it("names the actual chat agent loop, route and owner epoch from the server's owner row", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByText("Chat: Cordis agent loop (cordis.agent-loop.v1) · route chat_agent · owner epoch 2")).toBeInTheDocument();
  expect(screen.queryByText(/Chat fix:/)).toBeNull();
});
it("shows a blocked chat loop with its exact fix and never a legacy fallback", async () => {
  const recovery = "Run ./manage.sh -e dev cordis build, then restart with ./manage.sh -e dev local up.";
  const chat_runtime = { loop: "blocked", route: "chat_agent", owner_epoch: 2, reason: "cordis_runtime_build_stale", recovery };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByText("Chat blocked · cordis_runtime_build_stale")).toBeInTheDocument();
  expect(screen.getByText(`Chat fix: ${recovery}`)).toBeInTheDocument();
  expect(screen.queryByText(/legacy agent loop/)).toBeNull();
});
it("drops a malformed chat runtime status instead of guessing a loop", () => {
  expect(normalizeChatRuntime({ loop: "blocked", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null })).toBeNull();
  expect(normalizeChatRuntime({ loop: "smolagents", route: "chat_agent", owner_epoch: 1, reason: null, recovery: null })).toBeNull();
  expect(normalizeChatRuntime({ loop: "legacy.smolagents", route: "chat_agent", owner_epoch: null, reason: null, recovery: null, secret: "x" }))
    .toEqual({ loop: "legacy.smolagents", route: "chat_agent", owner_epoch: null, reason: null, recovery: null, owner_kind: null });
});

it("rolls chat back to legacy only after an explicit confirmation naming the domain", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll chat back to legacy" }));
  expect(vi.mocked(apiFetch).mock.calls.some(([url]) => String(url).includes("/runtime/composition/"))).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Roll chat back to legacy" }));
  await waitFor(() => expect(vi.mocked(apiFetch).mock.calls.some(([url]) => String(url).includes("/runtime/composition/"))).toBe(true));
  const [, init] = vi.mocked(apiFetch).mock.calls.find(([url]) => String(url).includes("/runtime/composition/"))!;
  expect(JSON.parse(String((init as RequestInit).body))).toEqual({ target: "legacy", expected_epoch: 2, confirm_domain: "seraph.agent-loop.v1" });
  expect(confirm.mock.calls[1][0]).toContain("seraph.agent-loop.v1");
  confirm.mockRestore();
});
it("offers the cutover to Cordis from the legacy loop and surfaces a refused change", async () => {
  const chat_runtime = { loop: "legacy.smolagents", route: "chat_agent", owner_epoch: 3, reason: null, recovery: null, owner_kind: "legacy" };
  vi.mocked(apiFetch).mockImplementation(async (url: unknown) => String(url).includes("/runtime/composition/")
    ? response({ detail: { code: "composition_not_quiescent" } }, 409) : response({ cordis_runtime: snapshot, chat_runtime }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Cut chat over to Cordis" }));
  expect(await screen.findByText("Chat loop change refused: composition_not_quiescent")).toBeInTheDocument();
  confirm.mockRestore();
});
it("shows where task drafts run and the fix when they are blocked (#1144)", async () => {
  const ready = { loop: "cordis.board-workers.v1", owner_epoch: 3, reason: null, recovery: null };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, board_worker_runtime: ready }));
  // Managed mode (Settings) shows it on mount, without a manual refresh.
  render(<CordisRuntimePanel managed metadata={snapshot} />);
  expect(await screen.findByText("Task drafts: Cordis board-workers loop (cordis.board-workers.v1) · owner epoch 3")).toBeInTheDocument();
  const recovery = "Restart Seraph so boot records the running Cordis build.";
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot,
    board_worker_runtime: { loop: "blocked", owner_epoch: 3, reason: "board_workers_composition_drift", recovery } }));
  fireEvent.click(screen.getByRole("button", { name: "Refresh Cordis host" }));
  expect(await screen.findByText("Task drafts blocked · board_workers_composition_drift")).toBeInTheDocument();
  expect(screen.getByText(`Task draft fix: ${recovery}`)).toBeInTheDocument();
  expect(normalizeBoardWorkerRuntime({ loop: "cordis.guardian.v1", owner_epoch: 3, reason: null, recovery: null })).toBeNull();
});

it("shows a blocked guardian loop and every non-ready runtime domain with its fix (#1020)", async () => {
  const recovery = "Start the Cordis runtime (npm ci --prefix runtime/cordis --ignore-scripts, then ./manage.sh local up).";
  const guardian_runtime = { loop: "blocked", owner_epoch: 2, reason: "cordis_host_unavailable", recovery };
  const runtime_domains = [
    { domain: "seraph.agent-loop.v1", owner_kind: "cordis", epoch: 2, state: "ready", reason: null, recovery: null },
    { domain: "seraph.agent-presets.v1", owner_kind: null, epoch: null, state: "missing", reason: "composition_dependency_missing",
      recovery: "Restart Seraph to seed the runtime inventory." }];
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, guardian_runtime, runtime_domains }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByText("Scheduled guardian work blocked · cordis_host_unavailable")).toBeInTheDocument();
  expect(screen.getByText(`Scheduled work fix: ${recovery}`)).toBeInTheDocument();
  const pending = screen.getByRole("list", { name: "Runtime domains needing action" });
  expect(pending).toHaveTextContent("seraph.agent-presets.v1: missing · composition_dependency_missing · fix: Restart Seraph to seed the runtime inventory.");
  expect(pending).not.toHaveTextContent("seraph.agent-loop.v1");
  const details = screen.getByTestId("advanced-diagnostics") as HTMLDetailsElement;
  expect(details.open).toBe(false);
  const warning = screen.getByTestId("runtime-warning-summary");
  expect(details.contains(warning)).toBe(false);
  expect(warning).toHaveTextContent(/1 background component needs attention/i);
  expect(normalizeGuardianRuntime({ loop: "blocked", owner_epoch: 2, reason: null, recovery: null })).toBeNull();
  expect(normalizeRuntimeDomains([{ domain: "x", owner_kind: "root", epoch: 1, state: "ready", reason: null, recovery: null }])).toEqual([]);
  expect(normalizeRuntimeDomains([{ domain: "seraph.coach.v1", owner_kind: "native", epoch: 2, state: "ready", reason: null, recovery: null }]))
    .toEqual([{ domain: "seraph.coach.v1", owner_kind: "native", epoch: 2, state: "ready", reason: null, recovery: null }]);
});
it("lists every domain when the backend reports the runtime inventory as unavailable (#1020)", async () => {
  // The exact fallback rows /api/status emits when the inventory read raises.
  const recovery = "Restart Seraph; the runtime inventory is unreadable.";
  const runtime_domains = ["seraph.agent-loop.v1", "seraph.agent-presets.v1"].map(domain => (
    { domain, owner_kind: null, epoch: null, state: "unavailable", reason: "runtime_domains_status_unavailable", recovery }));
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, runtime_domains }));
  render(<CordisRuntimePanel />);
  const pending = await screen.findByRole("list", { name: "Runtime domains needing action" });
  for (const domain of ["seraph.agent-loop.v1", "seraph.agent-presets.v1"]) {
    expect(pending).toHaveTextContent(`${domain}: unavailable · runtime_domains_status_unavailable · fix: ${recovery}`);
  }
});
const posts = () => vi.mocked(apiFetch).mock.calls.filter(([url]) => String(url).includes("/runtime/composition/"))
  .map(([url, init]) => [String(url).split("/domains/")[1], JSON.parse(String((init as RequestInit).body))]);
const delegationRow = (owner_kind: string, epoch: number) => ({ domain: "seraph.delegation.v1", owner_kind, epoch, state: "ready", reason: null, recovery: null });
it("rolls delegation back before chat, and cuts it over after chat, under one confirmation (#1020)", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains: [delegationRow("cordis", 5)] }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll chat back to legacy" }));
  await waitFor(() => expect(posts()).toHaveLength(2));
  expect(posts()).toEqual([
    ["seraph.delegation.v1/owner", { target: "legacy", expected_epoch: 5, confirm_domain: "seraph.delegation.v1" }],
    ["seraph.agent-loop.v1/owner", { target: "legacy", expected_epoch: 2, confirm_domain: "seraph.agent-loop.v1" }]]);
  expect(confirm).toHaveBeenCalledTimes(1);
  expect(confirm.mock.calls[0][0]).toContain("seraph.delegation.v1, then seraph.agent-loop.v1");
  confirm.mockRestore();
});
it("cuts chat over first and then delegation", async () => {
  const chat_runtime = { loop: "legacy.smolagents", route: "chat_agent", owner_epoch: 3, reason: null, recovery: null, owner_kind: "legacy" };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains: [delegationRow("legacy", 6)] }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Cut chat over to Cordis" }));
  await waitFor(() => expect(posts()).toHaveLength(2));
  expect(posts().map(([domain, body]) => [domain, body.target])).toEqual([
    ["seraph.agent-loop.v1/owner", "cordis"], ["seraph.delegation.v1/owner", "cordis"]]);
  confirm.mockRestore();
});
it("leaves chat unchanged when the delegation rollback is refused", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  vi.mocked(apiFetch).mockImplementation(async (url: unknown) => String(url).includes("/runtime/composition/")
    ? response({ detail: { code: "composition_not_quiescent" } }, 409)
    : response({ cordis_runtime: snapshot, chat_runtime, runtime_domains: [delegationRow("cordis", 5)] }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll chat back to legacy" }));
  expect(await screen.findByText("Chat loop change refused: composition_not_quiescent (seraph.delegation.v1); chat was not changed."))
    .toBeInTheDocument();
  expect(posts().map(([domain]) => domain)).toEqual(["seraph.delegation.v1/owner"]);
  confirm.mockRestore();
});
it("offers the delegation cutover when chat is on Cordis and delegation is legacy", async () => {
  const chat_runtime = { loop: "blocked", route: "chat_agent", owner_epoch: 2, reason: "delegation_owner_not_ready", recovery: "Cut it over in Settings", owner_kind: "cordis" };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains: [delegationRow("legacy", 7)] }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Cut delegation over to Cordis" }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()).toEqual([["seraph.delegation.v1/owner", { target: "cordis", expected_epoch: 7, confirm_domain: "seraph.delegation.v1" }]]);
  confirm.mockRestore();
});
it("does not send a chat rollback that an unreadable delegation row would refuse", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  const runtime_domains = [{ domain: "seraph.delegation.v1", owner_kind: null, epoch: null, state: "unavailable",
    reason: "runtime_domains_status_unavailable", recovery: "Restart Seraph; the runtime inventory is unreadable." }];
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll chat back to legacy" }));
  expect(await screen.findByText(/Delegation \(seraph.delegation.v1\) state is unknown/)).toBeInTheDocument();
  expect(posts()).toEqual([]);
  expect(screen.queryByRole("button", { name: "Cut delegation over to Cordis" })).toBeNull();
  confirm.mockRestore();
});
it("names the delegation cutover after a refused second step", async () => {
  const chat_runtime = { loop: "legacy.smolagents", route: "chat_agent", owner_epoch: 3, reason: null, recovery: null, owner_kind: "legacy" };
  vi.mocked(apiFetch).mockImplementation(async (url: unknown) => String(url).includes("/domains/seraph.delegation.v1/")
    ? response({ detail: { code: "composition_not_quiescent" } }, 409)
    : response({ cordis_runtime: snapshot, chat_runtime, runtime_domains: [delegationRow("legacy", 6)] }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Cut chat over to Cordis" }));
  expect(await screen.findByText(/delegation was refused: composition_not_quiescent .*Cut delegation over to Cordis/)).toBeInTheDocument();
  confirm.mockRestore();
});
it("rolls chat back alone when the delegation row is missing", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  const runtime_domains = [{ domain: "seraph.delegation.v1", owner_kind: null, epoch: null, state: "missing",
    reason: "composition_dependency_missing", recovery: "Restart Seraph to seed the runtime inventory." }];
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll chat back to legacy" }));
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts().map(([domain, body]) => [domain, body.target])).toEqual([["seraph.agent-loop.v1/owner", "legacy"]]);
  confirm.mockRestore();
});
it("holds the chat rollback for an invalid inventory row too", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  const runtime_domains = [{ domain: "seraph.delegation.v1", owner_kind: null, epoch: null, state: "blocked",
    reason: "composition_inventory_invalid", recovery: "Repair the runtime composition inventory." }];
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll chat back to legacy" }));
  expect(await screen.findByText(/Delegation \(seraph.delegation.v1\) state is unknown/)).toBeInTheDocument();
  expect(posts()).toEqual([]);
  confirm.mockRestore();
});
it("shows the scheduler and dispatch lifecycle with owner, epoch, fix and blocked jobs (#1025)", async () => {
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot,
    scheduler_runtime: { domain: "seraph.scheduler.v1", state: "blocked", reason: "cordis_host_unavailable",
      recovery: "Start the Cordis runtime.", owner: "cordis", owner_epoch: 2, owner_state: "ready", inflight: 0,
      blocked_jobs: [{ job_id: "goal_check", reason: "cordis_host_unavailable", status: "blocked" }], secret_path: "/private" },
    dispatch_runtime: { domain: "seraph.dispatch.v1", state: "active", reason: null, recovery: null, owner: "legacy",
      owner_epoch: 1, live_workers: 0, last_transition: { status: "failed", target: "cordis", reason: "composition_boot_proof_missing" } } }));
  render(<CordisRuntimePanel />);
  const list = await screen.findByRole("list", { name: "Scheduler and dispatch lifecycle" });
  expect(list).toHaveTextContent("Scheduled work: blocked · cordis_host_unavailable · cordis owner epoch 2 · fix: Start the Cordis runtime. · blocked jobs: goal_check (cordis_host_unavailable)");
  expect(list).toHaveTextContent("Task dispatch: active · legacy owner epoch 1 · last transition failed → cordis (composition_boot_proof_missing)");
  expect(list).not.toHaveTextContent("/private");
});
it("shows a malformed lifecycle row as unavailable and lists no stale job blocks beside a disabled scheduler (#1025)", async () => {
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot,
    scheduler_runtime: { domain: "seraph.scheduler.v1", state: "disabled", reason: "scheduler_disabled",
      recovery: "Enable it.", owner: "legacy", owner_epoch: 1, blocked_jobs: [{ job_id: "goal_check", reason: "cordis_host_unavailable" }] },
    dispatch_runtime: { domain: "seraph.dispatch.v1", state: "running" } }));
  render(<CordisRuntimePanel />);
  const list = await screen.findByRole("list", { name: "Scheduler and dispatch lifecycle" });
  expect(list).toHaveTextContent("Scheduled work: disabled · scheduler_disabled");
  expect(list).not.toHaveTextContent("goal_check");
  expect(list).toHaveTextContent("Task dispatch: unavailable · lifecycle_status_unreadable");
  expect(list).toHaveTextContent("fix: The runtime status for this domain is missing or unreadable");
});
it("rolls Cordis-owned interfaces back to legacy in dependency order (#1208)", async () => {
  const domains = [
    { domain: "seraph.settings.v1", owner_kind: "cordis", epoch: 2, state: "ready", reason: null, recovery: null },
    { domain: "seraph.http.v1", owner_kind: "cordis", epoch: 3, state: "ready", reason: null, recovery: null },
    { domain: "seraph.websocket.v1", owner_kind: "legacy", epoch: 1, state: "ready", reason: null, recovery: null }];
  vi.mocked(apiFetch).mockImplementation(async (input: RequestInfo | URL) => String(input).endsWith("/api/runtime/status")
    ? response({ cordis_runtime: snapshot, runtime_domains: domains }) : response({ transition: {}, domains: [] }));
  vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel />);
  fireEvent.click(await screen.findByRole("button", { name: "Roll interfaces back to legacy" }));
  await waitFor(() => expect(vi.mocked(apiFetch).mock.calls.filter(([url]) => String(url).includes("/owner")).length).toBe(2));
  const moves = vi.mocked(apiFetch).mock.calls.filter(([url]) => String(url).includes("/owner"))
    .map(([url, init]) => [String(url).split("/domains/")[1], JSON.parse(String((init as RequestInit).body))]);
  // HTTP depends on settings, so it rolls back first; a legacy-owned WebSocket is not touched.
  expect(moves).toEqual([
    ["seraph.http.v1/owner", { target: "legacy", expected_epoch: 3, confirm_domain: "seraph.http.v1" }],
    ["seraph.settings.v1/owner", { target: "legacy", expected_epoch: 2, confirm_domain: "seraph.settings.v1" }]]);
});
it("offers no interface rollback while every interface is legacy-owned", async () => {
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, runtime_domains: [
    { domain: "seraph.http.v1", owner_kind: "legacy", epoch: 1, state: "ready", reason: null, recovery: null }] }));
  render(<CordisRuntimePanel />); await screen.findByText("blocked · node_unsupported");
  expect(screen.queryByRole("button", { name: "Roll interfaces back to legacy" })).toBeNull();
});
it("offers the interface rollback in managed mode without a manual refresh (#1208)", async () => {
  vi.mocked(apiFetch).mockImplementation(async (input: RequestInfo | URL) => String(input).endsWith("/api/runtime/status")
    ? response({ runtime_domains: [
      { domain: "seraph.http.v1", owner_kind: "cordis", epoch: 4, state: "ready", reason: null, recovery: null }] })
    : response({ transition: {}, domains: [] }));
  vi.spyOn(window, "confirm").mockReturnValue(true);
  render(<CordisRuntimePanel managed metadata={{ ...snapshot }} />);
  // Host state comes from the parent's metadata; only the owner rows were read.
  expect(await screen.findByText("blocked · node_unsupported")).toBeInTheDocument();
  fireEvent.click(await screen.findByRole("button", { name: "Roll interfaces back to legacy" }));
  await waitFor(() => expect(vi.mocked(apiFetch).mock.calls.some(([url]) => String(url).endsWith("/seraph.http.v1/owner"))).toBe(true));
  const move = vi.mocked(apiFetch).mock.calls.find(([url]) => String(url).endsWith("/seraph.http.v1/owner"))!;
  expect(JSON.parse(String((move[1] as RequestInit).body))).toEqual({ target: "legacy", expected_epoch: 4, confirm_domain: "seraph.http.v1" });
});
it("lists optional adapters that are not running with their fix, without blocking the panel (#1209)", async () => {
  const adapter_runtime = { managed: true, degraded: true, domains: [], adapters: [
    { adapter: "daemon_ingest", domain: "seraph.observer.v1", label: "Native daemon context and capture ingest",
      state: "degraded", reason: "cordis_boot_proof_missing", recovery: "Start the Cordis runtime or roll the domain back." },
    { adapter: "screenshot_folder", domain: "seraph.observer.v1", label: "Screenshot-folder ingest and analysis",
      state: "active", reason: null, recovery: null },
    { adapter: "telegram", domain: "seraph.channels.v1", label: "Telegram channel", state: "inactive",
      reason: "adapter_consent_missing", recovery: "Pair Telegram and grant the telegram_transit consent from Settings." }] };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, adapter_runtime }));
  render(<CordisRuntimePanel />);
  const list = await screen.findByRole("list", { name: "Optional adapters not running" });
  expect(list).toHaveTextContent("Native daemon context and capture ingest: degraded · cordis_boot_proof_missing");
  expect(list).toHaveTextContent("fix: Start the Cordis runtime or roll the domain back.");
  expect(list).toHaveTextContent("Telegram channel: inactive · adapter_consent_missing");
  expect(list).not.toHaveTextContent("Screenshot-folder");
  expect(screen.getByText(/Some optional connections are paused; chat, goals, tasks, and settings keep working/)).toBeInTheDocument();
  expect(screen.getByText("blocked · node_unsupported")).toBeInTheDocument();
});
it("shows no adapter list when every optional adapter is active or the status is malformed", async () => {
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, adapter_runtime: { managed: true, degraded: false,
    adapters: [{ adapter: "telegram", domain: "seraph.channels.v1", label: "Telegram channel", state: "bogus", reason: null, recovery: null }] } }));
  render(<CordisRuntimePanel />); await screen.findByText("blocked · node_unsupported");
  expect(screen.queryByRole("list", { name: "Optional adapters not running" })).toBeNull();
});
it("offers no rollback to legacy once the legacy owner is retired, and names the backup (#1211)", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  const runtime_domains = [{ domain: "seraph.http.v1", owner_kind: "cordis", epoch: 4, state: "ready", reason: null, recovery: null }];
  const legacy_retirement = { state: "retired", reason: null, domains: [], backup_path: "/workspace-backups/seraph-backup.zip" };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, runtime_domains, legacy_retirement }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByRole("status", { name: "Legacy owner retirement" })).toHaveTextContent(
    "Legacy owner retired. Pre-retirement backup: /workspace-backups/seraph-backup.zip.");
  expect(screen.queryByRole("button", { name: "Roll chat back to legacy" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Roll interfaces back to legacy" })).toBeNull();
});
it("names the rolled-back domains and a failed backup while the retirement waits (#1211)", async () => {
  const chat_runtime = { loop: "cordis.agent-loop.v1", route: "chat_agent", owner_epoch: 2, reason: null, recovery: null, owner_kind: "cordis" };
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, legacy_retirement: {
    state: "refused", reason: "legacy_retirement_domains_rolled_back", domains: ["seraph.guardian.v1"], backup_path: null } }));
  const { unmount } = render(<CordisRuntimePanel />);
  expect(await screen.findByRole("status", { name: "Legacy owner retirement" })).toHaveTextContent("cut seraph.guardian.v1 over to Cordis again");
  // Not retired yet: the rollback is still offered on this install.
  expect(screen.getByRole("button", { name: "Roll chat back to legacy" })).toBeInTheDocument();
  unmount();
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, legacy_retirement: {
    state: "backup_failed", reason: "state_maintenance_backup_failed", domains: [], backup_path: null } }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByRole("status", { name: "Legacy owner retirement" })).toHaveTextContent(
    "the pre-retirement backup failed (state_maintenance_backup_failed)");
});
it("names the domains a waiting retirement needs on Cordis, and a failed resume's restart (#1211)", async () => {
  const { legacyRetirementLabel } = await import("../../lib/cordisRuntime");
  expect(legacyRetirementLabel({ state: "waiting", reason: "legacy_retirement_domains_not_cut_over", domains: ["seraph.goals.v1"], backup_path: null }))
    .toBe("Legacy owner retirement waits: seraph.goals.v1 not on Cordis yet; it runs at a start whose plugin tree proves them.");
  expect(legacyRetirementLabel({ state: "backup_failed", reason: "state_maintenance_resume_failed", domains: [], backup_path: null }))
    .toContain("restart Seraph");
  expect(legacyRetirementLabel({ state: "deferred", reason: "composition_owner_lease_missing", domains: [], backup_path: null })).toBeNull();
});
it("names the undeclared workspace entry that refused the pre-retirement backup (#1211)", async () => {
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, legacy_retirement: {
    state: "backup_failed", reason: "state_maintenance_backup_unknown_workspace_path", domains: [], backup_path: null,
    unknown_path: "agent-notes" } }));
  render(<CordisRuntimePanel />);
  const line = await screen.findByRole("status", { name: "Legacy owner retirement" });
  expect(line).toHaveTextContent('refused an undeclared entry in the workspace, "agent-notes". Move it out of the workspace or remove it');
  const { normalizeLegacyRetirement } = await import("../../lib/cordisRuntime");
  expect(normalizeLegacyRetirement({ state: "backup_failed", reason: null, domains: [], backup_path: null, unknown_path: "" })).toBeNull();
  expect(normalizeLegacyRetirement({ state: "backup_failed", reason: null, domains: [], backup_path: null, unknown_path: 7 })).toBeNull();
  expect(normalizeLegacyRetirement({ state: "retired", reason: null, domains: [], backup_path: "/b.zip" })?.unknown_path).toBeNull();
});
it("drops a malformed legacy retirement status instead of guessing (#1211)", async () => {
  const { normalizeLegacyRetirement } = await import("../../lib/cordisRuntime");
  expect(normalizeLegacyRetirement({ state: "retired", reason: null, domains: [], backup_path: "/b.zip" })).not.toBeNull();
  expect(normalizeLegacyRetirement({ state: "gone", reason: null, domains: [], backup_path: null })).toBeNull();
  expect(normalizeLegacyRetirement({ state: "refused", reason: null, domains: "seraph.guardian.v1", backup_path: null })).toBeNull();
  expect(normalizeLegacyRetirement(null)).toBeNull();
});
it("normalizes and renders native loop statuses for chat, guardian, and board workers (#1026)", async () => {
  const chat_runtime = { loop: "native.agent-loop.v1", route: "chat_agent", owner_epoch: 3, reason: null, recovery: null, owner_kind: "native" };
  const guardian_runtime = { loop: "native.guardian.v1", owner_epoch: 3, reason: null, recovery: null };
  const board_worker_runtime = { loop: "native.board-workers.v1", owner_epoch: 3, reason: null, recovery: null };
  expect(normalizeChatRuntime(chat_runtime)).toEqual(chat_runtime);
  expect(normalizeGuardianRuntime(guardian_runtime)).toEqual(guardian_runtime);
  expect(normalizeBoardWorkerRuntime(board_worker_runtime)).toEqual(board_worker_runtime);
  vi.mocked(apiFetch).mockResolvedValue(response({ cordis_runtime: snapshot, chat_runtime, guardian_runtime, board_worker_runtime }));
  render(<CordisRuntimePanel />);
  expect(await screen.findByText("Chat: Native agent loop (native.agent-loop.v1) · route chat_agent · owner epoch 3")).toBeInTheDocument();
  expect(screen.getByText("Scheduled guardian work: Native guardian loop (native.guardian.v1) · owner epoch 3")).toBeInTheDocument();
  expect(screen.getByText("Task drafts: Native board-workers loop (native.board-workers.v1) · owner epoch 3")).toBeInTheDocument();
});
