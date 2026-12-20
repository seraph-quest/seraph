import { act, fireEvent, render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SettingsPanel } from "./SettingsPanel";
import {
  openSettingsSection,
  resolveSettingsSection,
  settingsAnchorId,
  settingsSectionFrom,
  SETTINGS_MODEL_CARD_ID,
  SETTINGS_TABS,
  type SettingsSectionId,
  type SettingsTabId,
} from "../lib/settingsNavigation";
import { useChatStore } from "../stores/chatStore";
import { SERAPH_RELEASE_VERSION } from "../config/release";

// #1280 PR 2: the 17 old tabs become 6. Every panel is a stub here; the test
// checks where each one lands, not what it renders.
// No operator by default; the General tab test signs one in.
const operator = vi.hoisted(() => ({ value: null as null | {
  session: { principal_id: string; session_id: string; idle_expires_at: string; absolute_expires_at: string };
  refreshSession: () => Promise<boolean>;
  logout: () => Promise<void>;
} }));
vi.mock("./auth/OperatorAuthGate", () => ({ useOptionalOperatorAuth: () => operator.value }));
// A stub keeps the children a card holds under its Details (#1280 PR 4).
const { stub } = vi.hoisted(() => ({
  stub: (name: string) => ({ children }: { children?: unknown }) => <div data-testid={`panel-${name}`}>{children as never}</div>,
}));
vi.mock("./settings/ModelTab", () => ({ ModelTab: stub("model-tab") }));
vi.mock("./settings/ScreenshotFolderPanel", () => ({ ScreenshotFolderPanel: stub("screenshot-folder") }));
vi.mock("./settings/ReportDeliveryPanel", () => ({ ReportDeliveryPanel: stub("reports") }));
// The Diagnostics tab is real (its folds are under test); what each fold holds is a stub.
vi.mock("./settings/CordisRuntimePanel", () => ({ CordisRuntimePanel: stub("runtime-host") }));
vi.mock("./settings/ModelRoutesPanel", () => ({ ModelRoutesPanel: stub("model-routes") }));
vi.mock("./settings/NearTeePanel", () => ({ NearTeePanel: stub("near-slots") }));
vi.mock("./settings/NearTextPanel", () => ({ NearTextPanel: stub("near-text") }));
vi.mock("./settings/InferenceAccountingPanel", () => ({ InferenceAccountingPanel: stub("cost-ledger") }));
vi.mock("./settings/CapabilityChecksPanel", () => ({ CapabilityChecksPanel: stub("capability-checks") }));
vi.mock("./settings/InterruptionModeToggle", () => ({ InterruptionModeToggle: stub("interruption") }));
vi.mock("./settings/ToolPolicyModeToggle", () => ({ ToolPolicyModeToggle: stub("tool-policy") }));
vi.mock("./settings/McpPolicyModeToggle", () => ({ McpPolicyModeToggle: stub("mcp-policy") }));
vi.mock("./settings/ApprovalModeToggle", () => ({ ApprovalModeToggle: stub("approval") }));
vi.mock("./settings/TelegramPairingPanel", () => ({ TelegramPairingPanel: stub("telegram") }));
vi.mock("./settings/CalendarConnectionPanel", () => ({ CalendarConnectionPanel: stub("calendar") }));
vi.mock("./settings/CalendarRescheduleProfiles", () => ({ CalendarRescheduleProfiles: stub("calendar-reschedule") }));
vi.mock("./settings/MailConnectionPanel", () => ({ MailConnectionPanel: stub("mail") }));
vi.mock("./settings/GitHubConnectionPanel", () => ({ GitHubConnectionPanel: stub("github") }));
vi.mock("./settings/GitHubActivityPanel", () => ({ GitHubActivityPanel: stub("github-activity") }));
vi.mock("./settings/ForgejoTitlePanel", () => ({ ForgejoTitlePanel: stub("forgejo") }));
vi.mock("./settings/MoltbookConnectionPanel", () => ({ MoltbookConnectionPanel: stub("moltbook") }));
// Desktop keeps a real card shell, so a deep link can be seen opening its Details.
vi.mock("./settings/DaemonStatus", async () => {
  const { AccountCard, useCardDetails } = await import("./settings/settingsLayout");
  return {
    DaemonStatus: ({ children }: { children?: unknown }) => {
      const details = useCardDetails();
      return <div data-testid="panel-native"><AccountCard label="Desktop" status="Stub." tone="off" details={details}>{children as never}</AccountCard></div>;
    },
  };
});
vi.mock("./settings/SelectedContextPairing", () => ({ SelectedContextPairing: stub("selected-context") }));
vi.mock("./settings/MemorySettingsPanel", () => ({ MemorySettingsPanel: stub("memory-settings") }));
vi.mock("./settings/WorkflowPanel", () => ({ WorkflowPanel: stub("workflows") }));
vi.mock("./settings/SourceWatchPanel", () => ({ SourceWatchPanel: stub("guardian") }));
vi.mock("./settings/RepoSandboxPanel", () => ({ RepoSandboxPanel: stub("repo-sandbox") }));
vi.mock("./settings/AgentNetworkAllowListPanel", () => ({ AgentNetworkAllowListPanel: stub("agent-network") }));
vi.mock("./settings/BackgroundInferencePanel", () => ({ BackgroundInferencePanel: stub("background-jobs") }));
vi.mock("./settings/AuditLogPanel", () => ({ AuditLogPanel: stub("audit") }));

