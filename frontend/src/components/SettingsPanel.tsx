import { useState, useEffect, useCallback, useContext, useLayoutEffect, useRef, type ReactNode } from "react";
import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import { useChatStore } from "../stores/chatStore";
import { InterruptionModeToggle } from "./settings/InterruptionModeToggle";
import { DaemonStatus } from "./settings/DaemonStatus";
import { ToolPolicyModeToggle } from "./settings/ToolPolicyModeToggle";
import { McpPolicyModeToggle } from "./settings/McpPolicyModeToggle";
import { ApprovalModeToggle } from "./settings/ApprovalModeToggle";
import { WorkflowPanel } from "./settings/WorkflowPanel";
import { SourceWatchPanel } from "./settings/SourceWatchPanel";
import { ModelTab } from "./settings/ModelTab";
import { DiagnosticsTab } from "./settings/DiagnosticsTab";
import { ScreenshotFolderPanel } from "./settings/ScreenshotFolderPanel";
import { ReportDeliveryPanel } from "./settings/ReportDeliveryPanel";
import { ArtifactStorageScope } from "./settings/settingsData";
import { AgentNetworkAllowListPanel } from "./settings/AgentNetworkAllowListPanel";
import { BackgroundInferencePanel } from "./settings/BackgroundInferencePanel";
import { TelegramPairingPanel } from "./settings/TelegramPairingPanel";
import { CalendarConnectionPanel } from "./settings/CalendarConnectionPanel";
import { SettingsAnchorTargetContext, SettingsDeepLinkContext } from "./settings/settingsLayout";
import { CalendarRescheduleProfiles } from "./settings/CalendarRescheduleProfiles";
import { SelectedContextPairing } from "./settings/SelectedContextPairing";
import { GitHubConnectionPanel } from "./settings/GitHubConnectionPanel";
import { GitHubActivityPanel } from "./settings/GitHubActivityPanel";
import { ConnectorAccounts } from "./settings/ConnectorAccounts";
import { MoltbookConnectionPanel } from "./settings/MoltbookConnectionPanel";
import { ForgejoTitlePanel } from "./settings/ForgejoTitlePanel";
import { RepoSandboxPanel } from "./settings/RepoSandboxPanel";
import { MailConnectionPanel } from "./settings/MailConnectionPanel";
import { useOptionalOperatorAuth } from "./auth/OperatorAuthGate";
import { isLocalNoLoginSession, LocalNoLoginBadge } from "./auth/localNoLogin";
import {
  openSettingsSection,
  resolveSettingsSection,
  settingsAnchorId,
  settingsSectionFrom,
  SETTINGS_MODEL_CARD_ID,
  SETTINGS_OPEN_SECTION_EVENT,
  SETTINGS_TABS,
  type SettingsOpenSectionEvent,
  type SettingsTabId,
} from "../lib/settingsNavigation";
import { appEventBus } from "../lib/appEventBus";

interface SkillInfo {
  name: string;
  description: string;
  requires_tools: string[];
  user_invocable: boolean;
  enabled: boolean;
}

