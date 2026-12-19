import { useCallback, useEffect, useState, type FormEvent } from "react";
import { DEFAULT_EDGE_STATUS, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  HostPlatform,
  PixelIconName,
  SttBackendMode,
  TalkKeyPreset,
  ThemeMode,
  VpnConnectivityState,
  type EdgeRuntimeStatus,
  type McpServerStatus,
  type MobilePairingSummary,
  type PluginsConfigStatus,
  type SkillSummary,
  type VocabularyConfig,
  type VpnConnectivityStatus,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "../components/primitives";

export interface ArmoryViewProps {
  bridge: SeraphHostBridge;
  currentTheme: ThemeMode;
}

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

export function ArmoryView({ bridge, currentTheme }: ArmoryViewProps) {
  const [servers, setServers] = useState<Record<string, McpServerStatus>>({});
  const [pluginsConfig, setPluginsConfig] = useState<PluginsConfigStatus | null>(null);
  const [skills, setSkills] = useState<SkillSummary[]>([]);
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
  const [vpnStatus, setVpnStatus] = useState<VpnConnectivityStatus | null>(null);
  const [reminderEnabled, setReminderEnabled] = useState(false);
  const [isMobilePaired, setIsMobilePaired] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const loadArmory = useCallback(async () => {
    setStatusMessage(null);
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
        // Non-fatal pairing status read failure.
      }
    }
    setIsMobilePaired(pairedNow);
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
      setStatusMessage(
        "MCP server and skill management are available on desktop/web; mobile pairing and voice settings are active below.",
      );
      return;
    }
    const results = await Promise.allSettled([
      bridge.apiFetch("/api/mcp/servers", { cache: "no-store" }),
      bridge.apiFetch("/api/mcp/plugins-config", { cache: "no-store" }),
      bridge.apiFetch("/api/skills", { cache: "no-store" }),
    ]);
    const [srvRes, cfgRes, skillsRes] = results;
    if (results.every((r) => r.status === "rejected")) {
      setStatusMessage("Remote backend MCP status unavailable (sign in or check host connection).");
      return;
    }
    const srvResp = srvRes.status === "fulfilled" ? srvRes.value : null;
    const cfgResp = cfgRes.status === "fulfilled" ? cfgRes.value : null;
    const skillsResp = skillsRes.status === "fulfilled" ? skillsRes.value : null;
    if (
      srvResp?.status === 401
      || srvResp?.status === 403
      || cfgResp?.status === 401
      || cfgResp?.status === 403
    ) {
      setStatusMessage("Operator sign-in required for remote backend.");
    } else if (srvResp?.ok) {
      const data = (await srvResp.json()) as { servers?: Record<string, McpServerStatus> };
      setServers(data.servers ?? {});
    }
    if (cfgResp?.ok) {
      setPluginsConfig((await cfgResp.json()) as PluginsConfigStatus);
    }
    if (skillsResp?.ok) {
      const data: unknown = await skillsResp.json();
      if (Array.isArray(data)) {
        setSkills(data as SkillSummary[]);
      } else if (data && typeof data === "object" && Array.isArray((data as { skills?: unknown }).skills)) {
        setSkills((data as { skills: SkillSummary[] }).skills);
      }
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
      setStatusMessage(resp.ok ? "Reloaded seraph-mcp-host." : `MCP reload failed (${resp.status}).`);
      await loadArmory();
    } catch {
      setStatusMessage("MCP reload failed due to a network error.");
    }
  };

  const handleReloadSkills = async () => {
    setStatusMessage(null);
    try {
      const resp = await bridge.apiFetch("/api/skills/reload", { method: "POST" });
      setStatusMessage(resp.ok ? "Skills reloaded." : `Skill reload failed (${resp.status}).`);
      await loadArmory();
    } catch {
      setStatusMessage("Skill reload failed due to a network error.");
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
      setStatusMessage("Failed to save vocabulary.json.");
    }
  };

  const handleSttModeChange = async (mode: SttBackendMode) => {
    if (!bridge.updateHudConfig) return;
    setStatusMessage(null);
    try {
      const updated = await bridge.updateHudConfig({ sttMode: mode });
      setEdgeStatus(updated);
      setStatusMessage(`STT mode updated to ${mode}.`);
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
      await bridge.refreshVpnConnectivity?.();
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
    <div className="px-panel-grid" data-testid="armory-view">
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h2 className="px-title">Armory · MCP & Plugins</h2>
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
            <span>Sunlit</span>
          </PixelButton>
          <PixelButton
            variant={currentTheme === ThemeMode.Night ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(ThemeMode.Night)}
          >
            <span>Starlight</span>
          </PixelButton>
          <PixelButton
            variant={currentTheme === ThemeMode.System ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(ThemeMode.System)}
          >
            <span>System</span>
          </PixelButton>
        </div>

        <div className="px-label">seraph.plugins.yaml ({yamlPlugins.length})</div>
        {yamlPlugins.length === 0 && serverEntries.length === 0 ? (
          <div className="px-muted">No MCP servers or plugins configured yet.</div>
        ) : (
          <ul className="px-list">
            {yamlPlugins.map((plugin) => (
              <li key={plugin.name} className="px-list-item">
                <div className="px-row-between">
                  <strong>{plugin.name}</strong>
                  <div className="px-row-gap">
                    {plugin.location ? <PixelBadge tone={BadgeTone.Working}>{plugin.location}</PixelBadge> : null}
                    <PixelBadge tone={plugin.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                      {plugin.enabled ? "Enabled" : "Disabled"}
                    </PixelBadge>
                  </div>
                </div>
              </li>
            ))}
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

      <div className="px-sidebar-stack">
        <PixelFrame className="px-card">
          <div className="px-row-between">
            <h3 className="px-title">Progressive Skills ({skills.length})</h3>
            <PixelButton variant={ButtonVariant.Ghost} disabled={isMobilePaired} onClick={() => void handleReloadSkills()}>
              <PixelIcon name={PixelIconName.Refresh} />
              <span>Reload</span>
            </PixelButton>
          </div>
          {skills.length === 0 ? (
            <div className="px-muted">No workspace skills registered.</div>
          ) : (
            <ul className="px-list">
              {skills.map((skill) => (
                <li key={skill.name} className="px-list-item">
                  <div className="px-row-between">
                    <strong>{skill.name}</strong>
                    <PixelBadge tone={skill.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                      {skill.enabled ? "Active" : "Disabled"}
                    </PixelBadge>
                  </div>
                  {skill.description ? <div className="px-muted">{skill.description}</div> : null}
                </li>
              ))}
            </ul>
          )}
        </PixelFrame>

        <PixelFrame className="px-card" data-testid="native-edge-panel">
          <h3 className="px-title">Desktop & Voice Hardware</h3>
          <div className="px-row-gap">
            <PixelBadge tone={BadgeTone.Working}>{edgeStatus.platform}</PixelBadge>
            <PixelBadge tone={edgeStatus.audioOwnership === "native" ? BadgeTone.Ready : BadgeTone.Working}>
              Audio: {edgeStatus.audioOwnership}
            </PixelBadge>
            <PixelBadge tone={edgeStatus.edgeDaemonRunning ? BadgeTone.Ready : BadgeTone.Off}>
              Edge Daemon: {edgeStatus.edgeDaemonRunning ? "Running" : "Idle"}
            </PixelBadge>
          </div>
          {bridge.updateHudConfig
            && edgeStatus.platform !== HostPlatform.Web
            && edgeStatus.platform !== HostPlatform.TauriIos ? (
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
          {edgeStatus.platform !== HostPlatform.Web ? (
            <>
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
                    placeholder="https://jupyter.tailc2cf6a.ts.net"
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
                    placeholder="Operator password (HTTPS host)..."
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
                  <option value={SttBackendMode.WhisperKitAne}>WhisperKit ANE (Local Mac)</option>
                ) : null}
                <option value={SttBackendMode.AppleSpeechOnDevice}>SFSpeechRecognizer (On-Device)</option>
                <option value={SttBackendMode.JupyterRemoteWs}>jupyter /ws/voice (CPU Sidecar)</option>
              </select>
              {bridge.getVocabulary ? (
                <>
                  <label className="px-label" htmlFor="px-vocab-editor">
                    vocabulary.json Custom Terms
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
            </>
          ) : (
            <div className="px-muted">
              Running in browser cockpit mode. Desktop macOS NSPanel HUD and WhisperKit ANE run in the Tauri 2 app.
            </div>
          )}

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
              {bridge.saveMobilePairing ? (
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
              ) : null}
              <div className="px-row-gap">
                {bridge.scheduleLocalReminder ? (
                  <PixelButton variant={ButtonVariant.Secondary} onClick={() => void handleToggleReminder()}>
                    <span>{reminderEnabled ? "Disable 09:00 Reminder" : "Enable 09:00 Reminder"}</span>
                  </PixelButton>
                ) : null}
                {bridge.refreshVpnConnectivity ? (
                  <PixelButton variant={ButtonVariant.Ghost} onClick={() => void bridge.refreshVpnConnectivity?.()}>
                    <PixelIcon name={PixelIconName.Refresh} />
                    <span>Check Tailscale VPN</span>
                  </PixelButton>
                ) : null}
              </div>
            </div>
          ) : null}
        </PixelFrame>
      </div>
    </div>
  );
}
