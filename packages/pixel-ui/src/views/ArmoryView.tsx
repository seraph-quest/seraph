import { useCallback, useEffect, useState, type FormEvent } from "react";
import { DEFAULT_EDGE_STATUS, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  HostPlatform,
  PixelIconName,
  SttBackendMode,
  ThemeMode,
  type EdgeRuntimeStatus,
  type McpServerStatus,
  type PluginsConfigStatus,
  type SkillSummary,
  type VocabularyConfig,
} from "../types";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "../components/primitives";

export interface ArmoryViewProps {
  bridge: SeraphHostBridge;
  currentTheme: ThemeMode;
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
  const [loginPassword, setLoginPassword] = useState("");
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const loadArmory = useCallback(async () => {
    try {
      const [srvResp, cfgResp, skillsResp] = await Promise.all([
        bridge.apiFetch("/api/mcp/servers", { cache: "no-store" }),
        bridge.apiFetch("/api/mcp/plugins-config", { cache: "no-store" }),
        bridge.apiFetch("/api/skills", { cache: "no-store" }),
      ]);
      if (srvResp.ok) {
        const data = (await srvResp.json()) as { servers?: Record<string, McpServerStatus> };
        setServers(data.servers ?? {});
      }
      if (cfgResp.ok) {
        setPluginsConfig((await cfgResp.json()) as PluginsConfigStatus);
      }
      if (skillsResp.ok) {
        const data: unknown = await skillsResp.json();
        if (Array.isArray(data)) {
          setSkills(data as SkillSummary[]);
        } else if (data && typeof data === "object" && Array.isArray((data as { skills?: unknown }).skills)) {
          setSkills((data as { skills: SkillSummary[] }).skills);
        }
      }
      if (bridge.getEdgeStatus) {
        setEdgeStatus(await bridge.getEdgeStatus());
      }
      if (bridge.getVocabulary) {
        const vocab: VocabularyConfig = await bridge.getVocabulary();
        setVocabText(vocab.terms.join("\n"));
        setVocabReplacements(vocab.replacements ?? {});
      }
    } catch {
      setStatusMessage("Failed to load Armory status.");
    }
  }, [bridge]);

  useEffect(() => {
    void loadArmory();
  }, [loadArmory]);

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

  const serverEntries = Object.entries(servers);
  const yamlPlugins = normalizeYamlPlugins(pluginsConfig);

  return (
    <div className="px-panel-grid" data-testid="armory-view">
      <PixelFrame variant={FrameVariant.Gold} className="px-card">
        <div className="px-row-between">
          <h2 className="px-title">Armory · MCP & Plugins</h2>
          <div className="px-row-gap">
            <PixelButton variant={ButtonVariant.Secondary} onClick={() => void handleReloadMcp()}>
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
            <PixelButton variant={ButtonVariant.Ghost} onClick={() => void handleReloadSkills()}>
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
          {edgeStatus.platform !== HostPlatform.Web ? (
            <>
              <div className="px-muted">
                Hotkey: <strong>{edgeStatus.hotkey}</strong>
                {edgeStatus.lastHudPopMs !== null ? ` · Last HUD pop: ${edgeStatus.lastHudPopMs.toFixed(1)}ms` : ""}
              </div>
              {bridge.desktopLogin ? (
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
                <option value={SttBackendMode.WhisperKitAne}>WhisperKit ANE (Local Mac)</option>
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
        </PixelFrame>
      </div>
    </div>
  );
}
