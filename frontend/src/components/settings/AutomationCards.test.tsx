import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { nextCronRun } from "../cockpit/SourceWatchForm";
import { AgentNetworkAllowListPanel, agentNetworkCard, normalizeAgentNetworkAllowList } from "./AgentNetworkAllowListPanel";
import { BackgroundInferencePanel, backgroundJobsCard, normalizeBackgroundInference } from "./BackgroundInferencePanel";
import { ReportDeliveryPanel, reportsCard } from "./ReportDeliveryPanel";
import { RepoSandboxPanel, repoSandboxCard, type RepoSandboxPayload } from "./RepoSandboxPanel";
import { SCREENSHOT_FOLDER_STALE_HINT, ScreenshotFolderPanel, screenshotFolderCard } from "./ScreenshotFolderPanel";
import { goalWatchesCard, goalWatchLine, SourceWatchPanel, watchTargetLabel } from "./SourceWatchPanel";
import { ArtifactStorageScope, settingsFromScreenAnalysis, type ArtifactStorageSettings, type ArtifactStorageState } from "./settingsData";
import { CARD_LAST_SEEN, CARD_MAYBE_STALE, SettingsDeepLinkContext } from "./settingsLayout";
import { WorkflowPanel, workflowsCard } from "./WorkflowPanel";
import type { WorkflowInfo } from "./workflowDraft";

// #1280: every Automation card leads with one plain status line and at most
// one button that only re-reads or opens Details; everything else sits under
// a closed Details.

const NO_JARGON = /_|revision|fingerprint|sha256|\/api\/|https?:/i;

afterEach(() => { vi.unstubAllGlobals(); });

type Answer = unknown | (() => Response | Promise<Response>);

/** Answer GETs by URL suffix (a function answers per call); everything else is a 404 the panels already handle. */
function routes(table: Record<string, Answer>, onWrite?: (url: string, init: RequestInit) => Response | undefined) {
  return vi.fn((input: unknown, init?: RequestInit) => {
    const url = String(input);
    if (init?.method && init.method !== "GET") {
      const answer = onWrite?.(url, init);
      if (answer) return Promise.resolve(answer);
    }
    const hit = Object.keys(table).filter((suffix) => url.endsWith(suffix)).sort((a, b) => b.length - a.length)[0];
    if (!hit) return Promise.resolve(new Response(JSON.stringify({ detail: { code: "not_found" } }), { status: 404 }));
    const value = table[hit];
    return Promise.resolve(typeof value === "function" ? (value as () => Response | Promise<Response>)() : ok(value));
  });
}
const ok = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
const down = () => new Response(JSON.stringify({ detail: { code: "unavailable" } }), { status: 503 });
/** Answers in turn, repeating the last. */
const inTurn = (...answers: Array<() => Response>) => {
  let index = 0;
  return () => answers[Math.min(index++, answers.length - 1)]();
};

const writes = () => vi.mocked(fetch).mock.calls.filter(([, init]) => ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() !== "GET");

/** Render a card, check its Details starts closed, then press its one button and check where focus lands. */
async function revealsOnto(view: ReturnType<typeof render>, status: string, button: string, focused: () => HTMLElement) {
  expect(await screen.findByText(status)).toBeInTheDocument();
  const details = view.container.querySelector("details") as HTMLDetailsElement;
  expect(details.open).toBe(false);
  const before = writes().length;
  fireEvent.click(screen.getAllByRole("button", { name: button })[0]);
  expect(details.open).toBe(true);
  // The card's button only opens Details: it sends nothing.
  expect(writes().length).toBe(before);
  expect(focused()).toHaveFocus();
  expect(screen.queryAllByRole("button", { name: button }).filter((node) => !details.contains(node))).toHaveLength(0);
  return details;
}

function checkWording(card: { status: string; detail?: string; action?: string }) {
  expect(`${card.status} ${card.detail ?? ""} ${card.action ?? ""}`).not.toMatch(NO_JARGON);
}

// ---------------------------------------------------------------- Workflows

const workflow = (name: string, extra: Partial<WorkflowInfo> = {}): WorkflowInfo => ({
  name, tool_name: `workflow_${name}`, description: `${name} description`, inputs: {}, requires_tools: ["write_file"],
  requires_skills: [], user_invocable: true, enabled: true, step_count: 2, file_path: `/tmp/${name}.md`,
  policy_modes: ["balanced"], execution_boundaries: ["workspace_write"], risk_level: "medium", requires_approval: false,
  approval_behavior: "never", is_available: true, missing_tools: [], missing_skills: [], ...extra,
}) as WorkflowInfo;