function SkillRow({
  skill,
  onToggle,
}: {
  skill: SkillInfo;
  onToggle: (name: string, enabled: boolean) => void;
}) {
  const statusColor = skill.enabled ? "bg-green-400" : "bg-retro-text/30";

  return (
    <div className="flex items-center gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
      <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${statusColor}`} />
      <div className="flex-1 min-w-0">
        <div className="text-[10px] font-bold text-retro-text truncate">
          {skill.name}
          {skill.user_invocable && (
            <span className="text-retro-highlight/60 ml-1 font-normal">invocable</span>
          )}
        </div>
        <div className="text-[9px] text-retro-text/40 truncate">
          {skill.description}
          {skill.requires_tools.length > 0 && (
            <span> · needs: {skill.requires_tools.join(", ")}</span>
          )}
        </div>
      </div>
      <button
        onClick={() => onToggle(skill.name, !skill.enabled)}
        className={`text-[9px] px-0.5 ${skill.enabled ? "text-green-400 hover:text-red-400" : "text-retro-text/40 hover:text-green-400"}`}
      >
        {skill.enabled ? "on" : "off"}
      </button>
    </div>
  );
}

interface CatalogItem {
  name: string;
  catalog_id?: string;
  type: "skill" | "mcp_server" | "extension_pack";
  description: string;
  category: string;
  requires_tools: string[];
  installed: boolean;
  bundled: boolean;
  contribution_types?: string[];
  update_available?: boolean;
  status?: string;
}

function CatalogRow({
  item,
  onInstall,
  installing,
}: {
  item: CatalogItem;
  onInstall: (item: CatalogItem) => void;
  installing: string | null;
}) {
  const statusColor = item.installed ? "bg-green-400" : "bg-retro-text/30";
  const itemKey = item.catalog_id ?? item.name;
  const typeBadge = item.type === "skill" ? "skill" : item.type === "mcp_server" ? "mcp" : "pack";
  const actionable = item.type !== "extension_pack" || item.status === undefined || item.status === "ready";
  const installLabel = item.installed && item.update_available ? "update" : "install";

  return (
    <div className="flex items-center gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
      <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${statusColor}`} />
      <div className="flex-1 min-w-0">
        <div className="text-[10px] font-bold text-retro-text truncate">
          {item.name}
          <span className="text-retro-highlight/50 ml-1 font-normal">{typeBadge}</span>
        </div>
        <div className="text-[9px] text-retro-text/40 truncate">
          {item.description}
          {item.requires_tools.length > 0 && (
            <span> · needs: {item.requires_tools.join(", ")}</span>
          )}
          {item.type === "extension_pack" && item.contribution_types?.length ? (
            <span> · {item.contribution_types.join(", ")}</span>
          ) : null}
        </div>
      </div>
      {item.installed && !item.update_available ? (
        <span className="text-[9px] text-green-400/60 px-0.5">installed</span>
      ) : !actionable ? (
        <span className="text-[9px] text-red-400/60 px-0.5">invalid</span>
      ) : (
        <button
          onClick={() => onInstall(item)}
          disabled={installing === itemKey}
          className="text-[9px] text-retro-highlight hover:text-retro-text px-0.5 disabled:text-retro-text/20"
        >
          {installing === itemKey ? "..." : installLabel}
        </button>
      )}
    </div>
  );
}

interface McpServer {
  name: string;
  url: string;
  enabled: boolean;
  connected: boolean;
  tool_count: number;
  description: string;
  status: "disconnected" | "connected" | "auth_required" | "error";
  status_message: string | null;
  has_headers: boolean;
  auth_hint: string;
}

/**
 * One old tab's content inside a merged tab (#1280 PR 2). The anchor keeps the
 * old deep link working; the heading is added only where the moved panel does
 * not already carry the old tab's name.
 */
function SettingsGroup({ anchor, title, children }: { anchor: string; title?: string; children: ReactNode }) {
  const target = useContext(SettingsAnchorTargetContext);
  const deepLink = target?.elementId === settingsAnchorId(anchor) ? target.count : null;
  return (
    <SettingsDeepLinkContext.Provider value={deepLink}>
    <section id={settingsAnchorId(anchor)} data-settings-anchor={anchor} aria-label={title} className="flex flex-col gap-4 empty:hidden">
      {title && (
        <div className="px-1 text-[10px] uppercase tracking-wider text-retro-border font-bold">{title}</div>
      )}
      {children}
    </section>
    </SettingsDeepLinkContext.Provider>
  );
}