/**
 * Every id the old 17-tab layout accepted, plus "model" from PR 1 and
 * "background-jobs". The last column names a stub panel, or "text:" for real
 * content the Extensions tab renders from the (empty) API responses.
 */
const OLD_SECTIONS: ReadonlyArray<[SettingsSectionId, SettingsTabId, string | null, string]> = [
  ["model", "model", null, "panel-model-tab"],
  ["artifacts", "model", null, "panel-model-tab"],
  ["general", "general", "general", "panel-interruption"],
  ["policies", "general", "policies", "panel-tool-policy"],
  ["telegram", "accounts", "telegram", "panel-telegram"],
  ["calendar", "accounts", "calendar", "panel-calendar"],
  ["mail", "accounts", "mail", "panel-mail"],
  ["github", "accounts", "github", "panel-github"],
  ["forgejo", "accounts", "forgejo", "panel-forgejo"],
  ["moltbook", "accounts", "moltbook", "panel-moltbook"],
  ["native", "accounts", "native", "panel-native"],
  ["workflows", "automation", "workflows", "panel-workflows"],
  ["guardian", "automation", "guardian", "panel-guardian"],
  ["repo-sandbox", "automation", "repo-sandbox", "panel-repo-sandbox"],
  ["background-jobs", "automation", "background-jobs", "panel-background-jobs"],
  ["skills", "extensions", "skills", "text:No skills yet."],
  ["discover", "extensions", "discover", "text:Nothing to add right now."],
  ["mcp", "extensions", "mcp", "text:No MCP servers yet."],
  ["audit", "diagnostics", "audit", "panel-audit"],
];

/** Ids added in #1280 PR 3 for the pieces of the old "Advanced and diagnostics" fold. */
const MOVED_SECTIONS: ReadonlyArray<[SettingsSectionId, SettingsTabId, string, string]> = [
  ["screenshot-folder", "automation", "screenshot-folder", "panel-screenshot-folder"],
  ["reports", "automation", "reports", "panel-reports"],
  ["agent-network", "automation", "agent-network", "panel-agent-network"],
  ["runtime-host", "diagnostics", "runtime-host", "panel-runtime-host"],
  ["model-routes", "diagnostics", "model-routes", "panel-model-routes"],
  ["near-slots", "diagnostics", "near-slots", "panel-near-slots"],
  ["near-text", "diagnostics", "near-text", "panel-near-text"],
  ["cost-ledger", "diagnostics", "cost-ledger", "panel-cost-ledger"],
  ["capability-checks", "diagnostics", "capability-checks", "panel-capability-checks"],
];

const DIAGNOSTICS_FOLDS = ["runtime-host", "model-routes", "near-slots", "near-text", "cost-ledger", "capability-checks", "audit"];

