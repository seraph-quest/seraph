import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { DEFAULT_EDGE_STATUS, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  HostPlatform,
  McpHostSyncState,
  PixelIconName,
  SettingsSection,
  StarterPackAvailability,
  SttBackendMode,
  TalkKeyPreset,
  ThemeMode,
  VpnConnectivityState,
  type EdgeRuntimeStatus,
  type McpHostSyncStatus,
  type McpServerStatus,
  type MobilePairingSummary,
  type PluginsConfigServerEntry,
  type PluginsConfigStatus,
  type PluginsConfigValidationResult,
  type SkillDiagnosticsPayload,
  type SkillErrorItem,
  type SkillSourcePayload,
  type SkillSummary,
  type SkillValidationResult,
  type StarterPackItem,
  type VocabularyConfig,
  type VpnConnectivityStatus,
} from "../types";
import { humanizeError, humanizeToolName } from "../lib/humanErrors";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "../components/primitives";
import { DeviceMeshGrid } from "../components/DeviceMeshGrid";
import { AddCapabilityWizard } from "../components/AddCapabilityWizard";
import { SkillDiffReviewer } from "../components/SkillDiffReviewer";
import { SpecialistTeamPanel } from "../components/SpecialistTeamPanel";
import { SystemMapCanvas } from "../components/SystemMapCanvas";

export enum SystemSubTab {
  SystemMap = "system_map",
  NodesHardware = "nodes_hardware",
  StarterPacks = "starter_packs",
  McpTools = "mcp_tools",
  Skills = "skills",
  Specialists = "specialists",
}

const SYSTEM_SUBTABS: ReadonlyArray<{
  id: SystemSubTab;
  label: string;
  tabId: string;
  panelId: string;
  testId: string;
}> = [
  {
    id: SystemSubTab.SystemMap,
    label: "System Map",
    tabId: "system-tab-map",
    panelId: "system-panel-map",
    testId: "system-tab-map",
  },
  {
    id: SystemSubTab.NodesHardware,
    label: "Nodes & Hardware",
    tabId: "system-tab-nodes",
    panelId: "system-panel-nodes",
    testId: "system-tab-nodes",
  },
  {
    id: SystemSubTab.StarterPacks,
    label: "Starter Packs",
    tabId: "system-tab-starter-packs",
    panelId: "system-panel-starter-packs",
    testId: "system-tab-starter-packs",
  },
  {
    id: SystemSubTab.McpTools,
    label: "MCP & Tools",
    tabId: "system-tab-mcp",
    panelId: "system-panel-mcp",
    testId: "system-tab-mcp",
  },
  {
    id: SystemSubTab.Skills,
    label: "Skills",
    tabId: "system-tab-skills",
    panelId: "system-panel-skills",
    testId: "system-tab-skills",
  },
  {
    id: SystemSubTab.Specialists,
    label: "Specialists",
    tabId: "system-tab-specialists",
    panelId: "system-panel-specialists",
    testId: "system-tab-specialists",
  },
];

export interface ArmoryViewProps {
  bridge: SeraphHostBridge;
  currentTheme: ThemeMode;
  snapshot?: ChatSnapshot;
  pendingApprovalsCount?: number;
  initialSubTab?: SystemSubTab;
  requestedSubTab?: { tab: SystemSubTab; token: number; focusTarget?: string | null } | null;
  onRequestedSubTabConsumed?: (token: number) => void;
  onRunSetupWizard?: () => void;
  onScannedPairingInput?: (raw: string) => Promise<void> | void;
  onOpenSettings?: (section?: SettingsSection, focusTarget?: string) => void;
}

const STT_MODE_LABELS: Readonly<Record<SttBackendMode, string>> = {
  [SttBackendMode.WhisperKitAne]: "Fast On-Device (Mac)",
  [SttBackendMode.AppleSpeechOnDevice]: "Apple Speech (On-Device)",
  [SttBackendMode.JupyterRemoteWs]: "Seraph Server Voice",
};

const TALK_KEY_PRESETS: ReadonlyArray<TalkKeyPreset> = [
  TalkKeyPreset.OptionSpace,
  TalkKeyPreset.OptionS,
  TalkKeyPreset.OptionD,
  TalkKeyPreset.CtrlSpace,
  TalkKeyPreset.CmdShiftSpace,
  TalkKeyPreset.F5,
];

const SPECIAL_KEY_CODES: Record<string, string> = {
  Space: "Space",
  Tab: "Tab",
  Backquote: "Grave",
  Minus: "Minus",
  Equal: "Equal",
  BracketLeft: "BracketLeft",
  BracketRight: "BracketRight",
  Semicolon: "Semicolon",
  Quote: "Quote",
  Slash: "Slash",
};

function formatRecordedHotkey(event: KeyboardEvent): { spec?: string; error?: string } {
  const code = event.code;
  let keyToken: string | null = SPECIAL_KEY_CODES[code] ?? null;
  let isFunctionKey = false;

  if (!keyToken) {
    const letter = /^Key([A-Z])$/.exec(code);
    const digit = /^Digit([0-9])$/.exec(code);
    const fnKey = /^F([1-9]|1[0-2])$/.exec(code);
    if (letter) {
      keyToken = letter[1];
    } else if (digit) {
      keyToken = digit[1];
    } else if (fnKey) {
      keyToken = `F${fnKey[1]}`;
      isFunctionKey = true;
    }
  }

  if (!keyToken) {
    return {
      error: `Unsupported key "${event.code}". Use Space, Tab, A-Z, 0-9, F1-F12, or punctuation keys.`,
    };
  }

  const modifiers: string[] = [];
  if (event.altKey) modifiers.push("Option");
  if (event.ctrlKey) modifiers.push("Ctrl");
  if (event.metaKey) modifiers.push("Cmd");
  if (event.shiftKey) modifiers.push("Shift");

  if (!isFunctionKey && modifiers.length === 0) {
    return { error: "Include Option, Ctrl, Cmd, or Shift when binding non-function keys." };
  }

  return { spec: [...modifiers, keyToken].join("+") };
}

interface NormalizedPluginEntry {
  name: string;
  location?: string;
  enabled: boolean;
}

interface McpEditorDraft {
  originalName: string | null;
  name: string;
  enabled: boolean;
  transport: "streamable-http" | "stdio";
  location: "core" | "edge";
  description: string;
  url: string;
  command: string;
  cwd: string;
  allowLoopbackEdge: boolean;
  argsText: string;
  headersText: string;
  envText: string;
}

const DEFAULT_SKILL_TEMPLATE = `---
name: my-skill
description: Describe what this skill helps Seraph do.
requires_tools: []
user_invocable: true
---

Write clear step-by-step instructions for Seraph here.
`;

function formatKvMap(map?: Record<string, string>): string {
  if (!map) return "";
  return Object.entries(map)
    .map(([k, v]) => `${k}=${v}`)
    .join("\n");
}

function parseKvLines(text: string, label: string): { map: Record<string, string>; error?: string } {
  const map: Record<string, string> = {};
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    const eqIdx = line.indexOf("=");
    if (eqIdx <= 0) {
      return { map, error: `${label} entries must use KEY=VALUE format (invalid: "${line}").` };
    }
    const key = line.slice(0, eqIdx).trim();
    const val = line.slice(eqIdx + 1).trim();
    if (!key) {
      return { map, error: `${label} key cannot be empty.` };
    }
    map[key] = val;
  }
  return { map };
}

function emptyMcpDraft(): McpEditorDraft {
  return {
    originalName: null,
    name: "",
    enabled: true,
    transport: "streamable-http",
    location: "core",
    description: "",
    url: "",
    command: "",
    cwd: "",
    allowLoopbackEdge: false,
    argsText: "",
    headersText: "",
    envText: "",
  };
}

function draftFromEntry(name: string, entry: PluginsConfigServerEntry): McpEditorDraft {
  return {
    originalName: name,
    name,
    enabled: entry.enabled !== false,
    transport: entry.transport === "stdio" ? "stdio" : "streamable-http",
    location: entry.location === "edge" ? "edge" : "core",
    description: entry.description ?? "",
    url: entry.url ?? "",
    command: entry.command ?? "",
    cwd: entry.cwd ?? "",
    allowLoopbackEdge: Boolean(entry.allow_loopback_edge),
    argsText: (entry.args ?? []).join("\n"),
    headersText: formatKvMap(entry.headers),
    envText: formatKvMap(entry.env),
  };
}

function formatSkillErrors(errors: SkillErrorItem[]): string {
  return errors
    .map((err) => {
      if (typeof err === "string") return err;
      return err.file_path ? `${err.file_path}: ${err.message ?? "Invalid skill"}` : (err.message ?? "Invalid skill");
    })
    .join(" ");
}

function hostSyncTone(state?: string): BadgeTone {
  switch (state) {
    case McpHostSyncState.Connected:
      return BadgeTone.Ready;
    case McpHostSyncState.Reconnecting:
      return BadgeTone.Working;
    case McpHostSyncState.Degraded:
      return BadgeTone.Blocked;
    case McpHostSyncState.SeamClosed:
      return BadgeTone.NeedsYou;
    default:
      return BadgeTone.Off;
  }
}