function McpServerRow({
  server,
  onToggle,
  onRemove,
  onTest,
  onSetup,
}: {
  server: McpServer;
  onToggle: (name: string, enabled: boolean) => void;
  onRemove: (name: string) => void;
  onTest: (name: string) => void;
  onSetup: (server: McpServer) => void;
}) {
  const statusColor = !server.enabled
    ? "bg-retro-text/30"
    : server.status === "connected"
      ? "bg-green-400"
      : server.status === "auth_required"
        ? "bg-yellow-400 animate-pulse"
        : server.status === "error"
          ? "bg-red-400"
          : "bg-retro-text/30";

  const statusLabel = !server.enabled
    ? null
    : server.status === "connected"
      ? `${server.tool_count} tools`
      : server.status === "auth_required"
        ? "token needed"
        : server.status === "error"
          ? server.status_message || "error"
          : null;

  const showSetup = server.status === "auth_required" || server.has_headers;

  return (
    <div className="flex items-center gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
      <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${statusColor}`} />
      <div className="flex-1 min-w-0">
        <div className="text-[10px] font-bold text-retro-text truncate">{server.name}</div>
        <div className="text-[9px] text-retro-text/40 truncate">
          {server.description || server.url}
          {statusLabel && ` · ${statusLabel}`}
        </div>
      </div>
      {showSetup && (
        <button
          onClick={() => onSetup(server)}
          className="text-[9px] text-yellow-400 hover:text-retro-highlight px-0.5"
          title="Configure auth token"
        >
          {server.status === "auth_required" ? "setup" : "key"}
        </button>
      )}
      <button
        onClick={() => onTest(server.name)}
        className="text-[9px] text-retro-text/40 hover:text-retro-highlight px-0.5"
        title="Test connection"
      >
        test
      </button>
      <button
        onClick={() => onToggle(server.name, !server.enabled)}
        className={`text-[9px] px-0.5 ${!server.enabled ? "text-retro-text/40 hover:text-green-400" : server.status === "connected" ? "text-green-400 hover:text-red-400" : server.status === "auth_required" ? "text-yellow-400 hover:text-red-400" : server.status === "error" ? "text-red-400 hover:text-red-400" : "text-retro-text/40 hover:text-red-400"}`}
      >
        {server.enabled ? "on" : "off"}
      </button>
      <button
        onClick={() => onRemove(server.name)}
        className="text-[9px] text-retro-text/30 hover:text-red-400 px-0.5"
        title="Remove server"
      >
        x
      </button>
    </div>
  );
}

function TokenConfigForm({
  server,
  onClose,
  onSaved,
}: {
  server: McpServer;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [token, setToken] = useState("");
  const [status, setStatus] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const handleSaveAndTest = async () => {
    if (!token.trim()) return;
    setSaving(true);
    setStatus("Saving...");
    try {
      const saveRes = await apiFetch(`${API_URL}/api/mcp/servers/${server.name}/token`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token.trim() }),
      });
      if (!saveRes.ok) {
        const data = await saveRes.json();
        setStatus(data.detail || "Failed to save token");
        setSaving(false);
        return;
      }
      setStatus("Testing...");
      const testRes = await apiFetch(`${API_URL}/api/mcp/servers/${server.name}/test`, { method: "POST" });
      const testData = await testRes.json();
      if (testData.status === "ok") {
        setStatus(`Connected — ${testData.tool_count} tools`);
        setTimeout(() => { onClose(); onSaved(); }, 1500);
      } else {
        setStatus(testData.message || testData.detail || "Connection failed");
      }
    } catch {
      setStatus("Connection failed");
    }
    setSaving(false);
  };

  return (
    <div className="px-1 py-1 border border-retro-text/10 rounded space-y-1 mx-1 mb-1 bg-retro-bg/50">
      {server.auth_hint && (
        <div className="text-[9px] text-retro-highlight/70">
          {server.auth_hint.split(/(https?:\/\/[^\s)]+)/).map((part, i) =>
            part.match(/^https?:\/\//) ? (
              <a key={i} href={part} target="_blank" rel="noopener noreferrer" className="underline hover:text-retro-text">{part}</a>
            ) : (
              <span key={i}>{part}</span>
            )
          )}
        </div>
      )}
      <input
        type="password"
        placeholder="Paste token here"
        value={token}
        onChange={(e) => setToken(e.target.value)}
        className="w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight"
      />
      {status && (
        <div className={`text-[9px] ${status.startsWith("Connected") ? "text-green-400" : "text-retro-highlight"}`}>
          {status}
        </div>
      )}
      <div className="flex gap-1">
        <button
          onClick={handleSaveAndTest}
          disabled={saving || !token.trim()}
          className="text-[9px] text-retro-highlight hover:text-retro-text uppercase tracking-wider disabled:text-retro-text/20"
        >
          Save & Test
        </button>
        <button
          onClick={onClose}
          className="text-[9px] text-retro-text/40 hover:text-retro-text uppercase tracking-wider"
        >
          Cancel
        </button>
      </div>
    </div>
  );
}

function AddServerForm({ onAdd }: { onAdd: () => void }) {
  const [show, setShow] = useState(false);
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [description, setDescription] = useState("");
  const [authToken, setAuthToken] = useState("");
  const [error, setError] = useState("");

  const handleSubmit = async () => {
    if (!name.trim() || !url.trim()) {
      setError("Name and URL required");
      return;
    }
    try {
      const body: Record<string, unknown> = {
        name: name.trim(),
        url: url.trim(),
        description: description.trim(),
        enabled: true,
      };
      if (authToken.trim()) {
        body.headers = { Authorization: `Bearer ${authToken.trim()}` };
      }
      const res = await apiFetch(`${API_URL}/api/mcp/servers`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const data = await res.json();
        setError(data.detail || "Failed to add server");
        return;
      }
      setName("");
      setUrl("");
      setDescription("");
      setAuthToken("");
      setError("");
      setShow(false);
      onAdd();
    } catch {
      setError("Connection failed");
    }
  };

  if (!show) {
    return (
      <button
        onClick={() => setShow(true)}
        className="text-[9px] text-retro-text/40 hover:text-retro-highlight px-1 py-0.5 uppercase tracking-wider"
      >
        + Add server
      </button>
    );
  }

  return (
    <div className="px-1 py-1 border border-retro-text/10 rounded space-y-1">
      <input
        type="text"
        placeholder="Server name"
        value={name}
        onChange={(e) => setName(e.target.value)}
        className="w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight"
      />
      <input
        type="text"
        placeholder="URL (e.g. http://host.docker.internal:9100/mcp)"
        value={url}
        onChange={(e) => setUrl(e.target.value)}
        className="w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight"
      />
      <input
        type="text"
        placeholder="Description (optional)"
        value={description}
        onChange={(e) => setDescription(e.target.value)}
        className="w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight"
      />
      <input
        type="password"
        placeholder="Auth token (optional)"
        value={authToken}
        onChange={(e) => setAuthToken(e.target.value)}
        className="w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight"
      />
      {error && <div className="text-[9px] text-red-400">{error}</div>}
      <div className="flex gap-1">
        <button
          onClick={handleSubmit}
          className="text-[9px] text-retro-highlight hover:text-retro-text uppercase tracking-wider"
        >
          Add
        </button>
        <button
          onClick={() => { setShow(false); setError(""); }}
          className="text-[9px] text-retro-text/40 hover:text-retro-text uppercase tracking-wider"
        >
          Cancel
        </button>
      </div>
    </div>
  );
}

export function SettingsPanel() {
  const settingsPanelOpen = useChatStore((s) => s.settingsPanelOpen);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);
  const cockpitHintsEnabled = useChatStore((s) => s.cockpitHintsEnabled);
  const setCockpitHintsEnabled = useChatStore((s) => s.setCockpitHintsEnabled);
  const themePreference = useChatStore((s) => s.themePreference);
  const setThemePreference = useChatStore((s) => s.setThemePreference);
  const onboardingCompleted = useChatStore((s) => s.onboardingCompleted);
  const restartOnboarding = useChatStore((s) => s.restartOnboarding);
  const loadSessions = useChatStore((s) => s.loadSessions);
  const operatorAuth = useOptionalOperatorAuth();

  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [servers, setServers] = useState<McpServer[]>([]);
  const [testResult, setTestResult] = useState<string | null>(null);
  const [catalogItems, setCatalogItems] = useState<CatalogItem[]>([]);
  const [installing, setInstalling] = useState<string | null>(null);
  const [configuringServer, setConfiguringServer] = useState<McpServer | null>(null);
  const [activeSection, setActiveSection] = useState<SettingsTabId>("model");
  const accountingSessionRef = useRef(operatorAuth?.session);
  accountingSessionRef.current = operatorAuth?.session;
  useEffect(() => {
    const inspectAccounting = (event: { principalId: string; sessionId: string }) => {
      const session = accountingSessionRef.current;
      if (!session || event.principalId !== session.principal_id || event.sessionId !== session.session_id || !(Date.parse(session.absolute_expires_at) > Date.now()) || !(Date.parse(session.idle_expires_at) > Date.now())) return;
      // The cost ledger moved to a Diagnostics fold (#1280 PR 3); the deep link opens it.
      openSettingsSection("cost-ledger");
    };
    appEventBus.on("settings:inspect-accounting", inspectAccounting);
    return () => appEventBus.off("settings:inspect-accounting", inspectAccounting);
  }, []);
  const wasOpenRef = useRef(false);

  // A deep link (#1172: status items name the section that resolves them)
  // survives the open transition, which otherwise resets to the Model tab.
  // Old tab ids resolve to the tab that now holds them (#1280 PR 2).
  const requestedSectionRef = useRef<SettingsTabId | null>(null);
  // A deep link keeps its target in view (#1280 PR 2): a "model-card" focus
  // hint targets the Model card, an anchor the moved panel. The counter makes
  // every request a new anchor.
  const [anchor, setAnchor] = useState<{ count: number; elementId: string } | null>(null);
  const anchorCountRef = useRef(0);
  const bodyRef = useRef<HTMLDivElement>(null);
  const tabBarRef = useRef<HTMLDivElement>(null);
  const tabContentRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const openSection = (event: SettingsOpenSectionEvent | undefined) => {
      const section = settingsSectionFrom(event?.section);
      if (!section) return;
      const target = resolveSettingsSection(section);
      requestedSectionRef.current = target.tab;
      setActiveSection(target.tab);
      setSettingsPanelOpen(true);
      const elementId = event?.focus === "model-card"
        ? SETTINGS_MODEL_CARD_ID
        : target.anchor ? settingsAnchorId(target.anchor) : null;
      anchorCountRef.current += 1;
      setAnchor(elementId ? { count: anchorCountRef.current, elementId } : null);
    };
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, openSection);
    return () => appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, openSection);
  }, [setSettingsPanelOpen]);

  useLayoutEffect(() => {
    if (settingsPanelOpen && !wasOpenRef.current) {
      setActiveSection(requestedSectionRef.current ?? "model");
    } else if (!settingsPanelOpen && wasOpenRef.current) {
      setActiveSection("model");
      setAnchor(null);
    }
    requestedSectionRef.current = null;
    wasOpenRef.current = settingsPanelOpen;
  }, [settingsPanelOpen]);
  // Panels above the target load their data after the tab mounts and push it
  // down. Re-place the target whenever the tab content (or the sticky tab bar)
  // changes size, until the operator scrolls, types, touches or clicks inside
  // Settings (focus arriving by any route counts, #1280 PR 3), switches tab,
  // or closes it. No timer decides when it settles.
  useEffect(() => {
    const body = bodyRef.current;
    if (!settingsPanelOpen || !anchor || !body) return;
    const place = () => {
      const bar = tabBarRef.current;
      if (bar) body.style.setProperty("--settings-tabbar-offset", `${bar.offsetHeight + 8}px`);
      document.getElementById(anchor.elementId)?.scrollIntoView?.({ block: "start" });
    };
    place();
    const release = () => setAnchor((current) => current?.count === anchor.count ? null : current);
    const interactions = ["wheel", "touchstart", "keydown", "pointerdown", "focusin"] as const;
    for (const name of interactions) body.addEventListener(name, release, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(place);
    if (tabContentRef.current) observer?.observe(tabContentRef.current);
    if (tabBarRef.current) observer?.observe(tabBarRef.current);
    return () => {
      for (const name of interactions) body.removeEventListener(name, release);
      observer?.disconnect();
    };
  }, [anchor, settingsPanelOpen, activeSection]);

  const fetchSkills = useCallback(async () => {
    try {
      const res = await apiFetch(`${API_URL}/api/skills`);
      if (res.ok) {
        const data = await res.json();
        setSkills(data.skills ?? []);
      }
    } catch {
      // ignore
    }
  }, []);

  const fetchServers = useCallback(async () => {
    try {
      const res = await apiFetch(`${API_URL}/api/mcp/servers`);
      if (res.ok) {
        const data = await res.json();
        setServers(data.servers ?? []);
      }
    } catch {
      // ignore
    }
  }, []);

  const fetchCatalog = useCallback(async () => {
    try {
      const res = await apiFetch(`${API_URL}/api/catalog`);
      if (res.ok) {
        const data = await res.json();
        setCatalogItems(data.items ?? []);
      }
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    if (!settingsPanelOpen) return;
    if (activeSection === "extensions") {
      fetchSkills();
      fetchCatalog();
      fetchServers();
    }
  }, [settingsPanelOpen, activeSection, fetchSkills, fetchServers, fetchCatalog]);

  // Poll MCP servers only while the Extensions tab (which holds MCP) is visible.
  useEffect(() => {
    if (!settingsPanelOpen || activeSection !== "extensions") return;
    const id = setInterval(fetchServers, 5000);
    return () => clearInterval(id);
  }, [settingsPanelOpen, activeSection, fetchServers]);

  const handleSkillToggle = async (name: string, enabled: boolean) => {
    try {
      await apiFetch(`${API_URL}/api/skills/${name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      fetchSkills();
    } catch {
      // ignore
    }
  };

  const handleSkillReload = async () => {
    try {
      await apiFetch(`${API_URL}/api/skills/reload`, { method: "POST" });
      fetchSkills();
    } catch {
      // ignore
    }
  };

  const handleInstall = async (item: CatalogItem) => {
    const identifier = item.catalog_id ?? item.name;
    setInstalling(identifier);
    try {
      const res = await apiFetch(`${API_URL}/api/catalog/install/${encodeURIComponent(identifier)}`, { method: "POST" });
      if (res.ok) {
        fetchCatalog();
        fetchSkills();
        fetchServers();
      }
    } catch {
      // ignore
    }
    setInstalling(null);
  };

  const handleToggle = async (name: string, enabled: boolean) => {
    try {
      await apiFetch(`${API_URL}/api/mcp/servers/${name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      fetchServers();
      useChatStore.getState().fetchToolRegistry();
    } catch {
      // ignore
    }
  };

  const handleRemove = async (name: string) => {
    try {
      await apiFetch(`${API_URL}/api/mcp/servers/${name}`, { method: "DELETE" });
      fetchServers();
      useChatStore.getState().fetchToolRegistry();
    } catch {
      // ignore
    }
  };

  const handleTest = async (name: string) => {
    setTestResult(`Testing ${name}...`);
    try {
      const res = await apiFetch(`${API_URL}/api/mcp/servers/${name}/test`, { method: "POST" });
      const data = await res.json();
      if (res.ok) {
        setTestResult(`${name}: OK — ${data.tool_count} tools`);
      } else {
        setTestResult(`${name}: ${data.detail}`);
      }
    } catch {
      setTestResult(`${name}: connection failed`);
    }
    setTimeout(() => setTestResult(null), 5000);
  };

  if (!settingsPanelOpen) return null;

  return (
    <div className="cockpit-modal-shell">
      <button
        type="button"
        className="cockpit-modal-backdrop"
        onClick={() => setSettingsPanelOpen(false)}
        aria-label="Close settings"
      />
      <section className="cockpit-modal-card cockpit-modal-card--settings">
        <div className="cockpit-modal-header">
          <div>
            <div className="cockpit-card-title">Settings</div>
            <div className="cockpit-card-meta">system controls</div>
          </div>
          <button
            type="button"
            className="cockpit-modal-close"
            aria-label="Close settings"
            title="Close settings"
            onClick={() => setSettingsPanelOpen(false)}
          >
            x
          </button>
        </div>
        <div ref={bodyRef} className="cockpit-modal-body cockpit-tone-scope cockpit-settings-scope flex flex-col gap-4">
          <div ref={tabBarRef} className="cockpit-settings-tabbar flex flex-wrap gap-1 px-1">
            {SETTINGS_TABS.map((section) => (
              <button
                key={section.id}
                type="button"
                className={`border px-2 py-1 text-[9px] uppercase tracking-wider ${
                  activeSection === section.id
                    ? "border-retro-highlight text-retro-highlight"
                    : "border-retro-text/15 text-retro-text/45 hover:text-retro-text"
                }`}
                aria-pressed={activeSection === section.id}
                onClick={() => { setAnchor(null); setActiveSection(section.id); }}
              >
                {section.label}
              </button>
            ))}
          </div>

          <SettingsAnchorTargetContext.Provider value={anchor}>
          <div ref={tabContentRef} className="flex flex-col gap-4">
          {activeSection === "general" && (
          <>
          <SettingsGroup anchor="general">
            <div className="px-1">
              <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-2">
                General
              </div>
              {onboardingCompleted === true && (
                <button
                  onClick={async () => {
                    await restartOnboarding();
                    loadSessions();
                    setSettingsPanelOpen(false);
                  }}
                  className="text-[10px] text-retro-text/60 hover:text-retro-highlight text-left px-1 py-1 uppercase tracking-wider"
                >
                  Restart intro
                </button>
              )}
              <div className="cockpit-settings-inline-row">
                <div className="cockpit-settings-copy">
                  <div className="cockpit-settings-label">Theme</div>
                  <div className="cockpit-settings-note">
                    Choose the guardian surface for this workspace, or follow the system appearance.
                  </div>
                </div>
                <div className="cockpit-settings-choice-group" role="group" aria-label="Theme preference">
                  {(["system", "dark", "light"] as const).map((option) => (
                    <button
                      key={option}
                      type="button"
                      className={`cockpit-settings-choice ${themePreference === option ? "is-active" : ""}`}
                      onClick={() => setThemePreference(option)}
                      aria-pressed={themePreference === option}
                    >
                      {option}
                    </button>
                  ))}
                </div>
              </div>

              <div className="cockpit-settings-inline-row">
                <div className="cockpit-settings-copy">
                  <div className="cockpit-settings-label">Workspace hints</div>
                  <div className="cockpit-settings-note">
                    Show workspace and window guidance across the live workspace.
                  </div>
                </div>
                <button
                  type="button"
                  className={`cockpit-settings-toggle ${cockpitHintsEnabled ? "is-active" : ""}`}
                  onClick={() => setCockpitHintsEnabled(!cockpitHintsEnabled)}
                >
                  {cockpitHintsEnabled ? "On" : "Off"}
                </button>
              </div>

              {operatorAuth && (
                <div className="cockpit-settings-inline-row">
                  <div className="cockpit-settings-copy">
                    <div className="cockpit-settings-label">Operator session</div>
                    <div className="cockpit-settings-note">
                      {isLocalNoLoginSession(operatorAuth.session)
                        ? <>{operatorAuth.session.principal_id} · <LocalNoLoginBadge /></>
                        : <>{operatorAuth.session.principal_id} · expires {new Date(operatorAuth.session.idle_expires_at).toLocaleString()}</>}
                    </div>
                  </div>
                  {!isLocalNoLoginSession(operatorAuth.session) && <div className="flex gap-1">
                    <button
                      type="button"
                      className="cockpit-settings-choice"
                      onClick={() => void operatorAuth.refreshSession()}
                    >
                      Refresh
                    </button>
                    <button
                      type="button"
                      className="cockpit-settings-choice"
                      onClick={() => void operatorAuth.logout()}
                    >
                      Sign out
                    </button>
                  </div>}
                </div>
              )}
            </div>
            <InterruptionModeToggle />
          </SettingsGroup>
          <SettingsGroup anchor="policies" title="Policies">
            <ToolPolicyModeToggle />
            <McpPolicyModeToggle />
            <ApprovalModeToggle />
          </SettingsGroup>
          </>
          )}

          {activeSection === "accounts" && (
          <>
          {/* One card per account (#1280 PR 4): a status line, at most one button, a closed Details. */}
          <SettingsGroup anchor="telegram">
            <TelegramPairingPanel />
          </SettingsGroup>
          <SettingsGroup anchor="calendar">
            <CalendarConnectionPanel
              service="calendar_readonly"
              ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
              ownerSessionId={operatorAuth?.session.session_id ?? null}
            >
              <CalendarRescheduleProfiles
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              />
            </CalendarConnectionPanel>
          </SettingsGroup>
          <SettingsGroup anchor="mail">
            <MailConnectionPanel
              ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
              ownerSessionId={operatorAuth?.session.session_id ?? null}
            />
          </SettingsGroup>
          <SettingsGroup anchor="github">
            <GitHubConnectionPanel
              ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
              ownerSessionId={operatorAuth?.session.session_id ?? null}
            >
              <GitHubActivityPanel
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              />
            </GitHubConnectionPanel>
          </SettingsGroup>
          <SettingsGroup anchor="forgejo">
            <ForgejoTitlePanel
              ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
              ownerSessionId={operatorAuth?.session.session_id ?? null}
            />
          </SettingsGroup>
          <SettingsGroup anchor="moltbook">
            <MoltbookConnectionPanel
              ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
              ownerSessionId={operatorAuth?.session.session_id ?? null}
            />
          </SettingsGroup>
          <SettingsGroup anchor="connectors">
            <ConnectorAccounts />
          </SettingsGroup>
          <SettingsGroup anchor="native">
            <DaemonStatus>
              <SelectedContextPairing ownerPrincipalId={operatorAuth?.session.principal_id} ownerSessionId={operatorAuth?.session.session_id}/>
            </DaemonStatus>
          </SettingsGroup>
          </>
          )}

          {activeSection === "model" && <ModelTab />}

          {activeSection === "automation" && (
          <>
          <SettingsGroup anchor="workflows">
            <WorkflowPanel />
          </SettingsGroup>
          <SettingsGroup anchor="guardian" title="Guardian">
            <SourceWatchPanel />
          </SettingsGroup>
          <SettingsGroup anchor="repo-sandbox">
            <RepoSandboxPanel />
          </SettingsGroup>
          <SettingsGroup anchor="agent-network">
            <AgentNetworkAllowListPanel />
          </SettingsGroup>
          {/* The screenshot folder and reports share one artifact-storage read (#1280 PR 3). */}
          <ArtifactStorageScope>{(storage) => (
          <>
          <SettingsGroup anchor="screenshot-folder">
            <ScreenshotFolderPanel storage={storage} />
          </SettingsGroup>
          <SettingsGroup anchor="background-jobs">
            <BackgroundInferencePanel />
          </SettingsGroup>
          <SettingsGroup anchor="reports" title="Reports">
            <ReportDeliveryPanel storage={storage} />
          </SettingsGroup>
          </>
          )}</ArtifactStorageScope>
          </>
          )}

          {activeSection === "extensions" && (
          <>
          <SettingsGroup anchor="skills">
            <div className="px-1">
              <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-1">
                Skills
              </div>
              {skills.length > 0 ? (
                <div className="border border-retro-text/10 rounded mb-1">
                  {skills.map((s) => (
                    <SkillRow
                      key={s.name}
                      skill={s}
                      onToggle={handleSkillToggle}
                    />
                  ))}
                </div>
              ) : (
                <div className="text-[9px] text-retro-text/30 mb-1 px-1">No skills loaded</div>
              )}
              <button
                onClick={handleSkillReload}
                className="text-[9px] text-retro-text/40 hover:text-retro-highlight px-1 py-0.5 uppercase tracking-wider"
              >
                Reload skills
              </button>
            </div>
          </SettingsGroup>
          <SettingsGroup anchor="discover">
            <div className="px-1">
              <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-1">
                Discover
              </div>
              {catalogItems.length > 0 ? (
                <div className="border border-retro-text/10 rounded mb-1">
                  {catalogItems.map((item) => (
                    <CatalogRow
                      key={item.catalog_id ?? `${item.type}:${item.name}`}
                      item={item}
                      onInstall={handleInstall}
                      installing={installing}
                    />
                  ))}
                </div>
              ) : (
                <div className="text-[9px] text-retro-text/30 mb-1 px-1">No catalog items available</div>
              )}
            </div>
          </SettingsGroup>
          <SettingsGroup anchor="mcp">
            <div className="px-1">
              <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-1">
                MCP Servers
              </div>
              {servers.length > 0 ? (
                <div className="border border-retro-text/10 rounded mb-1">
                  {servers.map((s) => (
                    <div key={s.name}>
                      <McpServerRow
                        server={s}
                        onToggle={handleToggle}
                        onRemove={handleRemove}
                        onTest={handleTest}
                        onSetup={setConfiguringServer}
                      />
                      {configuringServer?.name === s.name && (
                        <TokenConfigForm
                          server={s}
                          onClose={() => setConfiguringServer(null)}
                          onSaved={() => {
                            fetchServers();
                            useChatStore.getState().fetchToolRegistry();
                          }}
                        />
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="text-[9px] text-retro-text/30 mb-1 px-1">No servers configured</div>
              )}
              {testResult && (
                <div className="text-[9px] text-retro-highlight px-1 mb-1">{testResult}</div>
              )}
              <AddServerForm onAdd={() => {
                fetchServers();
                useChatStore.getState().fetchToolRegistry();
              }} />
            </div>
          </SettingsGroup>
          </>
          )}

          {activeSection === "diagnostics" && <DiagnosticsTab openAnchor={anchor?.elementId ?? null} />}

          </div>
          </SettingsAnchorTargetContext.Provider>

          <div className="flex-1" />
          <div className="text-[9px] text-retro-text/20 px-1 pb-1">
            Seraph v0.1
          </div>
        </div>
      </section>
    </div>
  );
}