const scrollIntoView = vi.fn();
const original = Element.prototype.scrollIntoView;

beforeEach(() => {
  window.localStorage.clear();
  useChatStore.setState({ settingsPanelOpen: false });
  scrollIntoView.mockReset();
  Element.prototype.scrollIntoView = scrollIntoView;
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));
});
afterEach(() => {
  window.localStorage.clear();
  Element.prototype.scrollIntoView = original;
  vi.unstubAllGlobals();
  operator.value = null;
});

function tabLabel(tab: SettingsTabId): string {
  return SETTINGS_TABS.find((entry) => entry.id === tab)!.label;
}

function tabBar(): HTMLElement {
  return screen.getByRole("button", { name: "Model" }).parentElement as HTMLElement;
}

describe("Settings tabs (#1280 PR 2)", () => {
  it("shows four everyday tabs by default and reveals Extensions and Diagnostics with Show advanced", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    const simpleTabs = within(tabBar()).getAllByRole("button").map((button) => button.textContent);
    expect(simpleTabs).toEqual(["Model", "General", "Accounts", "Automation"]);
    expect(screen.getByRole("button", { name: "Model" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("panel-model-tab")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
    const allTabs = within(tabBar()).getAllByRole("button").map((button) => button.textContent);
    expect(allTabs).toEqual(["Model", "General", "Accounts", "Automation", "Extensions", "Diagnostics"]);
    expect(window.localStorage.getItem("seraph.settings.advanced")).toBe("1");
  });

  it("folds geek sections by default and surfaces Coach/Desktop/Screenshots/Reports first", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);

    fireEvent.click(screen.getByRole("button", { name: "General" }));
    expect((screen.getByTestId("settings-advanced-permissions") as HTMLDetailsElement).open).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
    const otherAccounts = screen.getByTestId("settings-other-accounts") as HTMLDetailsElement;
    expect(otherAccounts.open).toBe(false);
    const desktopAnchor = document.getElementById(settingsAnchorId("native"))!;
    expect(desktopAnchor.compareDocumentPosition(otherAccounts) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Automation" }));
    const advAutomation = screen.getByTestId("settings-advanced-automation") as HTMLDetailsElement;
    expect(advAutomation.open).toBe(false);
    const screenshotsAnchor = document.getElementById(settingsAnchorId("screenshot-folder"))!;
    const reportsAnchor = document.getElementById(settingsAnchorId("reports"))!;
    expect(screenshotsAnchor.compareDocumentPosition(advAutomation) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(reportsAnchor.compareDocumentPosition(advAutomation) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("opens folded sections on deep links and re-opens after manual collapse on repeat deep links", () => {
    render(<SettingsPanel />);
    act(() => openSettingsSection("policies"));
    expect((screen.getByTestId("settings-advanced-permissions") as HTMLDetailsElement).open).toBe(true);

    act(() => openSettingsSection("workflows"));
    expect((screen.getByTestId("settings-advanced-automation") as HTMLDetailsElement).open).toBe(true);

    act(() => openSettingsSection("mail"));
    const otherAccounts = screen.getByTestId("settings-other-accounts") as HTMLDetailsElement;
    expect(otherAccounts.open).toBe(true);

    fireEvent.click(otherAccounts.querySelector("summary")!);
    expect(otherAccounts.open).toBe(false);

    act(() => openSettingsSection("github"));
    expect(screen.getByTestId("panel-github")).toBeInTheDocument();
    expect((screen.getByTestId("settings-other-accounts") as HTMLDetailsElement).open).toBe(false);

    act(() => openSettingsSection("mail"));
    expect((screen.getByTestId("settings-other-accounts") as HTMLDetailsElement).open).toBe(true);
  });

  it("uses Accounts, not Connections, because the cockpit already has a Connections page", () => {
    expect(SETTINGS_TABS.map((tab) => tab.label)).not.toContain("Connections");
  });

  it.each([
    ["General", ["panel-interruption", "panel-memory-settings", "panel-tool-policy", "panel-mcp-policy", "panel-approval"]],
    ["Accounts", ["panel-telegram", "panel-calendar", "panel-calendar-reschedule", "panel-mail", "panel-github", "panel-github-activity", "panel-forgejo", "panel-moltbook", "panel-native", "panel-selected-context"]],
    ["Automation", ["panel-workflows", "panel-guardian", "panel-repo-sandbox", "panel-agent-network", "panel-screenshot-folder", "panel-background-jobs", "panel-reports"]],
    ["Extensions", ["settings-section-skills", "settings-section-discover", "settings-section-mcp"]],
    ["Diagnostics", DIAGNOSTICS_FOLDS.map((fold) => settingsAnchorId(fold))],
  ])("%s holds every panel it absorbs", (label, panels) => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
    fireEvent.click(screen.getByRole("button", { name: label }));
    for (const panel of panels) {
      expect(document.querySelector(`[data-testid="${panel}"], #${panel}`)).not.toBeNull();
    }
    expect(screen.queryByTestId("panel-model-tab")).not.toBeInTheDocument();
  });

  it("reads artifact storage once for the screenshot folder and reports on Automation", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Automation" }));
    const urls = vi.mocked(fetch).mock.calls.map(([input]) => String(input));
    expect(urls.filter((url) => url.includes("/api/settings/artifact-storage"))).toHaveLength(1);
  });

  it("opens Diagnostics with every fold closed and nothing inside mounted", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
    fireEvent.click(screen.getByRole("button", { name: "Diagnostics" }));
    for (const fold of DIAGNOSTICS_FOLDS) {
      const element = document.getElementById(settingsAnchorId(fold))!;
      expect(element.tagName).toBe("DETAILS");
      expect(element).not.toHaveAttribute("open");
      expect(within(element).queryByTestId(`panel-${fold}`)).not.toBeInTheDocument();
    }
    // The audit log fetches only once its fold is opened.
    const audit = document.getElementById(settingsAnchorId("audit"))!;
    fireEvent.click(audit.querySelector("summary")!);
    expect(audit).toHaveAttribute("open");
    expect(within(audit).getByTestId("panel-audit")).toBeInTheDocument();
    fireEvent.click(audit.querySelector("summary")!);
    expect(audit).not.toHaveAttribute("open");
  });

  it.each(MOVED_SECTIONS)("new id %s opens %s and its fold or panel", (section, tab, anchor, marker) => {
    expect(resolveSettingsSection(section)).toEqual({ tab, anchor });
    expect(settingsSectionFrom(section)).toBe(section);
    render(<SettingsPanel />);
    act(() => openSettingsSection(section));
    expect(screen.getByRole("button", { name: tabLabel(tab) })).toHaveAttribute("aria-pressed", "true");
    const target = document.getElementById(settingsAnchorId(anchor))!;
    expect(within(target).getByTestId(marker)).toBeInTheDocument();
    if (tab === "diagnostics") expect(target).toHaveAttribute("open");
    expect(scrollIntoView.mock.contexts[0]).toBe(target);
  });

  it("does not mount background jobs on the Model tab any more", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    expect(screen.queryByTestId("panel-background-jobs")).not.toBeInTheDocument();
  });

  it.each(OLD_SECTIONS)("old id %s opens %s and brings its panel into view", async (section, tab, anchor, marker) => {
    expect(resolveSettingsSection(section)).toEqual(anchor ? { tab, anchor } : { tab });
    expect(settingsSectionFrom(section)).toBe(section);
    render(<SettingsPanel />);
    act(() => openSettingsSection(section));
    expect(useChatStore.getState().settingsPanelOpen).toBe(true);
    expect(screen.getByRole("button", { name: tabLabel(tab) })).toHaveAttribute("aria-pressed", "true");
    if (anchor) {
      const target = document.getElementById(settingsAnchorId(anchor));
      expect(target).not.toBeNull();
      if (marker.startsWith("text:")) expect(await within(target!).findByText(marker.slice(5))).toBeInTheDocument();
      else expect(within(target!).getByTestId(marker)).toBeInTheDocument();
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      expect(scrollIntoView.mock.contexts[0]).toBe(target);
    } else {
      expect(screen.getByTestId(marker)).toBeInTheDocument();
    }
  });

  it("deep-links into an already open panel on another tab", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    act(() => openSettingsSection("audit"));
    expect(screen.getByRole("button", { name: "Diagnostics" })).toHaveAttribute("aria-pressed", "true");
    act(() => openSettingsSection("native"));
    expect(screen.getByRole("button", { name: "Accounts" })).toHaveAttribute("aria-pressed", "true");
    expect(scrollIntoView.mock.contexts[scrollIntoView.mock.contexts.length - 1]).toBe(document.getElementById(settingsAnchorId("native")));
  });

  it("opens the linked card's Details, so a deep link lands on its controls", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    act(() => openSettingsSection("native"));
    const details = screen.getByLabelText("Desktop details").closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(true);
  });

  it("does not scroll again when the operator just switches tabs after a deep link", () => {
    render(<SettingsPanel />);
    act(() => openSettingsSection("mail"));
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Model" }));
    fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("still scrolls the Model card into view for the \"model\" link", () => {
    const card = document.createElement("div");
    card.id = SETTINGS_MODEL_CARD_ID;
    document.body.appendChild(card);
    try {
      render(<SettingsPanel />);
      act(() => openSettingsSection("model"));
      expect(scrollIntoView.mock.contexts[0]).toBe(card);
    } finally {
      card.remove();
    }
  });

  it.each(SETTINGS_TABS.map((tab) => tab.id))("new tab id %s opens that tab", (tab) => {
    expect(settingsSectionFrom(tab)).toBe(tab);
    render(<SettingsPanel />);
    act(() => openSettingsSection(tab));
    expect(screen.getByRole("button", { name: tabLabel(tab) })).toHaveAttribute("aria-pressed", "true");
  });

  it("reopens on Model after a deep link", () => {
    render(<SettingsPanel />);
    act(() => openSettingsSection("audit"));
    act(() => useChatStore.getState().setSettingsPanelOpen(false));
    act(() => useChatStore.getState().setSettingsPanelOpen(true));
    expect(screen.getByRole("button", { name: "Model" })).toHaveAttribute("aria-pressed", "true");
  });

  it.each(["connections", "settings", "", "__proto__", "toString", 42, null])("ignores unknown section %s", (value) => {
    expect(settingsSectionFrom(value)).toBeUndefined();
    render(<SettingsPanel />);
    act(() => openSettingsSection(value as SettingsSectionId));
    expect(useChatStore.getState().settingsPanelOpen).toBe(false);
  });
  it.each(SETTINGS_TABS.filter((tab) => tab.id !== "extensions").map((tab) => tab.label))(
    "does not fetch skills, catalog or MCP servers on %s",
    (label) => {
      useChatStore.setState({ settingsPanelOpen: true });
      render(<SettingsPanel />);
      fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
      fireEvent.click(screen.getByRole("button", { name: label }));
      const urls = vi.mocked(fetch).mock.calls.map(([input]) => String(input));
      expect(urls.filter((url) => /\/api\/(skills|catalog|mcp\/servers)/.test(url))).toEqual([]);
    },
  );

  it("fetches skills, catalog and MCP servers once Extensions opens", async () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
    fireEvent.click(screen.getByRole("button", { name: "Extensions" }));
    expect(await screen.findByText("No MCP servers yet.")).toBeInTheDocument();
    const urls = vi.mocked(fetch).mock.calls.map(([input]) => String(input));
    for (const path of ["/api/skills", "/api/catalog", "/api/mcp/servers"]) {
      expect(urls.some((url) => url.includes(path))).toBe(true);
    }
  });

  it("shows Workflows once, not as an added heading over the panel's own", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Automation" }));
    const group = document.getElementById(settingsAnchorId("workflows"))!;
    expect(group.getAttribute("aria-label")).toBeNull();
    expect(within(group).queryByText("Workflows")).not.toBeInTheDocument();
  });

  it("scrolls a narrow tab bar sideways to the active tab, never the body", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
    const bar = tabBar();
    // A 300px bar holding 600px of tabs; each tab is 100px wide.
    Object.defineProperty(bar, "scrollWidth", { configurable: true, value: 600 });
    Object.defineProperty(bar, "clientWidth", { configurable: true, value: 300 });
    Object.defineProperty(bar, "scrollLeft", { configurable: true, writable: true, value: 0 });
    bar.getBoundingClientRect = () => ({ left: 0, width: 300 } as DOMRect);
    within(bar).getAllByRole("button").forEach((button, index) => {
      button.getBoundingClientRect = () => ({ left: index * 100 - bar.scrollLeft, width: 100 } as DOMRect);
    });
    fireEvent.click(screen.getByRole("button", { name: "Diagnostics" }));
    expect(bar.scrollLeft).toBe(300);
    fireEvent.click(screen.getByRole("button", { name: "Model" }));
    expect(bar.scrollLeft).toBe(0);
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it("keeps the active tab in view when the narrow tab bar resizes", () => {
    const observers: Array<{ callback: ResizeObserverCallback; live: boolean }> = [];
    vi.stubGlobal("ResizeObserver", class {
      private entry: { callback: ResizeObserverCallback; live: boolean };
      constructor(callback: ResizeObserverCallback) {
        this.entry = { callback, live: true };
        observers.push(this.entry);
      }
      observe() {}
      unobserve() {}
      disconnect() { this.entry.live = false; }
    });
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByTestId("settings-advanced-toggle"));
    const bar = tabBar();
    let width = 600;
    Object.defineProperty(bar, "scrollWidth", { configurable: true, value: 600 });
    Object.defineProperty(bar, "clientWidth", { configurable: true, get: () => width });
    Object.defineProperty(bar, "scrollLeft", { configurable: true, writable: true, value: 0 });
    bar.getBoundingClientRect = () => ({ left: 0, width } as DOMRect);
    within(bar).getAllByRole("button").forEach((button, index) => {
      button.getBoundingClientRect = () => ({ left: index * 100 - bar.scrollLeft, width: 100 } as DOMRect);
    });
    // Wide enough: choosing Diagnostics needs no scroll.
    fireEvent.click(screen.getByRole("button", { name: "Diagnostics" }));
    expect(bar.scrollLeft).toBe(0);
    // The bar narrows (a rotated phone): the resize brings Diagnostics back into view.
    width = 300;
    // Only observers still connected run: the ones from earlier tabs were disconnected.
    act(() => { for (const o of observers) if (o.live) o.callback([], {} as ResizeObserver); });
    expect(bar.scrollLeft).toBe(300);
    expect(observers.some((o) => o.live)).toBe(true);
    // Closing Settings disconnects the tab bar's observer.
    act(() => { useChatStore.setState({ settingsPanelOpen: false }); });
    expect(observers.every((o) => !o.live)).toBe(true);
  });

  it("shows the release version in the footer, not a fixed v0.1", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    expect(screen.getByTestId("settings-version")).toHaveTextContent(`Seraph ${SERAPH_RELEASE_VERSION}`);
    expect(screen.queryByText("Seraph v0.1")).not.toBeInTheDocument();
  });

  it("calls the old Policies group Permissions, and the policies link still lands on it", () => {
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "General" }));
    const group = document.getElementById(settingsAnchorId("policies"))!;
    expect(group).toHaveAttribute("aria-label", "Permissions");
    expect(within(group).getByText("Permissions")).toBeInTheDocument();
    expect(screen.queryByText("Policies")).not.toBeInTheDocument();
    expect(resolveSettingsSection("policies")).toEqual({ tab: "general", anchor: "policies" });
  });

  it("keeps the operator session under a closed Session details, where Refresh and Sign out still work", () => {
    const refreshSession = vi.fn().mockResolvedValue(true);
    const logout = vi.fn().mockResolvedValue(undefined);
    operator.value = {
      session: { principal_id: "owner", session_id: "root", idle_expires_at: "2099-01-01T00:00:00Z", absolute_expires_at: "2099-01-02T00:00:00Z" },
      refreshSession,
      logout,
    };
    useChatStore.setState({ settingsPanelOpen: true });
    render(<SettingsPanel />);
    fireEvent.click(screen.getByRole("button", { name: "General" }));
    const fold = screen.getByTestId("operator-session-details");
    expect(fold).not.toHaveAttribute("open");
    fireEvent.click(within(fold).getByText("Session details"));
    expect(fold).toHaveAttribute("open");
    expect(within(fold).getByText(/^owner · expires/)).toBeInTheDocument();
    fireEvent.click(within(fold).getByRole("button", { name: "Refresh" }));
    fireEvent.click(within(fold).getByRole("button", { name: "Sign out" }));
    expect(refreshSession).toHaveBeenCalledTimes(1);
    expect(logout).toHaveBeenCalledTimes(1);
  });

  describe("anchored deep link", () => {
    let observers: Array<{ callback: ResizeObserverCallback; disconnected: boolean }> = [];
    beforeEach(() => {
      observers = [];
      vi.stubGlobal("ResizeObserver", class {
        entry: { callback: ResizeObserverCallback; disconnected: boolean };
        constructor(callback: ResizeObserverCallback) {
          this.entry = { callback, disconnected: false };
          observers.push(this.entry);
        }
        observe() {}
        unobserve() {}
        disconnect() { this.entry.disconnected = true; }
      });
    });
    const grow = () => act(() => {
      for (const entry of observers) if (!entry.disconnected) entry.callback([], {} as ResizeObserver);
    });

    it("keeps the target in view while content above it grows", () => {
      render(<SettingsPanel />);
      act(() => openSettingsSection("native"));
      const target = document.getElementById(settingsAnchorId("native"));
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      grow();
      grow();
      expect(scrollIntoView).toHaveBeenCalledTimes(3);
      expect(scrollIntoView.mock.contexts.every((context) => context === target)).toBe(true);
    });

    it.each(["wheel", "touchstart", "keydown", "pointerdown", "focusin"])("lets go after the operator's %s", (name) => {
      render(<SettingsPanel />);
      act(() => openSettingsSection("mcp"));
      const body = document.querySelector(".cockpit-modal-body")!;
      act(() => { body.dispatchEvent(new Event(name, { bubbles: true })); });
      scrollIntoView.mockReset();
      grow();
      expect(scrollIntoView).not.toHaveBeenCalled();
    });

    it("lets go when focus moves into Settings with no key or pointer event (#1298 review)", () => {
      render(<SettingsPanel />);
      act(() => openSettingsSection("native"));
      grow();
      expect(scrollIntoView).toHaveBeenCalledTimes(2);
      // Programmatic focus (assistive tech, a script) fires focusin and nothing else.
      const target = within(document.getElementById(settingsAnchorId("native"))!).getByTestId("panel-native");
      const field = document.createElement("input");
      target.appendChild(field);
      act(() => field.focus());
      scrollIntoView.mockReset();
      grow();
      expect(scrollIntoView).not.toHaveBeenCalled();
    });

    it("lets go after a manual tab switch and on close", () => {
      render(<SettingsPanel />);
      act(() => openSettingsSection("repo-sandbox"));
      fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
      scrollIntoView.mockReset();
      grow();
      expect(scrollIntoView).not.toHaveBeenCalled();
      act(() => openSettingsSection("discover"));
      act(() => useChatStore.getState().setSettingsPanelOpen(false));
      act(() => useChatStore.getState().setSettingsPanelOpen(true));
      scrollIntoView.mockReset();
      grow();
      expect(scrollIntoView).not.toHaveBeenCalled();
    });

    it("stops the tab bar's offset below the sticky bar", () => {
      render(<SettingsPanel />);
      act(() => openSettingsSection("native"));
      const body = document.querySelector<HTMLElement>(".cockpit-modal-body")!;
      expect(body.style.getPropertyValue("--settings-tabbar-offset")).toMatch(/^\d+px$/);
      expect(document.querySelector(".cockpit-settings-tabbar")).toBe(tabBar());
    });
  });
});