const FORBIDDEN_MCP_KEYS: ReadonlySet<string> = new Set(["__proto__", "constructor", "prototype"]);

export function normalizeMcpServers(raw: unknown): Record<string, McpServerStatus> {
  if (!raw || typeof raw !== "object") {
    return {};
  }
  const normalized: Record<string, McpServerStatus> = {};
  if (Array.isArray(raw)) {
    raw.forEach((entry, index) => {
      if (!entry || typeof entry !== "object" || Array.isArray(entry)) return;
      const record = entry as McpServerStatus & { name?: unknown };
      const rawName = typeof record.name === "string" ? record.name.trim() : "";
      const baseKey = rawName && !FORBIDDEN_MCP_KEYS.has(rawName) ? rawName : `server-${index + 1}`;
      let key = baseKey;
      let suffix = 2;
      while (Object.prototype.hasOwnProperty.call(normalized, key)) {
        key = `${baseKey}-${suffix}`;
        suffix += 1;
      }
      normalized[key] = record;
    });
    return normalized;
  }
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (FORBIDDEN_MCP_KEYS.has(key)) continue;
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    normalized[key] = value as McpServerStatus;
  }
  return normalized;
}

function normalizeYamlPlugins(status: PluginsConfigStatus | null): NormalizedPluginEntry[] {
  const cfg = status?.config;
  if (!cfg) return [];
  if (cfg.mcp_servers && typeof cfg.mcp_servers === "object") {
    return Object.entries(cfg.mcp_servers).map(([name, entry]) => ({
      name,
      location: entry.location ?? (entry.command ? "edge/stdio" : entry.url ? "http" : undefined),
      enabled: entry.enabled !== false,
    }));
  }
  if (Array.isArray(cfg.plugins)) {
    return cfg.plugins.map((plugin) => ({
      name: plugin.name,
      location: plugin.location,
      enabled: plugin.enabled !== false,
    }));
  }
  return [];
}

