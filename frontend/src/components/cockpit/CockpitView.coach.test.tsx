// Coach inside the cockpit (#1474, #1475): the section, its nav entry, the ⌘K
// palette and the coach-off boundary, through the real coach client against a
// fake fetch. Elements are found by role and text only.
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { CockpitView } from "./CockpitView";
import { homeFixture } from "../../lib/homeContinuation.fixture";
import { useChatStore } from "../../stores/chatStore";
import { useCoachDockStore } from "../../stores/coachDockStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import { usePanelLayoutStore } from "../../stores/panelLayoutStore";
import { useQuestStore } from "../../stores/questStore";
import { getDefaultPaneVisibility } from "./layouts";

const context = vi.hoisted(() => ({ session: { authenticated: true, principal_id: "operator", session_id: "root", absolute_expires_at: "2099-01-01T00:00:00Z", idle_expires_at: "2099-01-01T00:00:00Z" } }));
vi.mock("../auth/OperatorAuthGate", () => ({ useOptionalOperatorAuth: () => context }));

const record = {
  id: "principle1", title: "Ask for evidence first", confirmed: 1, type: "principle", status: "active",
  data: '{"if_trigger":"a claim sounds certain","then_action":"ask for evidence"}', thread_id: null, due_at: null,
  created_at: 1700000000000, updated_at: 1700000000000,
};
const nearRefusal = { available: false, reason: "coach_near_attestation_required", privacy: "unverified" };
const coachSeam = { seams: [{ domain: "seraph.coach.v1", owner_kind: "cordis", state: "active" }] };

const fetch = vi.fn();
let coachOn = true;

function coachReply(url: URL, method: string): unknown {
  const path = url.pathname.replace(/^.*\/api\/coach/, "");
  if (path === "/conversation/status") return nearRefusal;
  if (path === "/journal/search" && method === "POST") return [record];
  if (path === `/journal/records/${record.id}/version`) return { revision: 2, record };
  if (path === "/journal/records" || path === "/journal/activity" || path === "/journal/threads") return [];
  if (path === "/journal/trash") return { items: [], total: 0, confirmation_digest: "a".repeat(64) };
  return null;
}

const coachRequests = () => fetch.mock.calls.filter(([url]) => String(url).includes("/api/coach"));

beforeEach(() => {
  coachOn = true;
  window.localStorage.clear();
  fetch.mockReset(); vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("WebSocket", class { close() {} send() {} });
  useChatStore.setState({ messages: [], sessionId: "conversation", sessions: [], connectionStatus: "connected", isAgentBusy: false, onboardingCompleted: true });
  useCoachDockStore.getState().reset();
  useQuestStore.setState({ goalTree: [], dashboard: { domains: {}, active_count: 0, completed_count: 0, total_count: 0 }, loading: false });
  usePanelLayoutStore.setState(usePanelLayoutStore.getInitialState(), true);
  useCockpitLayoutStore.setState({ activeSection: "home", activeLayoutId: "default", inspectorVisible: true, paneVisibility: getDefaultPaneVisibility("default"), savedPaneVisibility: { default: getDefaultPaneVisibility("default") } });
  fetch.mockImplementation(async (input: string, init?: RequestInit) => {
    const href = String(input);
    const url = new URL(href, "http://cockpit.test");
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    if (url.pathname.includes("/api/coach")) {
      const body = coachReply(url, init?.method ?? "GET");
      return body === null ? json({ detail: { code: "not_found" } }, 404) : json(body);
    }
    if (url.pathname.endsWith("/api/runtime/status")) {
      return json({ provider: "test", model: "test", model_label: "test", ...(coachOn ? { capability_runtime: coachSeam } : {}) });
    }
    if (href.includes("/api/operator/continuation?")) return json(homeFixture());
    if (href.includes("/api/work-board/tasks?")) return json({ tasks: [], next_after: null, last_event_id: 0 });
    if (href.includes("/api/work-board/events")) return json({ events: [], last_event_id: 0, gap: false });
    if (url.pathname.endsWith("/api/auth/session")) return json(context.session);
    if (url.pathname.endsWith("/api/goals/tree") || url.pathname.endsWith("/api/sessions") || /\/api\/sessions\/[^/]+\/messages/.test(href)) return json([]);
    return json({});
  });
});
afterEach(() => vi.unstubAllGlobals());

