import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CockpitView } from "./CockpitView";
import { useChatStore } from "../../stores/chatStore";
import { useCockpitLayoutStore } from "../../stores/cockpitLayoutStore";
import { usePanelLayoutStore } from "../../stores/panelLayoutStore";
import { useQuestStore } from "../../stores/questStore";
import { getDefaultPaneVisibility, type CockpitPaneId } from "./layouts";

// Keyboard shortcuts and the windows drawer's outside press (#1529). These run through the
// whole cockpit because the listeners live in hooks CockpitView calls.

function jsonResponse(data: unknown) {
  return { ok: true, status: 200, json: async () => data };
}

class StubWebSocket {
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  close() {
    this.readyState = 3;
  }
  send() {}
}

const pendingApproval = {
  id: "approval-run",
  session_id: "session-2",
  thread_id: "session-2",
  thread_label: "Atlas thread",
  tool_name: "shell_execute",
  risk_level: "high",
  status: "pending",
  summary: "Approve Atlas shell command",
  created_at: "2026-03-18T12:03:00Z",
  owner_principal_id: "operator:test",
  operator_session_id: "session-2",
  approval_conversation_id: "session-2",
  expires_at: "2099-01-01T00:00:00Z",
  approval_scope: { action: "shell_execute", target: { type: "session", reference: "session-2" } },
};

const fetchMock = vi.fn((input: RequestInfo | URL) => {
  const url = String(input);
  if (url.includes("/api/auth/session")) {
    return Promise.resolve(jsonResponse({
      authenticated: true,
      principal_id: "operator:test",
      session_id: "session-2",
      absolute_expires_at: "2099-01-01T00:00:00Z",
      idle_expires_at: "2099-01-01T00:00:00Z",
    }));
  }
  if (url.includes("/api/approvals/approval-run/approve")) return Promise.resolve(jsonResponse({ status: "approved" }));
  if (url.includes("/api/approvals/pending")) return Promise.resolve(jsonResponse([pendingApproval]));
  if (url.includes("/api/sessions") || url.includes("/api/goals/tree") || url.includes("/api/audit/events")) {
    return Promise.resolve(jsonResponse([]));
  }
  if (url.includes("/api/goals/dashboard")) {
    return Promise.resolve(jsonResponse({ domains: {}, active_count: 0, completed_count: 0, total_count: 0 }));
  }
  if (url.includes("/api/settings/tool-policy-mode")) return Promise.resolve(jsonResponse({ mode: "balanced" }));
  if (url.includes("/api/settings/mcp-policy-mode")) return Promise.resolve(jsonResponse({ mode: "approval" }));
  if (url.includes("/api/settings/approval-mode")) return Promise.resolve(jsonResponse({ mode: "high_risk" }));
  return Promise.resolve(jsonResponse({}));
});

function palette() {
  return screen.queryByRole("region", { name: "Capability palette" });
}

function shellHeader(): HTMLElement {
  const header = document.querySelector<HTMLElement>(".cockpit-shell-header");
  expect(header).not.toBeNull();
  return header ?? document.body;
}

async function openWindowsDrawer() {
  await act(async () => { fireEvent.click(within(shellHeader()).getByRole("button", { name: "More actions" })); });
  const moreMenu = screen.getByRole("menu", { name: "More actions" });
  await act(async () => { fireEvent.click(within(moreMenu).getByRole("menuitem", { name: "Workspace windows" })); });
  return screen.getByRole("dialog", { name: "Workspace windows" });
}

async function renderCockpit(windows: readonly CockpitPaneId[]) {
  await act(async () => { render(<CockpitView onSend={() => {}} />); });
  const consoleToggle = screen.getByTestId("cockpit-operator-console-toggle");
  if (consoleToggle.getAttribute("aria-expanded") !== "true") {
    await act(async () => { fireEvent.click(consoleToggle); });
  }
  await act(async () => { fireEvent.click(screen.getByTestId("cockpit-section-work")); });
  const drawer = await openWindowsDrawer();
  await act(async () => { fireEvent.click(within(drawer).getByRole("button", { name: "Show all" })); });
  await act(async () => { fireEvent.click(within(drawer).getByRole("button", { name: "Close windows menu" })); });
  const shown = new Set<CockpitPaneId>(windows);
  const paneVisibility = Object.fromEntries(
    Object.keys(useCockpitLayoutStore.getState().paneVisibility).map((id) => [id, shown.has(id as CockpitPaneId)]),
  ) as Record<CockpitPaneId, boolean>;
  await act(async () => { useCockpitLayoutStore.setState({ paneVisibility }); });
}