describe("Workflows card", () => {
  it.each([
    [[], false, false, "checking", "Checking workflows…", "off"],
    [[], false, true, "unreadable", "Seraph can't read the workflows.", "bad"],
    [[], true, false, "none", "No workflows yet.", "off"],
    [[workflow("brief")], true, false, "on", "The workflow is on.", "good"],
    [[workflow("brief"), workflow("snapshot")], true, false, "on", "All 2 workflows are on.", "good"],
    [[workflow("brief"), workflow("snapshot", { enabled: false })], true, false, "on", "1 of 2 workflows are on.", "good"],
    [[workflow("brief", { enabled: false })], true, false, "off", "The workflow is off.", "off"],
    [[workflow("brief", { is_available: false, missing_tools: ["write_file"] }), workflow("snapshot")], true, false, "cannot-run", "1 workflow can't run right now.", "warn"],
  ])("%#: picks the first state that applies", (list, loaded, failed, kind, status, tone) => {
    const card = workflowsCard(list as WorkflowInfo[], loaded as boolean, failed as boolean);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("offers Try again only to re-read, and keeps the last list when a later read fails", () => {
    expect(workflowsCard([], false, true)).toMatchObject({ action: "Try again", retry: true });
    expect(workflowsCard([workflow("brief")], true, true)).toMatchObject({ status: "The workflow is on.", tone: "warn", detail: CARD_LAST_SEEN, action: "Try again", retry: true });
    expect(workflowsCard([workflow("brief")], true, false, true)).toMatchObject({ status: "The workflow is on.", tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("Review opens Details on the workflow that can't run; on/off and name stay on top", async () => {
    vi.stubGlobal("fetch", routes({ "/api/workflows": { workflows: [workflow("brief", { is_available: false, missing_tools: ["write_file"] })] } }));
    const view = render(<WorkflowPanel />);
    const details = await revealsOnto(view, "1 workflow can't run right now.", "Review Workflows", () => document.getElementById("workflow-details-brief")!);
    expect(details).toContainElement(screen.getByText(/missing tools: write_file/));
    expect(details).toContainElement(screen.getByText(/2 steps · medium risk/));
    expect(details).toContainElement(screen.getByRole("button", { name: "Reload" }));
    const toggle = screen.getByRole("switch", { name: "brief" });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(details.contains(toggle)).toBe(false);
    expect(details.contains(screen.getByText("brief description"))).toBe(false);
    // The row on top says it can't run, too.
    expect(details.contains(screen.getByText("Can't run right now."))).toBe(false);
  });

  it("shows the last list when a read after a switch fails, and Try again reads again", async () => {
    let enabled = true;
    vi.stubGlobal("fetch", routes(
      { "/api/workflows": inTurn(() => ok({ workflows: [workflow("brief", { enabled })] }), down, () => ok({ workflows: [workflow("brief", { enabled })] })) },
      (url) => (url.endsWith("/api/workflows/brief") ? (enabled = false, ok({})) : undefined),
    ));
    render(<WorkflowPanel />);
    expect(await screen.findByText("The workflow is on.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: "brief" }));
    expect(await screen.findByText(CARD_LAST_SEEN)).toBeInTheDocument();
    expect(screen.getByText("The workflow is on.")).toBeInTheDocument();
    const before = writes().length;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Workflows" }));
    expect(await screen.findByText("The workflow is off.")).toBeInTheDocument();
    expect(screen.queryByText(CARD_LAST_SEEN)).not.toBeInTheDocument();
    expect(writes().length).toBe(before);
  });
});

// ------------------------------------------------------------ Goal watches

const goalTree = [{ id: "goal-1", title: "Ship the report", revision: 6, status: "active", children: [] }];
const goals = [{ id: "goal-1", title: "Ship the report", revision: 6 }];
const watch = (extra: Record<string, unknown> = {}) => ({
  id: "w1", goal_id: "goal-1", goal_revision: 6, plan_revision: 1, state: "active", write_mode: "approval_each_run",
  sources: [{ source_key: "primary", kind: "workspace_text", target: "notes/plan.md" }],
  schedule: { cron: "0 * * * *", timezone: "UTC", enabled: true }, last_status: null, ...extra,
});
const watchState = (watches: unknown[], loaded = true, failed = false) => ({ watches: watches as never, loaded, failed });

describe("Goal watches card", () => {
  it.each([
    [{ goals: [], goalsLoaded: false, goalsFailed: false, watches: watchState([], false) }, "checking", "Checking goal watches…", "off"],
    [{ goals: [], goalsLoaded: false, goalsFailed: true, watches: watchState([], false) }, "unreadable", "Seraph can't read your goals.", "bad"],
    [{ goals: [], goalsLoaded: true, goalsFailed: false, watches: watchState([], false) }, "no-goals", "No goals to watch yet.", "off"],
    [{ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([], false) }, "checking", "Checking goal watches…", "off"],
    [{ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([], false, true) }, "unreadable", "Seraph can't read the goal watches.", "bad"],
    [{ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([]) }, "none", "No goal watches yet.", "off"],
    [{ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([watch()]) }, "on", "1 goal watch.", "good"],
    [{ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([watch({ last_error_code: "source_unreachable" })]) }, "blocked", "The goal watch is blocked.", "warn"],
    [{ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([watch(), watch({ id: "w2", state: "blocked" })]) }, "blocked", "1 of 2 goal watches is blocked.", "warn"],
  ])("%#: picks the first state that applies", (read, kind, status, tone) => {
    const card = goalWatchesCard(read as never);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("offers New watch only as a way into Details, and Try again after a failed read", () => {
    expect(goalWatchesCard({ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([watch()]) }))
      .toMatchObject({ action: "New watch", reveal: "source-watch-source" });
    expect(goalWatchesCard({ goals, goalsLoaded: true, goalsFailed: false, watches: watchState([watch()], true, true) }))
      .toMatchObject({ status: "1 goal watch.", tone: "warn", detail: CARD_LAST_SEEN, action: "Try again", retry: true });
  });

  it("works out the next run from the watch's schedule, in plain words", () => {
    const now = new Date("2026-12-09T10:30:00Z");
    const format = (iso: string) => new Intl.DateTimeFormat(undefined, { timeZone: "UTC", dateStyle: "medium", timeStyle: "short" }).format(new Date(iso));
    expect(goalWatchLine(watch() as never, goals, now)).toBe(`Ship the report, watching notes/plan.md: next run ${format("2026-12-09T11:00:00Z")}.`);
    expect(goalWatchLine(watch({ schedule: { cron: "0 8 * * *", timezone: "UTC", enabled: false, configured_enabled: false } }) as never, goals, now))
      .toBe("Ship the report, watching notes/plan.md: runs only when you start it.");
    expect(goalWatchLine(watch({ goal_id: "gone", state: "blocked" }) as never, goals, now)).toBe("A goal, watching notes/plan.md: blocked.");
    expect(goalWatchLine(watch({ sources: [] }) as never, goals, now)).toBe(`Ship the report: next run ${format("2026-12-09T11:00:00Z")}.`);
    expect(nextCronRun("0 */6 * * *", "UTC", now)?.toISOString()).toBe("2026-12-09T12:00:00.000Z");
    expect(nextCronRun("0 8 * * *", "UTC", now)?.toISOString()).toBe("2026-12-10T08:00:00.000Z");
    expect(nextCronRun("*/15 * * * *", "UTC", now)?.toISOString()).toBe("2026-12-09T10:45:00.000Z");
    expect(nextCronRun("0 8 * * 1", "UTC", now)).toBeNull();
    // Midnight is hour 0, not 24.
    expect(nextCronRun("0 0 * * *", "UTC", now)?.toISOString()).toBe("2026-12-10T00:00:00.000Z");
    // A step of 0 never fires.
    expect(nextCronRun("*/0 * * * *", "UTC", now)).toBeNull();
    expect(nextCronRun("0 */0 * * *", "UTC", now)).toBeNull();
  });

  it("names a web address by its host only, so no URL sits above Details", () => {
    const now = new Date("2026-12-09T10:30:00Z");
    const web = watch({ sources: [{ source_key: "primary", kind: "https_text", target: "https://example.org/updates.txt" }] });
    const line = goalWatchLine(web as never, goals, now);
    expect(line).toMatch(/^Ship the report, watching example\.org: next run /);
    expect(line).not.toMatch(NO_JARGON);
    expect(watchTargetLabel("http://example.org:8080/feed?x=1")).toBe("example.org:8080");
    expect(watchTargetLabel("notes/plan.md")).toBe("notes/plan.md");
  });

  it("lists watches with their next run on top; New watch opens Details on the source field", async () => {
    vi.stubGlobal("fetch", routes({ "/api/goals/tree": goalTree, "/api/capabilities/source-watches": [watch()] }));
    const view = render(<SourceWatchPanel />);
    expect(await screen.findByText(/^Ship the report, watching notes\/plan.md: next run /)).toBeInTheDocument();
    await revealsOnto(view, "1 goal watch.", "New watch", () => screen.getByLabelText("Guardian source"));
  });

  it("Review opens Details on the blocked watch", async () => {
    vi.stubGlobal("fetch", routes({ "/api/goals/tree": goalTree, "/api/capabilities/source-watches": [watch({ last_error_code: "source_unreachable" })] }));
    const view = render(<SourceWatchPanel />);
    await revealsOnto(view, "The goal watch is blocked.", "Review Goal watches", () => document.getElementById("source-watch-record-w1")!);
  });

  it("Review selects the goal of a blocked watch that isn't the first goal, and lands on it", async () => {
    const twoGoals = [...goalTree, { id: "goal-2", title: "Read the news", revision: 3, status: "active", children: [] }];
    vi.stubGlobal("fetch", routes({
      "/api/goals/tree": twoGoals,
      "/api/capabilities/source-watches": [watch(), watch({ id: "w2", goal_id: "goal-2", last_error_code: "source_unreachable" })],
    }));
    const view = render(<SourceWatchPanel />);
    expect(await screen.findByText("1 of 2 goal watches is blocked.")).toBeInTheDocument();
    // The form starts on the first goal, so the blocked watch is not listed yet.
    await waitFor(() => expect(document.getElementById("source-watch-record-w1")).not.toBeNull());
    expect(document.getElementById("source-watch-record-w2")).toBeNull();
    await revealsOnto(view, "1 of 2 goal watches is blocked.", "Review Goal watches", () => document.getElementById("source-watch-record-w2")!);
    expect(document.getElementById("source-watch-record-w1")).toBeNull();
  });

  it("a form that mounts again later does not select the Review goal again unasked", async () => {
    const twoGoals = [...goalTree, { id: "goal-2", title: "Read the news", revision: 3, status: "active", children: [] }];
    vi.stubGlobal("fetch", routes({
      "/api/goals/tree": inTurn(() => ok(twoGoals), () => ok([]), () => ok(twoGoals)),
      "/api/capabilities/source-watches": [watch(), watch({ id: "w2", goal_id: "goal-2", last_error_code: "source_unreachable" })],
    }));
    const view = render(<SourceWatchPanel />);
    await revealsOnto(view, "1 of 2 goal watches is blocked.", "Review Goal watches", () => document.getElementById("source-watch-record-w2")!);
    // No goals for a moment takes the form away; when they come back, it starts on the first goal.
    fireEvent.click(screen.getByRole("button", { name: "Refresh goal labels" }));
    expect(await screen.findByText("No goal revisions are available for a source watch.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Refresh goal labels" }));
    expect(await screen.findByRole("combobox", { name: "Guardian goal" })).toHaveValue("goal-1");
    await waitFor(() => expect(document.getElementById("source-watch-record-w1")).not.toBeNull());
    expect(document.getElementById("source-watch-record-w2")).toBeNull();
  });

  it("Review on a blocked watch whose goal is gone lands on the Details toggle", async () => {
    vi.stubGlobal("fetch", routes({
      "/api/goals/tree": goalTree,
      "/api/capabilities/source-watches": [watch(), watch({ id: "w2", goal_id: "gone", last_error_code: "source_unreachable" })],
    }));
    const view = render(<SourceWatchPanel />);
    await waitFor(() => expect(document.getElementById("source-watch-record-w1")).not.toBeNull());
    await revealsOnto(view, "1 of 2 goal watches is blocked.", "Review Goal watches", () => screen.getByLabelText("Goal watches details"));
    // The goal can't be chosen, so the form stays where it was.
    expect(screen.getByRole("combobox", { name: "Guardian goal" })).toHaveValue("goal-1");
    expect(document.getElementById("source-watch-record-w2")).toBeNull();
  });

  it("shows the last list when a later read fails, and Try again reads goals and watches again", async () => {
    vi.stubGlobal("fetch", routes({ "/api/goals/tree": goalTree, "/api/capabilities/source-watches": inTurn(() => ok([watch()]), down, () => ok([watch(), watch({ id: "w2" })])) }));
    render(<SourceWatchPanel />);
    expect(await screen.findByText("1 goal watch.")).toBeInTheDocument();
    const refresh = screen.getByRole("button", { name: "Refresh watches" });
    await waitFor(() => expect(refresh).toBeEnabled());
    fireEvent.click(refresh);
    expect(await screen.findByText(CARD_LAST_SEEN)).toBeInTheDocument();
    expect(screen.getByText("1 goal watch.")).toBeInTheDocument();
    const before = writes().length;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Goal watches" }));
    expect(await screen.findByText("2 goal watches.")).toBeInTheDocument();
    expect(writes().length).toBe(before);
  });
});

// ------------------------------------------------------------ Repo sandbox

const sandboxPayload = {
  enabled: true, docker_socket: "", worker_image_digest: "", profile: "repo-python-pytest-v1",
  limits: { max_cpu_seconds: 120, max_memory_bytes: 512 * 1024 * 1024, max_pids: 64, max_wall_seconds: 180 },
  limits_digest: "a".repeat(64), limits_editable: false,
  preflight: { ok: false, status: "blocked", reason: "resource_controller_unavailable:cpu" },
  status: "blocked", configuration_error: null, operator_visible: true,
};
const saved = (extra: Partial<RepoSandboxPayload>) => ({
  executor_kind: "docker_rootless", enabled: true, preparation_ready: false, execution_ready: false, ...extra,
}) as RepoSandboxPayload;

describe("Repo sandbox card", () => {
  it.each([
    [null, true, false, "checking", "Checking the repo sandbox…", "off"],
    [null, false, true, "unreadable", "Seraph can't read the repo sandbox status.", "bad"],
    [saved({ enabled: false }), false, false, "off", "Off.", "off"],
    [saved({}), false, false, "blocked", "Blocked: not verified yet.", "warn"],
    [saved({ execution_ready: true, preparation_ready: true }), false, false, "ready", "Ready.", "good"],
    [saved({ executor_kind: "local", preparation_ready: true }), false, false, "ready", "Ready. Each job asks for your OK before it runs on this computer.", "good"],
  ])("%#: picks the first state that applies", (value, loading, failed, kind, status, tone) => {
    const card = repoSandboxCard(value, loading as boolean, failed as boolean);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("only re-reads or opens Details, and marks the last state after a failed read or save", () => {
    // Check sandbox re-reads the status; it never saves.
    expect(repoSandboxCard(saved({}), false, false)).toMatchObject({ action: "Check sandbox", retry: true });
    expect(repoSandboxCard(saved({ execution_ready: true }), false, true)).toMatchObject({ status: "Ready.", tone: "warn", detail: CARD_LAST_SEEN, retry: true });
    expect(repoSandboxCard(saved({ execution_ready: true }), false, false, true)).toMatchObject({ status: "Ready.", tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("Check sandbox reads the status again and sends nothing else", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/repo-sandbox": inTurn(() => ok(sandboxPayload), () => ok({ ...sandboxPayload, execution_ready: true, preparation_ready: true })) }));
    render(<RepoSandboxPanel />);
    expect(await screen.findByText("Blocked: not verified yet.")).toBeInTheDocument();
    const check = screen.getByRole("button", { name: "Check sandbox" });
    await waitFor(() => expect(check).toBeEnabled());
    fireEvent.click(check);
    expect(await screen.findByText("Ready.")).toBeInTheDocument();
    expect(writes()).toHaveLength(0);
  });

  it("holds Check sandbox while a read is already running", async () => {
    let finish: (response: Response) => void = () => undefined;
    const pending = () => new Promise<Response>((resolve) => { finish = resolve; });
    let calls = 0;
    vi.stubGlobal("fetch", routes({ "/api/settings/repo-sandbox": () => (calls++ === 0 ? ok(sandboxPayload) : pending()) }));
    render(<RepoSandboxPanel />);
    expect(await screen.findByText("Blocked: not verified yet.")).toBeInTheDocument();
    const check = screen.getByRole("button", { name: "Check sandbox" });
    await waitFor(() => expect(check).toBeEnabled());
    fireEvent.click(check);
    await waitFor(() => expect(check).toBeDisabled());
    fireEvent.click(check);
    expect(calls).toBe(2);
    await act(async () => { finish(ok({ ...sandboxPayload, execution_ready: true, preparation_ready: true })); });
    expect(await screen.findByText("Ready.")).toBeInTheDocument();
  });

  it("keeps the last state seen when a refresh fails, and Try again reads again", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/repo-sandbox": inTurn(() => ok(sandboxPayload), down, () => ok({ ...sandboxPayload, enabled: false })) }));
    render(<RepoSandboxPanel />);
    expect(await screen.findByText("Blocked: not verified yet.")).toBeInTheDocument();
    const refresh = screen.getByRole("button", { name: "refresh status" });
    await waitFor(() => expect(refresh).toBeEnabled());
    fireEvent.click(refresh);
    expect(await screen.findByText(CARD_LAST_SEEN)).toBeInTheDocument();
    expect(screen.getByText("Blocked: not verified yet.")).toBeInTheDocument();
    const before = writes().length;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Repo sandbox" }));
    expect(await screen.findByText("Off.")).toBeInTheDocument();
    expect(writes().length).toBe(before);
  });
});

// ----------------------------------------------------------- Agent network

const TCP = { kind: "this_computer", protocol: "tcp", port: 11434 };
const LAN = { kind: "local_network", address: "192.168.1.50" };
const allowList = (entries: unknown[], extra: Record<string, unknown> = {}) => ({
  entries, effective_entries: entries, inactive_entries: [], status: entries.length ? "active" : "empty",
  inactive_reason: null, inactive_detail: null, error_code: null, consent_note: null, refused_ports: [80, 443], ...extra,
});
const network = (value: unknown) => normalizeAgentNetworkAllowList(value);

describe("Agent network card", () => {
  it.each([
    [null, false, "checking", "Checking the agent network list…", "off"],
    [null, true, "unreadable", "Seraph can't read the agent network list.", "bad"],
    [network(allowList([])), false, "none", "Nothing allowed. Agent commands can't reach local services.", "off"],
    [network(allowList([TCP])), false, "active", "1 local service allowed.", "good"],
    [network(allowList([TCP, LAN], { inactive_entries: [{ entry: LAN, reason: "address_this_computer" }] })), false, "partly", "2 local services allowed. 1 isn't in effect.", "warn"],
    [network(allowList([TCP], { status: "inactive", inactive_detail: "Internet: off." })), false, "inactive", "1 local service allowed, but not in effect right now.", "warn"],
    [network(allowList([], { error_code: "agent_network_allowlist_unreadable" })), false, "saved-unreadable", "The saved list can't be read, so nothing is allowed.", "warn"],
  ])("%#: picks the first state that applies", (value, failed, kind, status, tone) => {
    const card = agentNetworkCard(value, failed as boolean);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("keeps the last list when a later read fails, and marks a save that did not go through", () => {
    expect(agentNetworkCard(network(allowList([TCP])), true)).toMatchObject({ status: "1 local service allowed.", tone: "warn", detail: CARD_LAST_SEEN, retry: true });
    expect(agentNetworkCard(network(allowList([TCP])), false, true)).toMatchObject({ tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("Review opens Details on why the list is not in effect", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/agent-network-allowlist": allowList([TCP], { status: "inactive", inactive_detail: "Internet: off." }) }));
    const view = render(<AgentNetworkAllowListPanel />);
    const details = await revealsOnto(view, "1 local service allowed, but not in effect right now.", "Review Agent network", () => screen.getByText(/Inactive: Internet: off\./));
    expect(details).toContainElement(screen.getByLabelText("Allow-list entry value"));
  });

  it("Review opens Details on the add field when the saved list can't be read", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/agent-network-allowlist": allowList([], { error_code: "agent_network_allowlist_unreadable" }) }));
    const view = render(<AgentNetworkAllowListPanel />);
    await revealsOnto(view, "The saved list can't be read, so nothing is allowed.", "Review Agent network", () => screen.getByLabelText("Allow-list entry value"));
  });

  it("a refused entry (422) leaves the card current; a server error marks it maybe out of date", async () => {
    let answer = () => new Response(JSON.stringify({ detail: { code: "agent_network_allowlist_invalid", message: "port 8004 is Seraph's own" } }), { status: 422 });
    vi.stubGlobal("fetch", routes({ "/api/settings/agent-network-allowlist": allowList([TCP]) }, (_url, init) => (init.method === "PUT" ? answer() : undefined)));
    render(<AgentNetworkAllowListPanel />);
    expect(await screen.findByText("1 local service allowed.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Allow-list entry value"), { target: { value: "8004" } });
    const add = screen.getByRole("button", { name: "Add" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: port 8004 is Seraph's own");
    expect(screen.queryByText(CARD_MAYBE_STALE)).not.toBeInTheDocument();
    answer = down;
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(await screen.findByText(CARD_MAYBE_STALE)).toBeInTheDocument();
  });

  it("a refused entry after a server error keeps the mark; a save that goes through clears it", async () => {
    let answer = down;
    vi.stubGlobal("fetch", routes({ "/api/settings/agent-network-allowlist": allowList([TCP]) }, (_url, init) => (init.method === "PUT" ? answer() : undefined)));
    render(<AgentNetworkAllowListPanel />);
    expect(await screen.findByText("1 local service allowed.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Allow-list entry value"), { target: { value: "8004" } });
    const add = screen.getByRole("button", { name: "Add" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(await screen.findByText(CARD_MAYBE_STALE)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("It may not have saved (503); refresh before retrying.");
    answer = () => new Response(JSON.stringify({ detail: { code: "agent_network_allowlist_invalid", message: "port 8004 is Seraph's own" } }), { status: 422 });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: port 8004 is Seraph's own");
    // The refused entry changed nothing, so whatever the 503 left stays marked.
    expect(screen.getByText(CARD_MAYBE_STALE)).toBeInTheDocument();
    answer = () => new Response(JSON.stringify({ detail: "nope" }), { status: 409 });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not saved (409).");
    expect(screen.getByText(CARD_MAYBE_STALE)).toBeInTheDocument();
    answer = () => ok(allowList([TCP]));
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    await waitFor(() => expect(screen.queryByText(CARD_MAYBE_STALE)).not.toBeInTheDocument());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("a fresh read after a save with no clear answer clears the mark", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/agent-network-allowlist": allowList([TCP]) }, (_url, init) => (init.method === "PUT" ? down() : undefined)));
    render(<AgentNetworkAllowListPanel />);
    expect(await screen.findByText("1 local service allowed.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh list" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Allow-list entry value"), { target: { value: "8004" } });
    const add = screen.getByRole("button", { name: "Add" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);
    expect(await screen.findByText(CARD_MAYBE_STALE)).toBeInTheDocument();
    const refresh = screen.getByRole("button", { name: "Refresh list" });
    await waitFor(() => expect(refresh).toBeEnabled());
    const before = writes().length;
    fireEvent.click(refresh);
    await waitFor(() => expect(screen.queryByText(CARD_MAYBE_STALE)).not.toBeInTheDocument());
    expect(screen.getByText("1 local service allowed.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh list" })).not.toBeInTheDocument();
    // Refreshing only reads.
    expect(writes().length).toBe(before);
  });

  it("Try again reads again after a failed read, and sends nothing", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/agent-network-allowlist": inTurn(down, () => ok(allowList([TCP]))) }));
    render(<AgentNetworkAllowListPanel />);
    expect(await screen.findByText("Seraph can't read the agent network list.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again for Agent network" }));
    expect(await screen.findByText("1 local service allowed.")).toBeInTheDocument();
    expect(writes()).toEqual([]);
  });
});

// --------------------------------------------------------- Background jobs

const job = (job_id: string, extra: Record<string, unknown> = {}) => ({
  job_id, label: job_id.replace(/_/g, " "), enabled: true, scope: "job", approx_calls_per_day: 1, estimate_basis: "one call per day", last_skip: null, ...extra,
});
const blockedJob = job("daily_briefing", { blocked: true, last_skip: { status: "blocked", reason: "cordis_host_unavailable", at: "2026-10-16T08:00:00+00:00", recovery: "Start the Cordis runtime." } });
const jobsPayload = (jobs: unknown[], extra: Record<string, unknown> = {}) => ({ scheduler_enabled: true, error_code: null, jobs, ...extra });
const background = (value: unknown) => normalizeBackgroundInference(value);

describe("Background jobs card", () => {
  it.each([
    [null, false, "checking", "Checking background jobs…", "off"],
    [null, true, "unreadable", "Seraph can't read the background jobs.", "bad"],
    [background(jobsPayload([job("a")], { error_code: "background_inference_settings_unreadable" })), false, "choices-unreadable", "Your saved choices can't be read, so every job is paused.", "warn"],
    [background(jobsPayload([job("a")], { scheduler_enabled: false })), false, "scheduler-off", "The scheduler is off, so no background job runs.", "off"],
    [background(jobsPayload([])), false, "none", "No background jobs.", "off"],
    [background(jobsPayload([blockedJob, job("strategist_tick")])), false, "blocked", "1 job is blocked.", "warn"],
    [background(jobsPayload([job("a"), job("b")])), false, "on", "All 2 jobs are on.", "good"],
    [background(jobsPayload([job("a"), job("b", { enabled: false })])), false, "on", "1 of 2 jobs are on.", "good"],
    [background(jobsPayload([job("a", { enabled: false })])), false, "off", "The job is off.", "off"],
  ])("%#: picks the first state that applies", (value, failed, kind, status, tone) => {
    const card = backgroundJobsCard(value, failed as boolean);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("keeps the last jobs when a later read fails, and marks a switch that did not go through", () => {
    expect(backgroundJobsCard(background(jobsPayload([job("a")])), true)).toMatchObject({ status: "The job is on.", tone: "warn", detail: CARD_LAST_SEEN, retry: true });
    expect(backgroundJobsCard(background(jobsPayload([job("a")])), false, true)).toMatchObject({ tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("keeps one switch per job on top; Review opens Details on the block reason", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/background-inference": jobsPayload([blockedJob, job("strategist_tick")]) }));
    const view = render(<BackgroundInferencePanel />);
    const details = await revealsOnto(view, "1 job is blocked.", "Review Background jobs", () => screen.getByText(/blocked: cordis host unavailable/));
    expect(details.contains(screen.getByLabelText("Background inference: daily briefing"))).toBe(false);
    expect(details).toContainElement(screen.getByText(/fix: Start the Cordis runtime\./));
    // The job's name is on top once; under Details it reads "<name>: details", not the bare name again.
    expect(details.contains(screen.getByText("daily briefing"))).toBe(false);
    expect(details).toContainElement(screen.getByText("daily briefing: details"));
  });

  it("Review opens Details on the confirm tick when the saved choices can't be read", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/background-inference": jobsPayload([job("a")], { error_code: "background_inference_settings_unreadable" }) }));
    const view = render(<BackgroundInferencePanel />);
    await revealsOnto(view, "Your saved choices can't be read, so every job is paused.", "Review Background jobs", () => screen.getByLabelText("Confirm replacing unreadable background toggles"));
  });

  it("Try again reads again after a failed read, and sends nothing", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/background-inference": inTurn(down, () => ok(jobsPayload([job("a")]))) }));
    render(<BackgroundInferencePanel />);
    expect(await screen.findByText("Seraph can't read the background jobs.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again for Background jobs" }));
    expect(await screen.findByText("The job is on.")).toBeInTheDocument();
    expect(writes()).toEqual([]);
  });
});

// --------------------------------------------- Screenshot folder and Reports

function storage(folder: Record<string, unknown>, reports: Record<string, unknown> = {}, email: Record<string, unknown> = {}): ArtifactStorageSettings {
  const base = settingsFromScreenAnalysis({ enabled: true, provider: "openrouter", model: "m" } as never);
  return {
    ...base,
    screenshot_folder: {
      ...base.screenshot_folder!, path: "/Users/test/Pictures/Screenshots", path_source: "settings", status: "ready",
      exists: true, readable: true, image_count: 15, auto_ingest_enabled: true,
      analysis: { ...base.screenshot_folder!.analysis!, remaining_to_analyze: 3, folder_remaining_to_analyze: 3 }, ...folder,
    },
    reports: { ...base.reports, enabled: true, hour: 21, exists: true, writable: true, creation_error: null, ...reports },
    email: { ...base.email, enabled: false, ...email },
  } as ArtifactStorageSettings;
}
const folderRead = (folder: ArtifactStorageSettings["screenshot_folder"] | null, extra: Record<string, unknown> = {}) => ({
  folder: folder ?? null, loaded: Boolean(folder), source: "full" as const, readFailed: false, saveFailed: false, lockedByEnv: false, ...extra,
});

describe("Screenshot folder card", () => {
  it.each([
    [folderRead(null, { source: "fallback" }), "checking", "Checking the screenshot folder…", "off"],
    [folderRead(null, { source: "fallback", readFailed: true }), "unreadable", "Seraph can't read the screenshot folder settings.", "bad"],
    [folderRead(null, { source: "screen" }), "partial", "Seraph can't read the folder details right now.", "warn"],
    [folderRead(storage({ path: null }).screenshot_folder), "no-folder", "No folder chosen.", "off"],
    [folderRead(storage({ exists: false }).screenshot_folder), "folder-unreadable", "Seraph can't read this folder.", "warn"],
    [folderRead(storage({ auto_ingest_enabled: false }).screenshot_folder), "scan-off", "Automatic scanning is off. 15 images, 3 waiting for analysis.", "off"],
    [folderRead(storage({}).screenshot_folder), "on", "On. 15 images, 3 waiting for analysis.", "good"],
  ])("%#: picks the first state that applies", (read, kind, status, tone) => {
    const card = screenshotFolderCard(read as never);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("shows the folder path second, offers Choose folder only without a usable folder, never when the path is locked", () => {
    expect(screenshotFolderCard(folderRead(storage({}).screenshot_folder) as never)).toMatchObject({ detail: "/Users/test/Pictures/Screenshots" });
    expect(screenshotFolderCard(folderRead(storage({}).screenshot_folder) as never).action).toBeUndefined();
    expect(screenshotFolderCard(folderRead(storage({ path: null }).screenshot_folder) as never)).toMatchObject({ action: "Choose folder", reveal: "screenshot-folder-choose" });
    expect(screenshotFolderCard(folderRead(storage({ path: null }).screenshot_folder, { lockedByEnv: true }) as never).action).toBeUndefined();
  });

  it("keeps the last folder line when a later read fails, and marks a failed save", () => {
    expect(screenshotFolderCard(folderRead(storage({}).screenshot_folder, { readFailed: true }) as never))
      .toMatchObject({ status: "On. 15 images, 3 waiting for analysis.", tone: "warn", detail: CARD_LAST_SEEN, retry: true });
    expect(screenshotFolderCard(folderRead(storage({}).screenshot_folder, { saveFailed: true }) as never))
      .toMatchObject({ tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("Choose folder opens Details on the folder picker, and sends nothing", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/artifact-storage": storage({ path: null, path_source: "default", status: "not_configured" }) }));
    const view = render(<ArtifactStorageScope>{(value) => <ScreenshotFolderPanel storage={value} />}</ArtifactStorageScope>);
    const details = await revealsOnto(view, "No folder chosen.", "Choose folder", () => screen.getByRole("button", { name: "Choose" }));
    expect(details).toContainElement(screen.getByRole("textbox", { name: "Screenshot folder" }));
    expect(details).toContainElement(screen.getByRole("button", { name: "Scan folder" }));
  });

  it("holds Choose and Save while only the last folder seen is shown", async () => {
    let fullReads = 0;
    let up = false;
    vi.stubGlobal("fetch", vi.fn((input: unknown, init?: RequestInit) => {
      const url = String(input);
      if ((init?.method ?? "GET") !== "GET") return Promise.resolve(ok({ scanned: 0 }));
      if (url.endsWith("/api/settings/artifact-storage") && (fullReads++ === 0 || up)) return Promise.resolve(ok(storage({})));
      return Promise.reject(new Error("offline"));
    }));
    render(<ArtifactStorageScope>{(value) => <ScreenshotFolderPanel storage={value} />}</ArtifactStorageScope>);
    expect(await screen.findByText("On. 15 images, 3 waiting for analysis.")).toBeInTheDocument();
    const choose = screen.getByRole("button", { name: "Choose" });
    await waitFor(() => expect(choose).toBeEnabled());
    expect(screen.queryByText(SCREENSHOT_FOLDER_STALE_HINT)).not.toBeInTheDocument();
    // A scan reads the settings again; that read fails, so the card shows the last folder seen.
    const scan = screen.getByRole("button", { name: "Scan folder" });
    await waitFor(() => expect(scan).toBeEnabled());
    fireEvent.click(scan);
    expect(await screen.findByText(CARD_LAST_SEEN)).toBeInTheDocument();
    expect(choose).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByText(SCREENSHOT_FOLDER_STALE_HINT)).toBeInTheDocument();
    // Once a full read answers again, Choose comes back and the hint goes away.
    up = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Screenshot folder" }));
    await waitFor(() => expect(choose).toBeEnabled());
    expect(screen.queryByText(SCREENSHOT_FOLDER_STALE_HINT)).not.toBeInTheDocument();
    expect(screen.queryByText(CARD_LAST_SEEN)).not.toBeInTheDocument();
  });

  it("Try again reads again after a failed read, and sends nothing", async () => {
    let up = false;
    vi.stubGlobal("fetch", vi.fn((input: unknown) => up && String(input).endsWith("/api/settings/artifact-storage")
      ? Promise.resolve(ok(storage({})))
      : Promise.reject(new Error("offline"))));
    render(<ArtifactStorageScope>{(value) => <ScreenshotFolderPanel storage={value} />}</ArtifactStorageScope>);
    expect(await screen.findByText("Seraph can't read the screenshot folder settings.")).toBeInTheDocument();
    up = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Screenshot folder" }));
    expect(await screen.findByText("On. 15 images, 3 waiting for analysis.")).toBeInTheDocument();
    expect(screen.getAllByText("/Users/test/Pictures/Screenshots").length).toBeGreaterThan(0);
    expect(writes()).toEqual([]);
  });
});

describe("Reports card", () => {
  it.each([
    [storage({}), "fallback", false, "checking", "Checking reports…", "off"],
    [storage({}), "fallback", true, "unreadable", "Seraph can't read the report settings.", "bad"],
    [storage({}), "screen", false, "unreadable", "Seraph can't read the report settings.", "bad"],
    [storage({}, { enabled: false }), "full", false, "off", "Off.", "off"],
    [storage({}, { writable: false }), "full", false, "folder-problem", "On, but Seraph can't save reports to their folder.", "warn"],
    [storage({}), "full", false, "on", "On. Every day at 21:00.", "good"],
  ])("%#: picks the first state that applies", (value, source, failed, kind, status, tone) => {
    const card = reportsCard(value, source as never, failed as boolean);
    expect(card).toMatchObject({ kind, status, tone });
    checkWording(card);
  });

  it("says where reports go, has no button when nothing needs doing, and marks failures", () => {
    expect(reportsCard(storage({}), "full", false)).toMatchObject({ detail: "Reports stay in Seraph. Email is off." });
    expect(reportsCard(storage({}), "full", false).action).toBeUndefined();
    expect(reportsCard(storage({}, {}, { enabled: true, smtp_configured: true, sender_configured: true, allowlist_configured: true }), "full", false).detail)
      .toBe("They are also sent by email.");
    expect(reportsCard(storage({}, {}, { enabled: true }), "full", false).detail).toBe("Email is on but not fully set up.");
    expect(reportsCard(storage({}), "full", true)).toMatchObject({ tone: "warn", detail: CARD_LAST_SEEN, retry: true });
    expect(reportsCard(storage({}), "full", false, true)).toMatchObject({ tone: "warn", detail: CARD_MAYBE_STALE });
  });

  it("keeps Preview, Send and Test under Details", async () => {
    vi.stubGlobal("fetch", routes({ "/api/settings/artifact-storage": storage({}) }));
    const view = render(<ArtifactStorageScope>{(value) => <ReportDeliveryPanel storage={value} />}</ArtifactStorageScope>);
    expect(await screen.findByText("On. Every day at 21:00.")).toBeInTheDocument();
    const details = view.container.querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    for (const name of ["Preview", "Send", "Test"]) expect(details).toContainElement(screen.getByRole("button", { name }));
  });

  it("Try again reads again after a failed read, and sends nothing", async () => {
    let up = false;
    vi.stubGlobal("fetch", vi.fn((input: unknown) => up && String(input).endsWith("/api/settings/artifact-storage")
      ? Promise.resolve(ok(storage({})))
      : Promise.reject(new Error("offline"))));
    render(<ArtifactStorageScope>{(value) => <ReportDeliveryPanel storage={value} />}</ArtifactStorageScope>);
    expect(await screen.findByText("Seraph can't read the report settings.")).toBeInTheDocument();
    up = true;
    fireEvent.click(screen.getByRole("button", { name: "Try again for Reports" }));
    expect(await screen.findByText("On. Every day at 21:00.")).toBeInTheDocument();
    expect(writes()).toEqual([]);
  });
});

describe("Screenshot folder and Reports after a partial read", () => {
  it("keep the last full settings, in amber, when a later read reaches only the screen-analysis fallback", async () => {
    let full = true;
    vi.stubGlobal("fetch", vi.fn((input: unknown) => {
      const url = String(input);
      if (url.endsWith("/api/settings/artifact-storage")) return full ? Promise.resolve(ok(storage({}))) : Promise.reject(new Error("offline"));
      if (url.endsWith("/api/settings/screen-analysis")) return Promise.resolve(ok({ enabled: true, provider: "openrouter", model: "m" }));
      return Promise.resolve(new Response("{}", { status: 404 }));
    }));
    const latest: { current: ArtifactStorageState | null } = { current: null };
    render(
      <ArtifactStorageScope>{(value) => {
        latest.current = value;
        return <><ScreenshotFolderPanel storage={value} /><ReportDeliveryPanel storage={value} /></>;
      }}</ArtifactStorageScope>,
    );
    expect(await screen.findByText("On. 15 images, 3 waiting for analysis.")).toBeInTheDocument();
    expect(screen.getByText("On. Every day at 21:00.")).toBeInTheDocument();
    full = false;
    await act(async () => { await latest.current!.fetchSettings(); });
    // Both cards keep the last state seen, in amber, with Try again.
    expect(screen.getAllByText(CARD_LAST_SEEN)).toHaveLength(2);
    expect(screen.getByText("On. 15 images, 3 waiting for analysis.")).toBeInTheDocument();
    expect(screen.getAllByText("/Users/test/Pictures/Screenshots").length).toBeGreaterThan(0);
    expect(screen.getByText("On. Every day at 21:00.")).toBeInTheDocument();
    expect(screen.queryByText("Seraph can't read the report settings.")).not.toBeInTheDocument();
    expect(screen.queryByText("Seraph can't read the folder details right now.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again for Screenshot folder" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again for Reports" })).toBeInTheDocument();
  });

  it("toggles delete_after_analysis via PUT /api/settings/screen-analysis", async () => {
    const fetchMock = routes({ "/api/settings/artifact-storage": storage({ delete_after_analysis: true }) });
    vi.stubGlobal("fetch", fetchMock);
    render(<ArtifactStorageScope>{(value) => <ScreenshotFolderPanel storage={value} />}</ArtifactStorageScope>);
    const toggle = await screen.findByRole("button", { name: "Remove screenshots after analysis" });
    expect(toggle).toHaveTextContent("On");
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    await waitFor(() => {
      const putCall = fetchMock.mock.calls.find(([url, init]) =>
        String(url).endsWith("/api/settings/screen-analysis") && (init as RequestInit | undefined)?.method === "PUT");
      expect(putCall).toBeTruthy();
      expect(JSON.parse(String((putCall![1] as RequestInit).body))).toEqual({ delete_after_analysis: false });
    });
  });
});

// --------------------------------------------------------------- Deep links

describe("Deep links into Automation cards", () => {
  const panels: Array<[string, () => ReactNode]> = [
    ["Workflows", () => <WorkflowPanel />],
    ["Goal watches", () => <SourceWatchPanel />],
    ["Repo sandbox", () => <RepoSandboxPanel />],
    ["Agent network", () => <AgentNetworkAllowListPanel />],
    ["Background jobs", () => <BackgroundInferencePanel />],
    ["Screenshot folder", () => <ArtifactStorageScope>{(value) => <ScreenshotFolderPanel storage={value} />}</ArtifactStorageScope>],
    ["Reports", () => <ArtifactStorageScope>{(value) => <ReportDeliveryPanel storage={value} />}</ArtifactStorageScope>],
  ];

  it.each(panels)("a deep link to %s opens its Details, and a repeated link opens it again", async (label, panel) => {
    vi.stubGlobal("fetch", routes({}));
    const view = render(<SettingsDeepLinkContext.Provider value={null}>{panel()}</SettingsDeepLinkContext.Provider>);
    const summary = await screen.findByLabelText(`${label} details`);
    const details = summary.closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    view.rerender(<SettingsDeepLinkContext.Provider value={1}>{panel()}</SettingsDeepLinkContext.Provider>);
    expect(details.open).toBe(true);
    fireEvent.click(summary);
    expect(details.open).toBe(false);
    view.rerender(<SettingsDeepLinkContext.Provider value={2}>{panel()}</SettingsDeepLinkContext.Provider>);
    expect(details.open).toBe(true);
    expect(writes()).toEqual([]);
  });
});