async function renderCockpit() {
  await act(async () => { render(<CockpitView onSend={() => {}} />); });
  return screen.getByRole("navigation", { name: "Workspace sections" });
}

async function searchPalette(query: string) {
  await act(async () => { fireEvent.keyDown(window, { key: "k", ctrlKey: true }); });
  const palette = screen.getByRole("region", { name: "Capability palette" });
  await act(async () => { fireEvent.change(within(palette).getByRole("textbox"), { target: { value: query } }); });
  return palette;
}

it("shows the Coach section with the NEAR refusal reason in plain language (#1474, #1475)", async () => {
  const nav = await renderCockpit();
  await waitFor(() => expect(screen.getByRole("button", { name: /Route not reported/ })).toBeVisible());
  const entry = within(nav).getByTestId("cockpit-section-journal");
  await act(async () => { fireEvent.click(entry); });
  const pane = await screen.findByRole("region", { name: "Coach" });
  await act(async () => { fireEvent.click(await within(pane).findByRole("button", { name: "Open Coach in Chat" })); });
  const dock = await screen.findByTestId("cockpit-conversation-dock");
  expect(await within(dock).findByText("The sealed model needs verification before Coach can send messages.")).toBeVisible();
  expect(coachRequests().some(([url]) => String(url).includes("/api/coach/conversation/status"))).toBe(true);
  // The refusal must actually block a message, not just show an idle button: the
  // box is read-only, and with text typed and Enter pressed nothing is sent —
  // Send stays disabled, the text is untouched and no /turns request is made.
  const input = within(dock).getByRole("textbox", { name: "Message Coach" });
  expect(input).toHaveAttribute("readonly");
  fireEvent.change(input, { target: { value: "Help me decide." } });
  expect(input).toHaveValue("Help me decide.");
  await act(async () => { fireEvent.keyDown(input, { key: "Enter" }); });
  expect(within(dock).getByRole("button", { name: "Send message" })).toBeDisabled();
  expect(input).toHaveValue("Help me decide.");
  expect(coachRequests().some(([url]) => String(url).includes("/api/coach/conversation/turns"))).toBe(false);
});

it("lists Coach records in the cockpit's ⌘K search and opens the chosen one in the Coach section (#1475)", async () => {
  const nav = await renderCockpit();
  await waitFor(() => expect(screen.getByRole("button", { name: /Route not reported/ })).toBeVisible());
  expect(within(nav).getByRole("button", { name: "Journal" })).toBeVisible();
  const palette = await searchPalette("evidence");
  expect(await within(palette).findByText("Ask for evidence first")).toBeVisible();
  expect(within(palette).getByText("Coach record")).toBeVisible();
  const search = coachRequests().find(([url]) => String(url).includes("/api/coach/journal/search"));
  expect(search?.[1]).toMatchObject({ method: "POST", body: JSON.stringify({ query: "evidence" }) });
  await act(async () => { fireEvent.click(within(palette).getByRole("button", { name: "Open record" })); });
  expect(screen.queryByRole("region", { name: "Capability palette" })).toBeNull();
  const pane = await screen.findByRole("region", { name: "Coach" });
  expect(await within(pane).findByRole("heading", { name: "Ask for evidence first" })).toBeVisible();
  expect(coachRequests().some(([url]) => String(url).includes(`/api/coach/journal/records/${record.id}/version`))).toBe(true);
});

it("closes the ⌘K palette with Esc (#1475)", async () => {
  await renderCockpit();
  await searchPalette("evidence");
  await act(async () => { fireEvent.keyDown(window, { key: "Escape" }); });
  expect(screen.queryByRole("region", { name: "Capability palette" })).toBeNull();
});