export function ArmoryView({
  bridge,
  currentTheme,
  snapshot,
  pendingApprovalsCount,
  initialSubTab,
  requestedSubTab,
  onRequestedSubTabConsumed,
  onRunSetupWizard,
  onScannedPairingInput,
  onOpenSettings,
}: ArmoryViewProps) {
  const [subTab, setSubTab] = useState<SystemSubTab>(
    requestedSubTab?.tab ?? initialSubTab ?? SystemSubTab.NodesHardware,
  );
  const lastRequestedTokenRef = useRef<number | null>(requestedSubTab?.token ?? null);
  const tabRefs = useRef<Partial<Record<SystemSubTab, HTMLButtonElement | null>>>({});
  useEffect(() => {
    if (!requestedSubTab) return;
    if (lastRequestedTokenRef.current === requestedSubTab.token) return;
    lastRequestedTokenRef.current = requestedSubTab.token;
    setSubTab(requestedSubTab.tab);
    onRequestedSubTabConsumed?.(requestedSubTab.token);
  }, [requestedSubTab, onRequestedSubTabConsumed]);
  const handleSubTabKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const currentIdx = SYSTEM_SUBTABS.findIndex((tab) => tab.id === subTab);
    const delta = event.key === "ArrowRight" ? 1 : -1;
    const nextTab = SYSTEM_SUBTABS[(currentIdx + delta + SYSTEM_SUBTABS.length) % SYSTEM_SUBTABS.length].id;
    setSubTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  };
  const [servers, setServers] = useState<Record<string, McpServerStatus>>({});
  const [pluginsConfig, setPluginsConfig] = useState<PluginsConfigStatus | null>(null);
  const [hostSyncStatus, setHostSyncStatus] = useState<McpHostSyncStatus | null>(null);
  const [skills, setSkills] = useState<SkillSummary[]>([]);
  const [skillErrors, setSkillErrors] = useState<Array<{ file_path?: string; message: string; phase?: string }>>([]);
  const [mcpDraft, setMcpDraft] = useState<McpEditorDraft | null>(null);
  const [mcpValidation, setMcpValidation] = useState<PluginsConfigValidationResult | null>(null);
  const [mcpBusy, setMcpBusy] = useState(false);
  const [mcpConflict, setMcpConflict] = useState(false);
  const [skillDraftOpen, setSkillDraftOpen] = useState(false);
  const [skillFileName, setSkillFileName] = useState("");
  const [skillContent, setSkillContent] = useState(DEFAULT_SKILL_TEMPLATE);
  const [skillValidation, setSkillValidation] = useState<SkillValidationResult | null>(null);
  const [skillBusy, setSkillBusy] = useState(false);
  const [edgeStatus, setEdgeStatus] = useState<EdgeRuntimeStatus>(DEFAULT_EDGE_STATUS);
  const [vocabText, setVocabText] = useState("");
  const [vocabReplacements, setVocabReplacements] = useState<Record<string, string>>({});
  const [backendOriginDraft, setBackendOriginDraft] = useState("");
  const [loginPassword, setLoginPassword] = useState("");
  const [recordingHotkey, setRecordingHotkey] = useState(false);
  const [pairingSummary, setPairingSummary] = useState<MobilePairingSummary>({
    configured: false,
    origin: null,
    pairing_id_prefix: null,
  });
  const [pairingJsonDraft, setPairingJsonDraft] = useState("");
  const [manualPairingOpen, setManualPairingOpen] = useState(false);
  const [vpnStatus, setVpnStatus] = useState<VpnConnectivityStatus | null>(null);
  const [reminderEnabled, setReminderEnabled] = useState(false);
  const [isMobilePaired, setIsMobilePaired] = useState(false);
  const [pairingChecked, setPairingChecked] = useState(() => !bridge.getMobilePairingStatus);
  const [addCapabilityOpen, setAddCapabilityOpen] = useState(false);
  useEffect(() => {
    setPairingChecked(!bridge.getMobilePairingStatus);
  }, [bridge]);
  const [starterPacks, setStarterPacks] = useState<StarterPackItem[]>([]);
  const [starterPackBusyName, setStarterPackBusyName] = useState<string | null>(null);
  const [starterPackMessage, setStarterPackMessage] = useState<string | null>(null);
  const [starterPackError, setStarterPackError] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const loadArmory = useCallback(async (options?: { preserveStatus?: boolean }) => {
    if (!options?.preserveStatus) {
      setStatusMessage(null);
    }
    if (bridge.getEdgeStatus) {
      try {
        const status = await bridge.getEdgeStatus();
        setEdgeStatus(status);
        setBackendOriginDraft(status.backendOrigin ?? "");
      } catch {
        // Non-fatal local edge status read failure.
      }
    }
    let pairedNow = false;
    if (bridge.getMobilePairingStatus) {
      try {
        const pairing = await bridge.getMobilePairingStatus();
        setPairingSummary(pairing);
        pairedNow = Boolean(pairing?.configured);
      } catch {
        // Fail closed on non-web hosts when pairing status cannot be verified.
        pairedNow = bridge.platform !== HostPlatform.Web;
      }
    }
    setIsMobilePaired(pairedNow);
    setPairingChecked(true);
    if (bridge.refreshVpnConnectivity) {
      try {
        const vpn = await bridge.refreshVpnConnectivity();
        setVpnStatus(vpn);
      } catch {
        // Non-fatal VPN probe failure.
      }
    }
    if (bridge.getVocabulary) {
      try {
        const vocab: VocabularyConfig = await bridge.getVocabulary();
        setVocabText(vocab.terms.join("\n"));
        setVocabReplacements(vocab.replacements ?? {});
      } catch {
        // Non-fatal local vocabulary read failure.
      }
    }
    if (pairedNow) {
      setStarterPacks([]);
      setStarterPackMessage(null);
      setStarterPackError(false);
      if (!options?.preserveStatus) {
        setStatusMessage(
          "MCP server and skill management are available on desktop/web; mobile pairing and voice settings are active below.",
        );
      }
      return;
    }
    const results = await Promise.allSettled([
      bridge.apiFetch("/api/mcp/servers", { cache: "no-store" }),
      bridge.apiFetch("/api/mcp/plugins-config", { cache: "no-store" }),
      bridge.apiFetch("/api/skills", { cache: "no-store" }),
      bridge.apiFetch("/api/skills/diagnostics", { cache: "no-store" }),
      bridge.apiFetch("/api/capabilities/overview", { cache: "no-store" }),
    ]);
    const [srvRes, cfgRes, skillsRes, diagRes, capRes] = results;
    if (results.every((r) => r.status === "rejected")) {
      setStatusMessage("Remote backend MCP status unavailable (sign in or check host connection).");
      return;
    }
    const srvResp = srvRes.status === "fulfilled" ? srvRes.value : null;
    const cfgResp = cfgRes.status === "fulfilled" ? cfgRes.value : null;
    const skillsResp = skillsRes.status === "fulfilled" ? skillsRes.value : null;
    const diagResp = diagRes.status === "fulfilled" ? diagRes.value : null;
    const capResp = capRes.status === "fulfilled" ? capRes.value : null;
    if (capResp?.ok) {
      const capPayload = (await capResp.json().catch(() => null)) as { starter_packs?: unknown } | null;
      if (capPayload && Array.isArray(capPayload.starter_packs)) {
        setStarterPacks(capPayload.starter_packs as StarterPackItem[]);
      }
    }
    if (
      srvResp?.status === 401
      || srvResp?.status === 403
      || cfgResp?.status === 401
      || cfgResp?.status === 403
      || capResp?.status === 401
      || capResp?.status === 403
    ) {
      setStatusMessage("Operator sign-in required for remote backend.");
    } else if (srvResp?.ok) {
      const data = (await srvResp.json().catch(() => null)) as { servers?: unknown } | null;
      setServers(normalizeMcpServers(data?.servers));
    }
    if (cfgResp?.ok) {
      const parsed = (await cfgResp.json()) as PluginsConfigStatus;
      setPluginsConfig(parsed);
      if (parsed.sync_status) {
        setHostSyncStatus(parsed.sync_status);
      } else {
        try {
          const hsResp = await bridge.apiFetch("/api/mcp/host-status", { cache: "no-store" });
          if (hsResp.ok) {
            setHostSyncStatus((await hsResp.json()) as McpHostSyncStatus);
          }
        } catch {
          // Non-fatal fallback host-status check failure.
        }
      }
    }
    if (diagResp?.ok) {
      const diag = (await diagResp.json()) as Partial<SkillDiagnosticsPayload>;
      if (Array.isArray(diag.skills)) {
        setSkills(diag.skills);
      }
      setSkillErrors(Array.isArray(diag.load_errors) ? diag.load_errors : []);
    } else if (skillsResp?.ok) {
      const data: unknown = await skillsResp.json();
      if (Array.isArray(data)) {
        setSkills(data as SkillSummary[]);
      } else if (data && typeof data === "object" && Array.isArray((data as { skills?: unknown }).skills)) {
        setSkills((data as { skills: SkillSummary[] }).skills);
      }
      setSkillErrors([]);
    }
  }, [bridge]);

  useEffect(() => {
    void loadArmory();
    if (typeof window === "undefined") return;
    const onConfigChanged = () => {
      if (!bridge.getEdgeStatus) return;
      void bridge.getEdgeStatus().then(
        (status) => setEdgeStatus(status),
        () => {},
      );
    };
    window.addEventListener("seraph:config-changed", onConfigChanged);
    return () => window.removeEventListener("seraph:config-changed", onConfigChanged);
  }, [bridge, loadArmory]);

  useEffect(() => {
    setBackendOriginDraft(edgeStatus.backendOrigin ?? "");
  }, [edgeStatus.backendOrigin]);

  const handleReloadMcp = async () => {
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/mcp/reload", { method: "POST" });
      setStatusMessage(resp.ok ? "Reloaded plugin host." : `MCP reload failed (${resp.status}).`);
      await loadArmory({ preserveStatus: true });
    } catch {
      setStatusMessage("MCP reload failed due to a network error.");
    }
  };

  const handleReloadSkills = async () => {
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/skills/reload", { method: "POST" });
      setStatusMessage(resp.ok ? "Skills reloaded." : `Skill reload failed (${resp.status}).`);
      await loadArmory({ preserveStatus: true });
    } catch {
      setStatusMessage("Skill reload failed due to a network error.");
    }
  };

  const buildNextPluginsConfig = (draft: McpEditorDraft): { config?: PluginsConfigStatus["config"]; error?: string } => {
    const cleanName = draft.name.trim();
    if (!cleanName) {
      return { error: "Server name is required." };
    }
    const headersParsed = parseKvLines(draft.headersText, "Headers");
    if (headersParsed.error) return { error: headersParsed.error };
    const envParsed = parseKvLines(draft.envText, "Env");
    if (envParsed.error) return { error: envParsed.error };
    const baseCfg = pluginsConfig?.config ?? { version: 1, mcp_servers: {} };
    const nextServers: Record<string, PluginsConfigServerEntry> = { ...(baseCfg.mcp_servers ?? {}) };
    const prior = draft.originalName ? nextServers[draft.originalName] : nextServers[cleanName];
    if (draft.originalName && draft.originalName !== cleanName) {
      delete nextServers[draft.originalName];
    }
    const entry: PluginsConfigServerEntry = {
      ...(prior ?? {}),
      enabled: draft.enabled,
      transport: draft.transport,
      location: draft.location,
      description: draft.description.trim() || null,
      url: draft.transport === "streamable-http" ? draft.url.trim() || null : null,
      command: draft.transport === "stdio" ? draft.command.trim() || null : null,
      cwd: draft.transport === "stdio" ? draft.cwd.trim() || null : null,
      allow_loopback_edge: draft.allowLoopbackEdge,
      args: draft.argsText
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean),
      headers: headersParsed.map,
      env: envParsed.map,
    };
    nextServers[cleanName] = entry;
    return {
      config: {
        version: baseCfg.version ?? 1,
        mcp_servers: nextServers,
        skills: baseCfg.skills ?? { dirs: [] },
        site_policy: baseCfg.site_policy ?? {},
      },
    };
  };

  const handleValidateMcpDraft = async () => {
    if (!mcpDraft) return;
    setMcpValidation(null);
    setMcpConflict(false);
    const built = buildNextPluginsConfig(mcpDraft);
    if (built.error || !built.config) {
      setMcpValidation({ valid: false, issues: [built.error ?? "Invalid configuration."], warnings: [] });
      return;
    }
    setMcpBusy(true);
    try {
      const resp = await bridge.apiFetch("/api/mcp/plugins-config/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ config: built.config }),
      });
      if (!resp.ok) {
        setMcpValidation({ valid: false, issues: [`Validation failed (HTTP ${resp.status}).`], warnings: [] });
        return;
      }
      setMcpValidation((await resp.json()) as PluginsConfigValidationResult);
    } catch {
      setMcpValidation({ valid: false, issues: ["Validation failed due to a network error."], warnings: [] });
    } finally {
      setMcpBusy(false);
    }
  };

  const handleSaveMcpConfig = async (overrideConfig?: PluginsConfigStatus["config"]) => {
    const nextConfig = overrideConfig ?? (mcpDraft ? buildNextPluginsConfig(mcpDraft).config : undefined);
    if (!overrideConfig && mcpDraft) {
      const built = buildNextPluginsConfig(mcpDraft);
      if (built.error || !built.config) {
        setMcpValidation({ valid: false, issues: [built.error ?? "Invalid configuration."], warnings: [] });
        return;
      }
    }
    if (!nextConfig) return;
    setMcpBusy(true);
    setMcpConflict(false);
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/mcp/plugins-config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_revision: pluginsConfig?.revision ?? "missing",
          config: nextConfig,
        }),
      });
      if (resp.status === 409) {
        setMcpConflict(true);
        setStatusMessage("Plugin config changed on disk. Reload and reapply your edit.");
        return;
      }
      if (!resp.ok) {
        const body = (await resp.json().catch(() => ({}))) as {
          detail?: { issues?: string[]; warnings?: string[] } | string;
        };
        const issues =
          typeof body.detail === "object" && Array.isArray(body.detail?.issues)
            ? body.detail.issues
            : [typeof body.detail === "string" ? body.detail : `Save failed (HTTP ${resp.status}).`];
        setMcpValidation({ valid: false, issues, warnings: [] });
        return;
      }
      const savedPayload = (await resp.json().catch(() => ({}))) as {
        sync_result?: { synced?: boolean; state?: string; error?: string | null } | null;
      };
      setMcpDraft(null);
      setMcpValidation(null);
      if (savedPayload.sync_result && savedPayload.sync_result.synced === false) {
        setStatusMessage(
          `Saved plugin configuration (host resync pending: ${savedPayload.sync_result.state ?? "unavailable"}).`,
        );
      } else {
        setStatusMessage("Saved plugin configuration.");
      }
      await loadArmory({ preserveStatus: true });
    } catch {
      setStatusMessage("Failed saving plugin configuration due to a network error.");
    } finally {
      setMcpBusy(false);
    }
  };

  const handleRemoveYamlServer = async (name: string) => {
    const baseCfg = pluginsConfig?.config;
    if (!baseCfg?.mcp_servers || !(name in baseCfg.mcp_servers)) return;
    const nextServers = { ...baseCfg.mcp_servers };
    delete nextServers[name];
    await handleSaveMcpConfig({
      version: baseCfg.version ?? 1,
      mcp_servers: nextServers,
      skills: baseCfg.skills ?? { dirs: [] },
      site_policy: baseCfg.site_policy ?? {},
    });
  };

  const handleToggleSkill = async (skill: SkillSummary) => {
    setSkillBusy(true);
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch(`/api/skills/${encodeURIComponent(skill.name)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !skill.enabled }),
      });
      if (!resp.ok) {
        setStatusMessage(`Failed updating skill '${skill.name}' (${resp.status}).`);
        return;
      }
      setStatusMessage(`${!skill.enabled ? "Enabled" : "Disabled"} skill '${skill.name}'.`);
      await loadArmory({ preserveStatus: true });
    } catch {
      setStatusMessage(`Failed updating skill '${skill.name}' due to a network error.`);
    } finally {
      setSkillBusy(false);
    }
  };

  const handleEditSkill = async (name: string) => {
    setSkillBusy(true);
    setSkillValidation(null);
    try {
      const resp = await bridge.apiFetch(`/api/skills/${encodeURIComponent(name)}/source`, { cache: "no-store" });
      if (!resp.ok) {
        setStatusMessage(`Failed loading skill '${name}' source (${resp.status}).`);
        return;
      }
      const data = (await resp.json()) as SkillSourcePayload;
      const baseFile = data.file_path?.split("/").pop() ?? `${name}.md`;
      setSkillFileName(baseFile);
      setSkillContent(data.content ?? "");
      setSkillValidation({
        valid: Boolean(data.valid),
        errors: Array.isArray(data.errors) ? data.errors : [],
        runtime_ready: data.runtime_ready,
        missing_tools: data.missing_tools,
      });
      setSkillDraftOpen(true);
    } catch {
      setStatusMessage(`Failed loading skill '${name}' source due to a network error.`);
    } finally {
      setSkillBusy(false);
    }
  };

  const handleValidateSkill = async () => {
    setSkillBusy(true);
    try {
      const resp = await bridge.apiFetch("/api/skills/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: skillContent, file_name: skillFileName.trim() || null }),
      });
      if (!resp.ok) {
        setSkillValidation({ valid: false, errors: [`Validation failed (HTTP ${resp.status}).`] });
        return;
      }
      setSkillValidation((await resp.json()) as SkillValidationResult);
    } catch {
      setSkillValidation({ valid: false, errors: ["Validation failed due to a network error."] });
    } finally {
      setSkillBusy(false);
    }
  };

  const handleSaveSkill = async () => {
    setSkillBusy(true);
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/skills/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: skillContent, file_name: skillFileName.trim() || null }),
      });
      if (!resp.ok) {
        const body = (await resp.json().catch(() => ({}))) as {
          detail?: { errors?: SkillErrorItem[]; message?: string } | string;
        };
        const errors: SkillErrorItem[] =
          typeof body.detail === "object" && Array.isArray(body.detail?.errors)
            ? body.detail.errors
            : [typeof body.detail === "string" ? body.detail : `Save failed (HTTP ${resp.status}).`];
        setSkillValidation({ valid: false, errors });
        return;
      }
      setStatusMessage("Saved skill and reloaded workspace skills.");
      setSkillDraftOpen(false);
      setSkillValidation(null);
      await loadArmory({ preserveStatus: true });
    } catch {
      setStatusMessage("Failed saving skill due to a network error.");
    } finally {
      setSkillBusy(false);
    }
  };

  const handleRefreshVpn = async () => {
    if (!bridge.refreshVpnConnectivity) return;
    try {
      const next = await bridge.refreshVpnConnectivity();
      setVpnStatus(next ?? bridge.getSnapshot().vpnStatus ?? null);
    } catch {
      setVpnStatus(bridge.getSnapshot().vpnStatus ?? null);
    }
  };

  const handleSaveVocabulary = async () => {
    if (!bridge.saveVocabulary) return;
    setStatusMessage(null);
    const terms = vocabText
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    try {
      await bridge.saveVocabulary({ terms, replacements: vocabReplacements });
      setStatusMessage(`Saved ${terms.length} vocabulary term(s).`);
    } catch {
      setStatusMessage("Failed to save custom speech vocabulary.");
    }
  };

  const handleActivateStarterPack = async (pack: StarterPackItem) => {
    if (starterPackBusyName || isMobilePaired) return;
    setStarterPackBusyName(pack.name);
    setStarterPackMessage(null);
    setStarterPackError(false);
    try {
      const resp = await bridge.apiFetch(
        `/api/capabilities/starter-packs/${encodeURIComponent(pack.name)}/activate`,
        { method: "POST" },
      );
      if (!resp.ok) {
        setStarterPackError(true);
        const payload = (await resp.json().catch(() => ({}))) as { detail?: unknown };
        const detail = payload.detail;
        if (detail && typeof detail === "object") {
          const obj = detail as {
            type?: unknown;
            code?: unknown;
            message?: unknown;
            approval_id?: unknown;
          };
          const detailType = typeof obj.type === "string" ? obj.type : undefined;
          const detailCode = typeof obj.code === "string" ? obj.code : undefined;
          const detailMessage = typeof obj.message === "string" ? obj.message.trim() : "";
          if (detailType === "approval_required" || detailCode === "approval_required") {
            const cleanMessage = detailMessage.replace(/\s+/g, " ");
            setStarterPackMessage(
              cleanMessage
                ? `Approval required before activating ${pack.label}: ${cleanMessage}`
                : `Approval required before activating ${pack.label}. Review the pending request in Sanctum, then try again.`,
            );
            return;
          }
          const fallbackRaw = detailMessage || detailCode || `Starter pack activation failed (HTTP ${resp.status}).`;
          setStarterPackMessage(humanizeError(fallbackRaw, resp.status).summary);
          return;
        }
        const raw =
          typeof detail === "string"
            ? detail
            : `Starter pack activation failed (HTTP ${resp.status}).`;
        setStarterPackMessage(humanizeError(raw, resp.status).summary);
        return;
      }
      const result = (await resp.json().catch(() => null)) as {
        overview?: { starter_packs?: StarterPackItem[] };
        status?: string;
        blocked_reasons?: string[];
      } | null;
      if (result?.overview && Array.isArray(result.overview.starter_packs)) {
        setStarterPacks(result.overview.starter_packs);
      }
      const updated = result?.overview?.starter_packs?.find((p) => p.name === pack.name);
      if (updated?.availability === StarterPackAvailability.Ready) {
        setStarterPackMessage(`${pack.label} is ready.`);
      } else if (updated?.availability === StarterPackAvailability.Partial) {
        const missing = updated.missing_install_items ?? [];
        setStarterPackMessage(
          missing.length > 0
            ? `${pack.label} partially enabled. Still needs setup/approval: ${missing.map(humanizeToolName).join(", ")}.`
            : `${pack.label} is partially enabled — check blocked items below.`,
        );
      } else {
        setStarterPackMessage(
          `${pack.label} still needs setup or approval before everything can run.`,
        );
      }
    } catch {
      setStarterPackError(true);
      setStarterPackMessage("Could not activate starter pack due to a network error.");
    } finally {
      setStarterPackBusyName(null);
    }
  };

  const handleSttModeChange = async (mode: SttBackendMode) => {
    if (!bridge.updateHudConfig) return;
    setStatusMessage(null);
    try {
      const updated = await bridge.updateHudConfig({ sttMode: mode });
      setEdgeStatus(updated);
      setStatusMessage(`Speech recognition engine updated to ${STT_MODE_LABELS[mode]}.`);
    } catch {
      setStatusMessage("Failed to update speech recognition mode.");
    }
  };

  const handleHotkeyChange = useCallback(
    async (hotkey: string) => {
      if (!bridge.updateHudConfig || !hotkey.trim()) return;
      setStatusMessage(null);
      try {
        const updated = await bridge.updateHudConfig({ hotkey });
        setEdgeStatus(updated);
        setStatusMessage(`Talk key updated to ${updated.hotkey}.`);
      } catch (err) {
        setStatusMessage(err instanceof Error ? err.message : "Failed to update talk key.");
      }
    },
    [bridge],
  );

  useEffect(() => {
    if (!recordingHotkey || typeof window === "undefined") return;
    const onKeyDown = (event: KeyboardEvent) => {
      event.preventDefault();
      event.stopPropagation();
      if (event.key === "Escape") {
        setRecordingHotkey(false);
        setStatusMessage("Talk-key capture cancelled.");
        return;
      }
      if (
        event.key === "Shift"
        || event.key === "Control"
        || event.key === "Alt"
        || event.key === "Meta"
      ) {
        return;
      }
      const parsed = formatRecordedHotkey(event);
      if (parsed.error) {
        setStatusMessage(parsed.error);
        return;
      }
      if (parsed.spec) {
        setRecordingHotkey(false);
        void handleHotkeyChange(parsed.spec);
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [handleHotkeyChange, recordingHotkey]);

  const handleRestartEdgeBridge = async () => {
    if (!bridge.reloadEdgeMcpBridge) return;
    setStatusMessage(null);
    try {
      await bridge.reloadEdgeMcpBridge();
      await loadArmory();
      setStatusMessage("Restarted local edge MCP bridge.");
    } catch {
      setStatusMessage("Failed to restart edge MCP bridge.");
    }
  };

  const handleBackendOriginSave = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = backendOriginDraft.trim();
    if (!bridge.updateHudConfig || !trimmed) return;
    setStatusMessage(null);
    try {
      const updated = await bridge.updateHudConfig({ backendOrigin: trimmed });
      setEdgeStatus(updated);
      setBackendOriginDraft(updated.backendOrigin);
      await bridge.refreshRuntimeStatus();
      await loadArmory();
      setStatusMessage(`Backend host updated to ${updated.backendOrigin}.`);
    } catch (err) {
      setStatusMessage(err instanceof Error ? err.message : "Failed to save backend host URL.");
    }
  };

  const handleDesktopLogin = async (event: FormEvent) => {
    event.preventDefault();
    if (!bridge.desktopLogin || !loginPassword) return;
    setStatusMessage(null);
    try {
      const ok = await bridge.desktopLogin(loginPassword);
      setLoginPassword("");
      setStatusMessage(ok ? "Signed in to Seraph backend." : "Invalid operator password.");
      if (ok) {
        await bridge.refreshRuntimeStatus();
        await loadArmory();
      }
    } catch {
      setStatusMessage("Operator sign-in failed.");
    }
  };

  const handleSaveMobilePairing = async (event: FormEvent) => {
    event.preventDefault();
    const raw = pairingJsonDraft.trim();
    if (!bridge.saveMobilePairing || !raw) return;
    setStatusMessage(null);
    try {
      const saved = await bridge.saveMobilePairing(raw);
      setPairingSummary(saved);
      setIsMobilePaired(Boolean(saved?.configured));
      setPairingJsonDraft("");
      setStatusMessage(`Paired with ${saved.origin ?? "Seraph host"}.`);
      await handleRefreshVpn();
    } catch (err) {
      setStatusMessage(err instanceof Error ? err.message : "Invalid Tailscale pairing JSON.");
    }
  };

  const handleClearMobilePairing = async () => {
    if (!bridge.clearMobilePairing) return;
    setStatusMessage(null);
    try {
      await bridge.clearMobilePairing();
      setPairingSummary({ configured: false, origin: null, pairing_id_prefix: null });
      setIsMobilePaired(false);
      setStatusMessage("Cleared Tailscale mobile pairing.");
    } catch {
      setStatusMessage("Failed clearing Tailscale mobile pairing.");
    }
  };

  const handleScanPairingQr = async () => {
    if (!bridge.scanIosPairingQr) return;
    setStatusMessage(null);
    try {
      const scanned = await bridge.scanIosPairingQr();
      if (!scanned) return;
      if (onScannedPairingInput) {
        await onScannedPairingInput(scanned);
        return;
      }
      if (bridge.previewMobilePairingInput) {
        await bridge.previewMobilePairingInput(scanned);
      }
      setPairingJsonDraft(scanned);
      setManualPairingOpen(true);
      setStatusMessage("QR code scanned — review and click Save Pairing to confirm.");
    } catch (err) {
      setStatusMessage(err instanceof Error ? err.message : "Could not scan pairing QR code.");
    }
  };

  const handleToggleReminder = async () => {
    if (!bridge.scheduleLocalReminder) return;
    const next = !reminderEnabled;
    try {
      const ok = await bridge.scheduleLocalReminder(9, 0, next);
      if (ok) {
        setReminderEnabled(next);
        setStatusMessage(
          next
            ? "Scheduled 09:00 local iOS check-in reminder (no APNs push)."
            : "Disabled local iOS check-in reminder.",
        );
      }
    } catch {
      setStatusMessage("Failed updating local reminder schedule.");
    }
  };

  const serverEntries = Object.entries(servers);
  const yamlPlugins = normalizeYamlPlugins(pluginsConfig);

  return (
    <div className="px-armory-shell" data-testid="armory-view">
      <div className="px-sysmap-subtabs" role="tablist" aria-label="System sections">
        {SYSTEM_SUBTABS.map((tab) => (
          <button
            key={tab.id}
            ref={(el) => {
              tabRefs.current[tab.id] = el;
            }}
            id={tab.tabId}
            type="button"
            role="tab"
            data-testid={tab.testId}
            aria-selected={subTab === tab.id}
            aria-controls={tab.panelId}
            tabIndex={subTab === tab.id ? 0 : -1}
            className="px-sysmap-subtab"
            onClick={() => setSubTab(tab.id)}
            onKeyDown={handleSubTabKeyDown}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {subTab === SystemSubTab.SystemMap ? (
        <div
          id="system-panel-map"
          role="tabpanel"
          aria-labelledby="system-tab-map"
          className="px-armory-panel"
        >
          <SystemMapCanvas
            bridge={bridge}
            snapshot={snapshot}
            pendingApprovalsCount={pendingApprovalsCount}
            onOpenControls={() => setSubTab(SystemSubTab.NodesHardware)}
            onOpenSettings={
              onOpenSettings
                ?? (bridge.openSettings
                  ? (section, focusTarget) => bridge.openSettings?.(section, focusTarget)
                  : undefined)
            }
          />
        </div>
      ) : null}

      {subTab === SystemSubTab.McpTools ? (
      <div
        id="system-panel-mcp"
        role="tabpanel"
        aria-labelledby="system-tab-mcp"
        className="px-armory-panel"
      >
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h2 className="px-title">System · MCP & Plugins</h2>
          <div className="px-row-gap">
            <PixelButton variant={ButtonVariant.Secondary} disabled={isMobilePaired} onClick={() => void handleReloadMcp()}>
              <PixelIcon name={PixelIconName.Refresh} />
              <span>Reload MCP</span>
            </PixelButton>
            {bridge.openSettings ? (
              <PixelButton variant={ButtonVariant.Primary} onClick={() => bridge.openSettings?.()}>
                <PixelIcon name={PixelIconName.Settings} />
                <span>Settings</span>
              </PixelButton>
            ) : null}
          </div>
        </div>
        {statusMessage ? <div className="px-muted">{statusMessage}</div> : null}

        <div className="px-row-gap">
          <span className="px-label">Theme:</span>
          <PixelButton
            variant={currentTheme === ThemeMode.Paper ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(ThemeMode.Paper)}
          >
            <span>Marble</span>
          </PixelButton>
          <PixelButton
            variant={currentTheme === ThemeMode.Night ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(ThemeMode.Night)}
          >
            <span>Obsidian</span>
          </PixelButton>
          <PixelButton
            variant={currentTheme === ThemeMode.System ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(ThemeMode.System)}
          >
            <span>System</span>
          </PixelButton>
        </div>

        <div className="px-row-between">
          <div className="px-row-gap">
            <div className="px-label">Configured Plugins ({yamlPlugins.length})</div>
            {hostSyncStatus ? (
              <span data-testid="mcp-host-sync-badge">
                <PixelBadge tone={hostSyncTone(hostSyncStatus.state)}>
                  Host: {hostSyncStatus.state}
                </PixelBadge>
              </span>
            ) : null}
          </div>
          {!isMobilePaired ? (
            <PixelButton
              variant={ButtonVariant.Primary}
              onClick={() => {
                setMcpDraft(emptyMcpDraft());
                setMcpValidation(null);
                setMcpConflict(false);
              }}
            >
              <PixelIcon name={PixelIconName.Plus} />
              <span>Add Server</span>
            </PixelButton>
          ) : null}
        </div>
        {mcpConflict ? (
          <div className="px-row-gap">
            <span className="px-muted">Revision conflict detected.</span>
            <PixelButton
              variant={ButtonVariant.Secondary}
              onClick={() => {
                setMcpConflict(false);
                void loadArmory();
              }}
            >
              <span>Reload Config</span>
            </PixelButton>
          </div>
        ) : null}
        {mcpDraft && !isMobilePaired ? (
          <div className="px-editor-card" data-testid="mcp-server-editor">
            <div className="px-row-between">
              <strong>{mcpDraft.originalName ? `Edit ${mcpDraft.originalName}` : "New MCP Server"}</strong>
              <PixelButton variant={ButtonVariant.Ghost} onClick={() => setMcpDraft(null)}>
                <span>Cancel</span>
              </PixelButton>
            </div>
            <div className="px-editor-grid">
              <label className="px-form-row">
                <span className="px-label">Name</span>
                <input
                  className="px-input"
                  aria-label="MCP Server Name"
                  disabled={Boolean(mcpDraft.originalName)}
                  value={mcpDraft.name}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, name: e.target.value })}
                />
              </label>
              <label className="px-form-row">
                <span className="px-label">Transport</span>
                <select
                  className="px-select"
                  aria-label="MCP Transport"
                  value={mcpDraft.transport}
                  onChange={(e) =>
                    setMcpDraft({
                      ...mcpDraft,
                      transport: e.target.value === "stdio" ? "stdio" : "streamable-http",
                    })
                  }
                >
                  <option value="streamable-http">streamable-http</option>
                  <option value="stdio">stdio</option>
                </select>
              </label>
              <label className="px-form-row">
                <span className="px-label">Location</span>
                <select
                  className="px-select"
                  aria-label="MCP Location"
                  value={mcpDraft.location}
                  onChange={(e) =>
                    setMcpDraft({
                      ...mcpDraft,
                      location: e.target.value === "edge" ? "edge" : "core",
                    })
                  }
                >
                  <option value="core">core</option>
                  <option value="edge">edge</option>
                </select>
              </label>
            </div>
            <label className="px-form-row">
              <span className="px-label">Description</span>
              <input
                className="px-input"
                aria-label="MCP Description"
                value={mcpDraft.description}
                onChange={(e) => setMcpDraft({ ...mcpDraft, description: e.target.value })}
              />
            </label>
            {mcpDraft.transport === "streamable-http" ? (
              <label className="px-form-row">
                <span className="px-label">URL</span>
                <input
                  className="px-input"
                  aria-label="MCP Server URL"
                  placeholder="https://example.com/mcp"
                  value={mcpDraft.url}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, url: e.target.value })}
                />
              </label>
            ) : (
              <div className="px-editor-grid">
                <label className="px-form-row">
                  <span className="px-label">Command</span>
                  <input
                    className="px-input"
                    aria-label="MCP Command"
                    value={mcpDraft.command}
                    onChange={(e) => setMcpDraft({ ...mcpDraft, command: e.target.value })}
                  />
                </label>
                <label className="px-form-row">
                  <span className="px-label">Working Dir (optional)</span>
                  <input
                    className="px-input"
                    aria-label="MCP CWD"
                    value={mcpDraft.cwd}
                    onChange={(e) => setMcpDraft({ ...mcpDraft, cwd: e.target.value })}
                  />
                </label>
              </div>
            )}
            <div className="px-editor-grid">
              <label className="px-form-row">
                <span className="px-label">Args (one per line)</span>
                <textarea
                  className="px-textarea"
                  rows={2}
                  aria-label="MCP Args"
                  value={mcpDraft.argsText}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, argsText: e.target.value })}
                />
              </label>
              <label className="px-form-row">
                <span className="px-label">Headers (KEY=VALUE)</span>
                <textarea
                  className="px-textarea"
                  rows={2}
                  aria-label="MCP Headers"
                  value={mcpDraft.headersText}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, headersText: e.target.value })}
                />
              </label>
              <label className="px-form-row">
                <span className="px-label">Env (KEY=VALUE)</span>
                <textarea
                  className="px-textarea"
                  rows={2}
                  aria-label="MCP Env"
                  value={mcpDraft.envText}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, envText: e.target.value })}
                />
              </label>
            </div>
            <div className="px-muted">
              Secrets must use {"${ENV_VAR}"} or {"${vault:key}"}; untouched [REDACTED] entries are preserved on save.
            </div>
            <div className="px-row-gap">
              <label className="px-row-gap">
                <input
                  type="checkbox"
                  checked={mcpDraft.enabled}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, enabled: e.target.checked })}
                />
                <span className="px-label">Enabled</span>
              </label>
              <label className="px-row-gap">
                <input
                  type="checkbox"
                  checked={mcpDraft.allowLoopbackEdge}
                  onChange={(e) => setMcpDraft({ ...mcpDraft, allowLoopbackEdge: e.target.checked })}
                />
                <span className="px-label">Allow Loopback Edge</span>
              </label>
            </div>
            {mcpValidation ? (
              <div className="px-muted" data-testid="mcp-validation-result">
                {mcpValidation.valid ? "Validation passed." : mcpValidation.issues.join(" ")}
                {mcpValidation.warnings.length > 0 ? ` Warnings: ${mcpValidation.warnings.join(" ")}` : ""}
              </div>
            ) : null}
            <div className="px-row-gap">
              <PixelButton variant={ButtonVariant.Secondary} disabled={mcpBusy} onClick={() => void handleValidateMcpDraft()}>
                <span>Validate</span>
              </PixelButton>
              <PixelButton variant={ButtonVariant.Primary} disabled={mcpBusy} onClick={() => void handleSaveMcpConfig()}>
                <span>Save Config</span>
              </PixelButton>
            </div>
          </div>
        ) : null}
        {yamlPlugins.length === 0 && serverEntries.length === 0 ? (
          <div className="px-muted">No MCP servers or plugins configured yet.</div>
        ) : (
          <ul className="px-list">
            {yamlPlugins.map((plugin) => {
              const rawEntry = pluginsConfig?.config?.mcp_servers?.[plugin.name];
              return (
                <li key={plugin.name} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{plugin.name}</strong>
                    <div className="px-row-gap">
                      {plugin.location ? <PixelBadge tone={BadgeTone.Working}>{plugin.location}</PixelBadge> : null}
                      <PixelBadge tone={plugin.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                        {plugin.enabled ? "Enabled" : "Disabled"}
                      </PixelBadge>
                      {!isMobilePaired && rawEntry ? (
                        <>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            onClick={() => {
                              setMcpDraft(draftFromEntry(plugin.name, rawEntry));
                              setMcpValidation(null);
                              setMcpConflict(false);
                            }}
                          >
                            <span>Edit</span>
                          </PixelButton>
                          <PixelButton
                            variant={ButtonVariant.Danger}
                            disabled={mcpBusy}
                            onClick={() => void handleRemoveYamlServer(plugin.name)}
                          >
                            <span>Remove</span>
                          </PixelButton>
                        </>
                      ) : null}
                    </div>
                  </div>
                </li>
              );
            })}
            {serverEntries.map(([name, srv]) => (
              <li key={name} className="px-list-item">
                <div className="px-row-between">
                  <strong>{name}</strong>
                  <PixelBadge tone={srv.enabled ? (srv.connected ? BadgeTone.Ready : BadgeTone.NeedsYou) : BadgeTone.Off}>
                    {srv.enabled ? (srv.connected ? `Connected (${srv.tool_count ?? 0})` : "Enabled") : "Disabled"}
                  </PixelBadge>
                </div>
                {srv.description ? <div className="px-muted">{srv.description}</div> : null}
              </li>
            ))}
          </ul>
        )}
      </PixelFrame>
      </div>
      ) : null}

      {subTab === SystemSubTab.Skills ? (
      <div
        id="system-panel-skills"
        role="tabpanel"
        aria-labelledby="system-tab-skills"
        className="px-armory-panel px-sidebar-stack"
      >
      {statusMessage ? <div className="px-muted">{statusMessage}</div> : null}
      <PixelFrame className="px-card">
          <div className="px-row-between">
            <div className="px-row-gap">
              <h3 className="px-title">Progressive Skills ({skills.length})</h3>
              {skillErrors.length > 0 ? (
                <span data-testid="skill-errors-badge">
                  <PixelBadge tone={BadgeTone.Blocked}>
                    {skillErrors.length} error{skillErrors.length === 1 ? "" : "s"}
                  </PixelBadge>
                </span>
              ) : null}
            </div>
            <div className="px-row-gap">
              {!isMobilePaired ? (
                <PixelButton
                  variant={ButtonVariant.Primary}
                  onClick={() => {
                    setSkillFileName("my-skill.md");
                    setSkillContent(DEFAULT_SKILL_TEMPLATE);
                    setSkillValidation(null);
                    setSkillDraftOpen(true);
                  }}
                >
                  <PixelIcon name={PixelIconName.Plus} />
                  <span>New Skill</span>
                </PixelButton>
              ) : null}
              <PixelButton variant={ButtonVariant.Ghost} disabled={isMobilePaired} onClick={() => void handleReloadSkills()}>
                <PixelIcon name={PixelIconName.Refresh} />
                <span>Reload</span>
              </PixelButton>
            </div>
          </div>
          {skillErrors.length > 0 ? (
            <ul className="px-list">
              {skillErrors.map((err, idx) => (
                <li key={`${err.file_path ?? "err"}-${idx}`} className="px-list-item">
                  <div className="px-muted">
                    {err.file_path ? `${err.file_path}: ` : ""}
                    {err.message}
                  </div>
                </li>
              ))}
            </ul>
          ) : null}
          {skillDraftOpen && !isMobilePaired ? (
            <div className="px-editor-card" data-testid="skill-editor">
              <div className="px-row-between">
                <strong>SKILL.md Editor</strong>
                <PixelButton variant={ButtonVariant.Ghost} onClick={() => setSkillDraftOpen(false)}>
                  <span>Cancel</span>
                </PixelButton>
              </div>
              <label className="px-form-row">
                <span className="px-label">File Name</span>
                <input
                  className="px-input"
                  aria-label="Skill File Name"
                  value={skillFileName}
                  onChange={(e) => setSkillFileName(e.target.value)}
                />
              </label>
              <label className="px-form-row">
                <span className="px-label">Markdown Content</span>
                <textarea
                  className="px-textarea"
                  rows={8}
                  aria-label="Skill Markdown Content"
                  value={skillContent}
                  onChange={(e) => setSkillContent(e.target.value)}
                />
              </label>
              {skillValidation ? (
                <div className="px-muted" data-testid="skill-validation-result">
                  {skillValidation.valid ? "Skill valid." : `Errors: ${formatSkillErrors(skillValidation.errors)}`}
                  {skillValidation.missing_tools && skillValidation.missing_tools.length > 0
                    ? ` Missing tools: ${skillValidation.missing_tools.join(", ")}.`
                    : ""}
                </div>
              ) : null}
              <div className="px-row-gap">
                <PixelButton variant={ButtonVariant.Secondary} disabled={skillBusy} onClick={() => void handleValidateSkill()}>
                  <span>Validate</span>
                </PixelButton>
                <PixelButton variant={ButtonVariant.Primary} disabled={skillBusy} onClick={() => void handleSaveSkill()}>
                  <span>Save Skill</span>
                </PixelButton>
              </div>
            </div>
          ) : null}
          {skills.length === 0 ? (
            <div className="px-muted">No workspace skills registered.</div>
          ) : (
            <ul className="px-list">
              {skills.map((skill) => (
                <li key={skill.name} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{skill.name}</strong>
                    <div className="px-row-gap">
                      <PixelBadge tone={skill.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                        {skill.enabled ? "Active" : "Disabled"}
                      </PixelBadge>
                      {!isMobilePaired ? (
                        <>
                          <PixelButton
                            variant={ButtonVariant.Ghost}
                            disabled={skillBusy}
                            onClick={() => void handleEditSkill(skill.name)}
                          >
                            <span>Edit</span>
                          </PixelButton>
                          <PixelButton
                            variant={ButtonVariant.Secondary}
                            disabled={skillBusy}
                            onClick={() => void handleToggleSkill(skill)}
                          >
                            <span>{skill.enabled ? "Disable" : "Enable"}</span>
                          </PixelButton>
                        </>
                      ) : null}
                    </div>
                  </div>
                  {skill.description ? <div className="px-muted">{skill.description}</div> : null}
                </li>
              ))}
            </ul>
          )}
        </PixelFrame>

        {pairingChecked && !isMobilePaired ? (
          <SkillDiffReviewer
            bridge={bridge}
            mobileLocked={false}
            onSkillActivated={() => loadArmory({ preserveStatus: true })}
          />
        ) : null}
      </div>
      ) : null}

      {subTab === SystemSubTab.NodesHardware ? (
      <div
        id="system-panel-nodes"
        role="tabpanel"
        aria-labelledby="system-tab-nodes"
        className="px-armory-panel px-sidebar-stack"
      >
        {statusMessage ? <div className="px-muted">{statusMessage}</div> : null}
        {pairingChecked && !isMobilePaired ? (
          <>
            <div className="px-row-between">
              <span className="px-label">Nodes &amp; Capabilities</span>
              <PixelButton
                variant={ButtonVariant.Primary}
                data-testid="armory-add-capability-btn"
                onClick={() => setAddCapabilityOpen(true)}
              >
                <span>+ Add Capability</span>
              </PixelButton>
            </div>
            <DeviceMeshGrid bridge={bridge} mobileLocked={false} />
            <AddCapabilityWizard
              bridge={bridge}
              open={addCapabilityOpen}
              onClose={() => setAddCapabilityOpen(false)}
              onOpenSettings={onOpenSettings}
            />
          </>
        ) : null}
        {edgeStatus.platform !== HostPlatform.Web ? (
        <PixelFrame className="px-card" data-testid="native-edge-panel">
          <div className="px-row-between">
            <h3 className="px-title">Desktop & Voice Hardware</h3>
            {onRunSetupWizard ? (
              <PixelButton variant={ButtonVariant.Secondary} onClick={onRunSetupWizard}>
                <span>Run Setup Wizard</span>
              </PixelButton>
            ) : null}
          </div>
          <div className="px-row-gap">
            <PixelBadge tone={BadgeTone.Working}>{edgeStatus.platform}</PixelBadge>
            <PixelBadge tone={edgeStatus.audioOwnership === "native" ? BadgeTone.Ready : BadgeTone.Working}>
              Audio: {edgeStatus.audioOwnership}
            </PixelBadge>
            <PixelBadge tone={edgeStatus.edgeDaemonRunning ? BadgeTone.Ready : BadgeTone.Off}>
              Edge Daemon: {edgeStatus.edgeDaemonRunning ? "Running" : "Idle"}
            </PixelBadge>
          </div>
          {bridge.updateHudConfig && edgeStatus.platform !== HostPlatform.TauriIos ? (
            <div className="px-row-between">
              <div>
                <div className="px-label">Edge Daemon (Notifications &amp; MCP)</div>
                {edgeStatus.edgeDaemonEnabled && !edgeStatus.edgePaired ? (
                  <div className="px-muted">Enabled — pair an edge device to start polling.</div>
                ) : null}
              </div>
              <PixelButton
                variant={edgeStatus.edgeDaemonEnabled ? ButtonVariant.Primary : ButtonVariant.Secondary}
                aria-pressed={Boolean(edgeStatus.edgeDaemonEnabled)}
                aria-label="Toggle Edge Daemon"
                onClick={() => {
                  void bridge
                    .updateHudConfig?.({ edgeDaemonEnabled: !edgeStatus.edgeDaemonEnabled })
                    .then((next) => {
                      if (next) setEdgeStatus(next);
                      setStatusMessage(
                        next?.edgeDaemonEnabled
                          ? "Edge daemon enabled."
                          : "Edge daemon disabled.",
                      );
                    })
                    .catch(() => {
                      setStatusMessage("Could not update Edge daemon setting.");
                    });
                }}
              >
                <span>{edgeStatus.edgeDaemonEnabled ? "Disable" : "Enable"}</span>
              </PixelButton>
            </div>
          ) : null}
          <div className="px-row-between">
            <span className="px-label">Talk Key (Push-to-Talk)</span>
            <span className="px-keycap" data-testid="active-talk-key">{edgeStatus.hotkey}</span>
          </div>
              {edgeStatus.lastHudPopMs !== null ? (
                <div className="px-muted">Last HUD pop: {edgeStatus.lastHudPopMs.toFixed(1)}ms</div>
              ) : null}
              {bridge.updateHudConfig ? (
                <div className="px-composer-row">
                  <select
                    id="px-hotkey-select"
                    aria-label="Talk Key Preset"
                    className="px-select"
                    value={
                      TALK_KEY_PRESETS.some(
                        (preset) => preset.toLowerCase() === edgeStatus.hotkey.toLowerCase(),
                      )
                        ? TALK_KEY_PRESETS.find(
                            (preset) => preset.toLowerCase() === edgeStatus.hotkey.toLowerCase(),
                          )
                        : "__custom__"
                    }
                    onChange={(e) => {
                      if (e.target.value !== "__custom__") {
                        void handleHotkeyChange(e.target.value);
                      }
                    }}
                  >
                    {TALK_KEY_PRESETS.map((preset) => (
                      <option key={preset} value={preset}>
                        {preset}
                      </option>
                    ))}
                    {!TALK_KEY_PRESETS.some(
                      (preset) => preset.toLowerCase() === edgeStatus.hotkey.toLowerCase(),
                    ) ? (
                      <option value="__custom__">Custom ({edgeStatus.hotkey})</option>
                    ) : null}
                  </select>
                  <PixelButton
                    variant={recordingHotkey ? ButtonVariant.Primary : ButtonVariant.Secondary}
                    aria-pressed={recordingHotkey}
                    data-recording-hotkey={recordingHotkey ? "true" : undefined}
                    onClick={() => setRecordingHotkey((prev) => !prev)}
                  >
                    <span>{recordingHotkey ? "Press combo… (Esc)" : "Record Key"}</span>
                  </PixelButton>
                </div>
              ) : null}
              {bridge.updateHudConfig ? (
                <form onSubmit={(e) => void handleBackendOriginSave(e)} className="px-composer-row">
                  <input
                    type="url"
                    className="px-input"
                    aria-label="Backend Host URL"
                    placeholder="https://your-seraph-host.ts.net"
                    value={backendOriginDraft}
                    onChange={(e) => setBackendOriginDraft(e.target.value)}
                  />
                  <PixelButton type="submit" variant={ButtonVariant.Secondary} disabled={!backendOriginDraft.trim()}>
                    <span>Save Host</span>
                  </PixelButton>
                </form>
              ) : null}
              {bridge.desktopLogin && edgeStatus.platform !== HostPlatform.TauriIos ? (
                <form onSubmit={(e) => void handleDesktopLogin(e)} className="px-composer-row">
                  <input
                    type="password"
                    className="px-input"
                    aria-label="Operator Password"
                    placeholder="Your password (HTTPS host)..."
                    value={loginPassword}
                    onChange={(e) => setLoginPassword(e.target.value)}
                  />
                  <PixelButton type="submit" variant={ButtonVariant.Secondary} disabled={!loginPassword}>
                    <span>Sign In</span>
                  </PixelButton>
                </form>
              ) : null}
              <label className="px-label" htmlFor="px-stt-select">
                Speech Recognition Engine
              </label>
              <select
                id="px-stt-select"
                className="px-select"
                value={edgeStatus.sttMode}
                onChange={(e) => void handleSttModeChange(e.target.value as SttBackendMode)}
              >
                {bridge.platform !== HostPlatform.TauriIos && edgeStatus.platform !== HostPlatform.TauriIos ? (
                  <option value={SttBackendMode.WhisperKitAne}>{STT_MODE_LABELS[SttBackendMode.WhisperKitAne]}</option>
                ) : null}
                <option value={SttBackendMode.AppleSpeechOnDevice}>{STT_MODE_LABELS[SttBackendMode.AppleSpeechOnDevice]}</option>
                <option value={SttBackendMode.JupyterRemoteWs}>{STT_MODE_LABELS[SttBackendMode.JupyterRemoteWs]}</option>
              </select>
              {bridge.getVocabulary ? (
                <>
                  <label className="px-label" htmlFor="px-vocab-editor">
                    Custom Speech Vocabulary
                  </label>
                  <textarea
                    id="px-vocab-editor"
                    className="px-textarea"
                    rows={4}
                    value={vocabText}
                    onChange={(e) => setVocabText(e.target.value)}
                  />
                  <div className="px-row-gap">
                    <PixelButton variant={ButtonVariant.Primary} onClick={() => void handleSaveVocabulary()}>
                      <span>Save Vocabulary</span>
                    </PixelButton>
                    {bridge.reloadEdgeMcpBridge ? (
                      <PixelButton variant={ButtonVariant.Secondary} onClick={() => void handleRestartEdgeBridge()}>
                        <span>Restart Edge MCP Bridge</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </>
              ) : null}

          {edgeStatus.platform === HostPlatform.TauriIos ? (
            <div className="px-list-item" data-testid="ios-sidestore-controls">
              <div className="px-row-between">
                <strong>iPhone Action Button &amp; SideStore</strong>
                <PixelBadge
                  tone={
                    vpnStatus?.state === VpnConnectivityState.Connected
                      ? BadgeTone.Ready
                      : BadgeTone.NeedsYou
                  }
                >
                  {vpnStatus?.state ?? (pairingSummary.configured ? "Paired" : "Unpaired")}
                </PixelBadge>
              </div>
              <div className="px-muted">
                Bind iPhone Settings → Action Button → Shortcut → &ldquo;Talk to Seraph&rdquo; for instant voice capture (free-Apple-ID SideStore compatible, no APNs push).
              </div>
              {pairingSummary.configured ? (
                <div className="px-row-between">
                  <span className="px-muted">
                    Paired: {pairingSummary.origin} ({pairingSummary.pairing_id_prefix}…)
                  </span>
                  {bridge.clearMobilePairing ? (
                    <PixelButton variant={ButtonVariant.Danger} onClick={() => void handleClearMobilePairing()}>
                      <span>Clear Pairing</span>
                    </PixelButton>
                  ) : null}
                </div>
              ) : null}
              {bridge.scanIosPairingQr ? (
                <div className="px-row-gap">
                  <PixelButton variant={ButtonVariant.Primary} onClick={() => void handleScanPairingQr()}>
                    <span>Scan Pairing QR</span>
                  </PixelButton>
                </div>
              ) : null}
              {bridge.saveMobilePairing ? (
                <details
                  open={manualPairingOpen}
                  onToggle={(e) => setManualPairingOpen(e.currentTarget.open)}
                >
                  <summary className="px-label" style={{ cursor: "pointer" }}>
                    Advanced: paste code manually
                  </summary>
                  <form onSubmit={(e) => void handleSaveMobilePairing(e)} className="px-composer-row">
                    <input
                      type="text"
                      className="px-input"
                      aria-label="Tailscale Pairing JSON"
                      placeholder='Paste {"origin":"https://...ts.net","pairing_id":"pairing-...","credential":"..."}'
                      value={pairingJsonDraft}
                      onChange={(e) => setPairingJsonDraft(e.target.value)}
                    />
                    <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={!pairingJsonDraft.trim()}>
                      <span>Save Pairing</span>
                    </PixelButton>
                  </form>
                </details>
              ) : null}
              <div className="px-row-gap">
                {bridge.scheduleLocalReminder ? (
                  <PixelButton variant={ButtonVariant.Secondary} onClick={() => void handleToggleReminder()}>
                    <span>{reminderEnabled ? "Disable 09:00 Reminder" : "Enable 09:00 Reminder"}</span>
                  </PixelButton>
                ) : null}
                {bridge.refreshVpnConnectivity ? (
                  <PixelButton variant={ButtonVariant.Ghost} onClick={() => void handleRefreshVpn()}>
                    <PixelIcon name={PixelIconName.Refresh} />
                    <span>Check Tailscale VPN</span>
                  </PixelButton>
                ) : null}
              </div>
            </div>
          ) : null}
        </PixelFrame>
        ) : (
        <PixelFrame className="px-card" data-testid="web-hardware-notice">
          <div className="px-row-between">
            <h3 className="px-title">Desktop &amp; Voice Hardware</h3>
            {onRunSetupWizard ? (
              <PixelButton variant={ButtonVariant.Secondary} onClick={onRunSetupWizard}>
                <span>Run Setup Wizard</span>
              </PixelButton>
            ) : null}
          </div>
          <div className="px-muted">
            Running in the web browser. Native floating voice bar and on-device Mac speech run in the desktop app.
          </div>
        </PixelFrame>
        )}
      </div>
      ) : null}

      {subTab === SystemSubTab.StarterPacks ? (
      <div
        id="system-panel-starter-packs"
        role="tabpanel"
        aria-labelledby="system-tab-starter-packs"
        className="px-armory-panel"
      >
        {!isMobilePaired && starterPacks.length > 0 ? (
          <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="starter-packs-card">
            <div className="px-row-between">
              <h2 className="px-title">Starter Packs</h2>
              <PixelBadge tone={BadgeTone.Ready}>
                {starterPacks.filter((p) => p.availability === StarterPackAvailability.Ready).length}/{starterPacks.length} Ready
              </PixelBadge>
            </div>
            <div className="px-muted">
              Turn on bundled routines in one click. Any helper that needs extra setup or approval is shown clearly below.
            </div>
            {starterPackMessage ? (
              <div className="px-muted" role={starterPackError ? "alert" : "status"}>{starterPackMessage}</div>
            ) : null}
            <ul className="px-starter-packs-grid">
              {starterPacks.map((pack) => {
                const badgeTone =
                  pack.availability === StarterPackAvailability.Ready
                    ? BadgeTone.Ready
                    : pack.availability === StarterPackAvailability.Partial
                      ? BadgeTone.NeedsYou
                      : BadgeTone.Blocked;
                const badgeLabel =
                  pack.availability === StarterPackAvailability.Ready
                    ? "Ready"
                    : pack.availability === StarterPackAvailability.Partial
                      ? "Partial"
                      : "Needs Setup";
                const missingItems = pack.missing_install_items ?? [];
                const blockedSkills = pack.blocked_skills ?? [];
                const blockedWorkflows = pack.blocked_workflows ?? [];
                return (
                  <li key={pack.name} className="px-starter-pack-card" data-testid={`starter-pack-${pack.name}`}>
                    <div className="px-row-between">
                      <strong>{pack.label}</strong>
                      <PixelBadge tone={badgeTone}>{badgeLabel}</PixelBadge>
                    </div>
                    <div className="px-muted">{pack.description}</div>
                    <div className="px-muted">
                      Includes: {pack.skills.length} skill(s), {pack.workflows.length} workflow(s)
                      {pack.install_items.length > 0
                        ? `, plus ${pack.install_items.map(humanizeToolName).join(", ")}`
                        : ""}
                    </div>
                    {missingItems.length > 0 ? (
                      <div className="px-muted" style={{ color: "var(--px-warn)" }}>
                        Requires install/approval: {missingItems.map(humanizeToolName).join(", ")}
                      </div>
                    ) : null}
                    {blockedSkills.length > 0 || blockedWorkflows.length > 0 ? (
                      <div className="px-muted" style={{ color: "var(--px-warn)" }}>
                        Blocked:{" "}
                        {[
                          ...blockedSkills.map((s) => s.name),
                          ...blockedWorkflows.map((w) => w.name),
                        ].join(", ")}
                      </div>
                    ) : null}
                    <div className="px-starter-pack-actions">
                      <PixelButton
                        variant={pack.availability === StarterPackAvailability.Ready ? ButtonVariant.Secondary : ButtonVariant.Primary}
                        disabled={starterPackBusyName === pack.name}
                        onClick={() => void handleActivateStarterPack(pack)}
                      >
                        <span>
                          {starterPackBusyName === pack.name
                            ? "Activating..."
                            : pack.availability === StarterPackAvailability.Ready
                              ? "Re-check Pack"
                              : "Activate Pack"}
                        </span>
                      </PixelButton>
                    </div>
                  </li>
                );
              })}
            </ul>
          </PixelFrame>
        ) : (
          <PixelFrame className="px-card" data-testid="starter-packs-empty">
            <h2 className="px-title">Starter Packs</h2>
            <div className="px-muted">
              {isMobilePaired
                ? "Starter pack activation is available on desktop/web."
                : "No starter packs reported by the Seraph host."}
            </div>
          </PixelFrame>
        )}
      </div>
      ) : null}

      {subTab === SystemSubTab.Specialists ? (
      <div
        id="system-panel-specialists"
        role="tabpanel"
        aria-labelledby="system-tab-specialists"
        className="px-armory-panel"
      >
        <SpecialistTeamPanel bridge={bridge} />
      </div>
      ) : null}
    </div>
  );
}