describe("CockpitView keyboard shortcuts", () => {
  beforeEach(() => {
    fetchMock.mockClear();
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("WebSocket", StubWebSocket);
    vi.stubGlobal("localStorage", { getItem: vi.fn(() => null), setItem: vi.fn(), removeItem: vi.fn() });
    useChatStore.setState({
      messages: [],
      sessionId: "session-2",
      sessions: [{ id: "session-2", title: "Atlas thread", created_at: "", updated_at: "", last_message: null, last_message_role: null }],
      connectionStatus: "connected",
      isAgentBusy: false,
      ambientState: "idle",
      ambientTooltip: "",
      onboardingCompleted: true,
    });
    useQuestStore.setState({
      goalTree: [],
      dashboard: { domains: {}, active_count: 0, completed_count: 0, total_count: 0 },
      loading: false,
      goalLoop: null,
      goalLoopGoalId: null,
      goalLoopLoading: false,
      goalLoopError: null,
      goalLoopAction: null,
    });
    useCockpitLayoutStore.setState({
      activeSection: "work",
      activeLayoutId: "default",
      inspectorVisible: true,
      paneVisibility: getDefaultPaneVisibility("default"),
      savedPaneVisibility: { default: getDefaultPaneVisibility("default") },
    });
    usePanelLayoutStore.setState(usePanelLayoutStore.getInitialState(), true);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("opens the palette with Ctrl+K and Cmd+K, and Escape closes it", async () => {
    await renderCockpit(["inspector_pane"]);
    expect(palette()).toBeNull();

    await act(async () => { fireEvent.keyDown(window, { key: "k", ctrlKey: true }); });
    expect(palette()).toBeInTheDocument();

    await act(async () => { fireEvent.keyDown(window, { key: "Escape" }); });
    expect(palette()).toBeNull();

    await act(async () => { fireEvent.keyDown(window, { key: "k", metaKey: true }); });
    expect(palette()).toBeInTheDocument();

    await act(async () => { fireEvent.keyDown(window, { key: "Escape" }); });
    expect(palette()).toBeNull();
  });

  it("opens the palette with Shift+K", async () => {
    await renderCockpit(["inspector_pane"]);
    expect(palette()).toBeNull();

    await act(async () => { fireEvent.keyDown(window, { key: "K", shiftKey: true }); });
    expect(palette()).toBeInTheDocument();
  });

  it("inspects the primary approval with Shift+I and approves it with Shift+A", async () => {
    await renderCockpit(["operator_surface_pane", "inspector_pane", "approvals_pane"]);
    await screen.findAllByText("Approve Atlas shell command");

    await act(async () => { fireEvent.keyDown(window, { key: "I", shiftKey: true }); });
    await waitFor(() => expect(screen.getByText("approval-run")).toBeInTheDocument());

    await act(async () => { fireEvent.keyDown(window, { key: "A", shiftKey: true }); });
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        expect.stringContaining("/api/approvals/approval-run/approve"),
        expect.objectContaining({ method: "POST" }),
      ),
    );
  });

  it("closes the windows drawer on a press outside it, and keeps it open on a press inside", async () => {
    await renderCockpit(["inspector_pane"]);
    const drawer = await openWindowsDrawer();

    await act(async () => { fireEvent.pointerDown(drawer); });
    expect(screen.getByRole("dialog", { name: "Workspace windows" })).toBeInTheDocument();

    await act(async () => { fireEvent.pointerDown(document.body); });
    expect(screen.queryByRole("dialog", { name: "Workspace windows" })).toBeNull();
  });
});