it("with the coach off, has no Coach entry, section or palette rows and makes no Coach request (#1475)", async () => {
  coachOn = false;
  // A Coach section remembered from an earlier session must not come back.
  useCockpitLayoutStore.setState({ activeSection: "coach" });
  const nav = await renderCockpit();
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).includes("/api/runtime/status"))).toBe(true));
  // The absence assertions below only prove Coach is off once the runtime status
  // answer has been applied; before it lands the cockpit has not learned either
  // way, so the test would pass even with the coach on. The status trigger
  // headline flips from "Not reported yet" to the applied receipt's route.
  await waitFor(() => expect(screen.getByRole("button", { name: /Route not reported/ })).toBeVisible());
  await waitFor(() => expect(useCockpitLayoutStore.getState().activeSection).toBe("home"));
  expect(within(nav).getByRole("button", { name: "Today" })).toBeVisible();
  expect(within(nav).getByRole("button", { name: "Journal" })).toBeVisible();
  expect(within(nav).getByRole("button", { name: "Reports" })).toBeVisible();
  expect(within(nav).queryAllByRole("button", { name: /Coach/i })).toEqual([]);
  expect(within(nav).queryAllByRole("menuitem", { name: /Coach/i })).toEqual([]);
  expect(within(nav).queryByText(/Coach/i)).toBeNull();
  await act(async () => { fireEvent.click(within(nav).getByTestId("cockpit-operator-console-toggle")); });
  expect(within(nav).getByRole("button", { name: "Inbox" })).toBeVisible();
  expect(within(nav).queryAllByRole("button", { name: /Coach/i })).toEqual([]);
  expect(within(nav).queryAllByRole("menuitem", { name: /Coach/i })).toEqual([]);
  expect(screen.queryByRole("region", { name: "Coach" })).toBeNull();
  expect(screen.queryByText(/Coach/i)).toBeNull();

  const palette = await searchPalette("evidence");
  expect(within(palette).queryByText("Coach record")).toBeNull();
  expect(within(palette).queryByText("Ask for evidence first")).toBeNull();
  expect(coachRequests()).toEqual([]);
});

it("clears in-memory Coach dock state across unmount and re-login as another operator", async () => {
  let rendered: ReturnType<typeof render> | undefined;
  await act(async () => {
    rendered = render(<CockpitView onSend={() => {}} />);
  });
  await waitFor(() => expect(useCoachDockStore.getState().ownerKey).toBe("operator:root"));

  await act(async () => {
    useCoachDockStore.getState().openCoachThread("thread-op-a");
    useCoachDockStore.getState().setLatestTurn({
      thread_id: "thread-op-a",
      message_id: "msg-a",
      revision: 1,
      mode: "reflect",
      reply: "Private reply for operator A",
      proposal: null,
    });
  });

  // Simulate OperatorAuthGate unmounting CockpitView on logout and remounting with Operator B
  rendered?.unmount();
  context.session = {
    ...context.session,
    principal_id: "operator-b",
    session_id: "root-b",
  };
  try {
    await act(async () => {
      render(<CockpitView onSend={() => {}} />);
    });

    await waitFor(() => expect(useCoachDockStore.getState().ownerKey).toBe("operator-b:root-b"));
    expect(useCoachDockStore.getState().chatMode).toBe("assistant");
    expect(useCoachDockStore.getState().activeThreadId).toBeNull();
    expect(useCoachDockStore.getState().latestTurn).toBeNull();
  } finally {
    context.session = {
      ...context.session,
      principal_id: "operator",
      session_id: "root",
    };
  }
});

it("switches between Coach Journal and Memory Library via Journal subnav and auto-expands persisted operator sections (#1618)", async () => {
  await renderCockpit();
  const journalBtn = await screen.findByTestId("cockpit-section-journal");
  await act(async () => { fireEvent.click(journalBtn); });

  const subnav = await screen.findByTestId("cockpit-journal-subnav");
  const coachTab = within(subnav).getByRole("button", { name: "Coach Journal" });
  const libraryTab = within(subnav).getByRole("button", { name: "Memory Library" });
  expect(coachTab).toHaveAttribute("aria-current", "page");
  expect(libraryTab).not.toHaveAttribute("aria-current");

  await act(async () => { fireEvent.click(libraryTab); });
  expect(useCockpitLayoutStore.getState().activeSection).toBe("library");
  expect(libraryTab).toHaveAttribute("aria-current", "page");

  await act(async () => { fireEvent.click(coachTab); });
  expect(useCockpitLayoutStore.getState().activeSection).toBe("coach");
  expect(coachTab).toHaveAttribute("aria-current", "page");

  useCockpitLayoutStore.setState({ activeSection: "work" });
  await act(async () => { render(<CockpitView onSend={() => {}} />); });
  const toggles = screen.getAllByTestId("cockpit-operator-console-toggle");
  expect(toggles[toggles.length - 1]).toHaveAttribute("aria-expanded", "true");
});
