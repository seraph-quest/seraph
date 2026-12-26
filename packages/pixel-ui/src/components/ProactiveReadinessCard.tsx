import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  SettingsSection,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export enum ProactiveReadinessState {
  Ready = "ready",
  NeedsSetup = "needs_setup",
  Offline = "offline",
}

export interface PairedEdgeNodesReadiness {
  status: ProactiveReadinessState;
  paired_node_count: number;
  online_node_count: number;
  browser_relay_ready: boolean;
  detail: string;
  target_section: string;
  focus_target?: string | null;
}

export interface BrowserCompanionPackReadiness {
  pack_id: string;
  display_name: string;
  status: ProactiveReadinessState;
  catalog_available: boolean;
  installed: boolean;
  enabled: boolean;
  detail: string;
  target_section: string;
  focus_target: string;
}

export interface ConnectorReadinessItem {
  id: string;
  label: string;
  status: ProactiveReadinessState;
  detail: string;
  target_section: string;
  focus_target?: string | null;
}

export interface ProactiveDailyLoopReadiness {
  status: ProactiveReadinessState;
  configured_instance_count: number;
  enabled_instance_count: number;
  dossier_scheduler_ready: boolean;
  morning_briefing_scheduler_ready: boolean;
  last_dossier_at?: string | null;
  last_dossier_date?: string | null;
  detail: string;
}

export interface ProactiveResearchReadiness {
  overall_status: ProactiveReadinessState;
  paired_edge_nodes: PairedEdgeNodesReadiness;
  browser_companion_pack: BrowserCompanionPackReadiness;
  connectors: ConnectorReadinessItem[];
  daily_loop: ProactiveDailyLoopReadiness;
}

export interface ProactiveReadinessCardProps {
  bridge: SeraphHostBridge;
  onOpenSettings?: (section: SettingsSection, focusTarget?: string) => void;
  onRunDossierNow?: () => void;
  runningDossier?: boolean;
  refreshToken?: number;
}

const VALID_READINESS_STATES = new Set<string>(Object.values(ProactiveReadinessState));

function asReadinessState(value: unknown): ProactiveReadinessState | null {
  return typeof value === "string" && VALID_READINESS_STATES.has(value)
    ? (value as ProactiveReadinessState)
    : null;
}

function asNonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? value : null;
}

function asNullableString(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  return typeof value === "string" ? value : null;
}

function asNonNegativeInt(value: unknown): number | null {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
}

/**
 * Runtime shape guard for GET /api/proactive-research/readiness.
 * Returns null (fail-closed) when any required field or enum is missing/invalid.
 */
export function parseProactiveReadinessPayload(raw: unknown): ProactiveResearchReadiness | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;

  const overallStatus = asReadinessState(obj.overall_status);
  if (!overallStatus) return null;

  const rawEdge = obj.paired_edge_nodes;
  if (!rawEdge || typeof rawEdge !== "object") return null;
  const edgeObj = rawEdge as Record<string, unknown>;
  const edgeStatus = asReadinessState(edgeObj.status);
  const pairedCount = asNonNegativeInt(edgeObj.paired_node_count);
  const onlineCount = asNonNegativeInt(edgeObj.online_node_count);
  const edgeDetail = asNonEmptyString(edgeObj.detail);
  if (
    !edgeStatus
    || pairedCount === null
    || onlineCount === null
    || typeof edgeObj.browser_relay_ready !== "boolean"
    || !edgeDetail
  ) {
    return null;
  }

  const rawPack = obj.browser_companion_pack;
  if (!rawPack || typeof rawPack !== "object") return null;
  const packObj = rawPack as Record<string, unknown>;
  const packStatus = asReadinessState(packObj.status);
  const packId = asNonEmptyString(packObj.pack_id);
  const packName = asNonEmptyString(packObj.display_name);
  const packDetail = asNonEmptyString(packObj.detail);
  const packFocus = asNonEmptyString(packObj.focus_target);
  if (
    !packStatus
    || !packId
    || !packName
    || typeof packObj.catalog_available !== "boolean"
    || typeof packObj.installed !== "boolean"
    || typeof packObj.enabled !== "boolean"
    || !packDetail
    || !packFocus
  ) {
    return null;
  }

  if (!Array.isArray(obj.connectors)) return null;
  const connectors: ConnectorReadinessItem[] = [];
  for (const item of obj.connectors) {
    if (!item || typeof item !== "object") return null;
    const cObj = item as Record<string, unknown>;
    const id = asNonEmptyString(cObj.id);
    const label = asNonEmptyString(cObj.label);
    const status = asReadinessState(cObj.status);
    const detail = asNonEmptyString(cObj.detail);
    if (!id || !label || !status || !detail) return null;
    connectors.push({
      id,
      label,
      status,
      detail,
      target_section: asNonEmptyString(cObj.target_section) ?? SettingsSection.Connectors,
      focus_target: asNullableString(cObj.focus_target),
    });
  }

  const rawLoop = obj.daily_loop;
  if (!rawLoop || typeof rawLoop !== "object") return null;
  const loopObj = rawLoop as Record<string, unknown>;
  const loopStatus = asReadinessState(loopObj.status);
  const configuredCount = asNonNegativeInt(loopObj.configured_instance_count);
  const enabledCount = asNonNegativeInt(loopObj.enabled_instance_count);
  const loopDetail = asNonEmptyString(loopObj.detail);
  if (
    !loopStatus
    || configuredCount === null
    || enabledCount === null
    || typeof loopObj.dossier_scheduler_ready !== "boolean"
    || typeof loopObj.morning_briefing_scheduler_ready !== "boolean"
    || !loopDetail
  ) {
    return null;
  }

  return {
    overall_status: overallStatus,
    paired_edge_nodes: {
      status: edgeStatus,
      paired_node_count: pairedCount,
      online_node_count: onlineCount,
      browser_relay_ready: edgeObj.browser_relay_ready,
      detail: edgeDetail,
      target_section: asNonEmptyString(edgeObj.target_section) ?? SettingsSection.Devices,
      focus_target: asNullableString(edgeObj.focus_target),
    },
    browser_companion_pack: {
      pack_id: packId,
      display_name: packName,
      status: packStatus,
      catalog_available: packObj.catalog_available,
      installed: packObj.installed,
      enabled: packObj.enabled,
      detail: packDetail,
      target_section: asNonEmptyString(packObj.target_section) ?? SettingsSection.Extensions,
      focus_target: packFocus,
    },
    connectors,
    daily_loop: {
      status: loopStatus,
      configured_instance_count: configuredCount,
      enabled_instance_count: enabledCount,
      dossier_scheduler_ready: loopObj.dossier_scheduler_ready,
      morning_briefing_scheduler_ready: loopObj.morning_briefing_scheduler_ready,
      last_dossier_at: asNullableString(loopObj.last_dossier_at),
      last_dossier_date: asNullableString(loopObj.last_dossier_date),
      detail: loopDetail,
    },
  };
}

function readinessBadgeTone(state: ProactiveReadinessState): BadgeTone {
  switch (state) {
    case ProactiveReadinessState.Ready:
      return BadgeTone.Ready;
    case ProactiveReadinessState.Offline:
      return BadgeTone.NeedsYou;
    case ProactiveReadinessState.NeedsSetup:
    default:
      return BadgeTone.Off;
  }
}

function readinessBadgeLabel(state: ProactiveReadinessState): string {
  switch (state) {
    case ProactiveReadinessState.Ready:
      return "READY";
    case ProactiveReadinessState.Offline:
      return "OFFLINE";
    case ProactiveReadinessState.NeedsSetup:
    default:
      return "NEEDS SETUP";
  }
}

export function ProactiveReadinessCard({
  bridge,
  onOpenSettings,
  onRunDossierNow,
  runningDossier = false,
  refreshToken = 0,
}: ProactiveReadinessCardProps) {
  const [mobileLockState, setMobileLockState] = useState<{
    bridge: SeraphHostBridge;
    locked: boolean;
  } | null>(null);
  const mobileLocked =
    mobileLockState && mobileLockState.bridge === bridge ? mobileLockState.locked : null;
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [readiness, setReadiness] = useState<ProactiveResearchReadiness | null>(null);

  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const openSettings =
    onOpenSettings
    ?? (bridge.openSettings
      ? (section: SettingsSection, focusTarget?: string) =>
          bridge.openSettings?.(section, focusTarget)
      : undefined);

  useEffect(() => {
    mountedRef.current = true;
    let active = true;
    setReadiness(null);
    setError(null);
    void isMobilePairingActive(bridge).then((locked) => {
      if (active && mountedRef.current) {
        setMobileLockState({ bridge, locked });
      }
    });
    return () => {
      active = false;
      mountedRef.current = false;
      loadSeqRef.current += 1;
      abortRef.current?.abort();
    };
  }, [bridge]);

  const loadReadiness = useCallback(async () => {
    if (mobileLocked !== false) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++loadSeqRef.current;
    const isCurrent = () =>
      mountedRef.current && seq === loadSeqRef.current && !controller.signal.aborted;

    setLoading(true);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/proactive-research/readiness", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!isCurrent()) return;
      if (!resp.ok) {
        if (resp.status === 404) {
          setError("Agency readiness endpoint is unavailable on this host.");
        } else {
          setError(humanizeError("Failed to load agency readiness", resp.status).summary);
        }
        setReadiness(null);
        return;
      }
      const raw: unknown = await resp.json();
      if (!isCurrent()) return;
      const parsed = parseProactiveReadinessPayload(raw);
      if (!parsed) {
        setError("Unexpected readiness payload received from backend.");
        setReadiness(null);
        return;
      }
      setReadiness(parsed);
    } catch (err) {
      if (!isCurrent()) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      setError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
      setReadiness(null);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge, mobileLocked]);

  useEffect(() => {
    if (mobileLocked === false) {
      void loadReadiness();
    }
  }, [loadReadiness, mobileLocked, refreshToken]);

  if (mobileLocked === null) {
    return null;
  }

  if (mobileLocked) {
    return (
      <PixelFrame
        variant={FrameVariant.Recessed}
        className="px-card"
        data-testid="proactive-readiness-mobile-locked"
      >
        <div className="px-muted">
          Agency readiness checks are managed from desktop or web while mobile pairing is active.
        </div>
      </PixelFrame>
    );
  }

  return (
    <PixelFrame
      variant={FrameVariant.Recessed}
      className="px-card"
      data-testid="proactive-readiness-card"
    >
      <div className="px-row-between">
        <strong>Live Agency &amp; Proactive Loop Readiness</strong>
        <div className="px-row-gap">
          {readiness ? (
            <PixelBadge
              tone={readinessBadgeTone(readiness.overall_status)}
              data-testid="readiness-overall-badge"
            >
              {readinessBadgeLabel(readiness.overall_status)}
            </PixelBadge>
          ) : null}
          <PixelButton
            variant={ButtonVariant.Ghost}
            disabled={loading}
            onClick={() => void loadReadiness()}
          >
            <span>{loading ? "Checking…" : "Refresh"}</span>
          </PixelButton>
        </div>
      </div>

      {error ? (
        <div className="px-muted" data-testid="proactive-readiness-error">
          {error}
        </div>
      ) : null}

      {readiness ? (
        <ul className="px-list">
          {/* 1. Paired Mac / Edge Node + Browser Relay */}
          <li className="px-list-item" data-testid="readiness-row-edge-nodes">
            <div className="px-row-between">
              <div className="px-row-gap">
                <strong>Paired Mac / Edge Node &amp; Browser Relay</strong>
                <PixelBadge tone={readinessBadgeTone(readiness.paired_edge_nodes.status)}>
                  {readinessBadgeLabel(readiness.paired_edge_nodes.status)}
                </PixelBadge>
              </div>
              {openSettings ? (
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  onClick={() =>
                    openSettings(
                      SettingsSection.Devices,
                      readiness.paired_edge_nodes.focus_target ?? undefined,
                    )
                  }
                >
                  <span>Open Devices</span>
                </PixelButton>
              ) : null}
            </div>
            <div className="px-muted">{readiness.paired_edge_nodes.detail}</div>
          </li>

          {/* 2. Browser Companion Pack (dsh-browser-agent) */}
          <li className="px-list-item" data-testid="readiness-row-browser-pack">
            <div className="px-row-between">
              <div className="px-row-gap">
                <strong>{readiness.browser_companion_pack.display_name}</strong>
                <PixelBadge tone={readinessBadgeTone(readiness.browser_companion_pack.status)}>
                  {readinessBadgeLabel(readiness.browser_companion_pack.status)}
                </PixelBadge>
              </div>
              {openSettings ? (
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  onClick={() =>
                    openSettings(
                      SettingsSection.Extensions,
                      readiness.browser_companion_pack.focus_target,
                    )
                  }
                >
                  <span>Open Extensions</span>
                </PixelButton>
              ) : null}
            </div>
            <div className="px-muted">{readiness.browser_companion_pack.detail}</div>
          </li>

          {/* 3. Personal Connectors */}
          <li className="px-list-item" data-testid="readiness-row-connectors">
            <div className="px-row-between">
              <strong>Personal Connectors</strong>
              {openSettings ? (
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => openSettings(SettingsSection.Connectors)}
                >
                  <span>Open Connectors</span>
                </PixelButton>
              ) : null}
            </div>
            <ul className="px-list">
              {readiness.connectors.map((connector) => (
                <li
                  key={connector.id}
                  className="px-row-between"
                  data-testid={`readiness-connector-${connector.id}`}
                >
                  <div className="px-row-gap">
                    <span>{connector.label}</span>
                    <PixelBadge tone={readinessBadgeTone(connector.status)}>
                      {readinessBadgeLabel(connector.status)}
                    </PixelBadge>
                    <span className="px-muted">{connector.detail}</span>
                  </div>
                  {openSettings && connector.status !== ProactiveReadinessState.Ready ? (
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      onClick={() =>
                        openSettings(
                          SettingsSection.Connectors,
                          connector.focus_target ?? connector.id,
                        )
                      }
                    >
                      <span>Connect</span>
                    </PixelButton>
                  ) : null}
                </li>
              ))}
            </ul>
          </li>

          {/* 4. Daily Research Dossier Loop */}
          <li className="px-list-item" data-testid="readiness-row-daily-loop">
            <div className="px-row-between">
              <div className="px-row-gap">
                <strong>Daily Research Dossier Loop</strong>
                <PixelBadge tone={readinessBadgeTone(readiness.daily_loop.status)}>
                  {readinessBadgeLabel(readiness.daily_loop.status)}
                </PixelBadge>
              </div>
              {onRunDossierNow ? (
                <PixelButton
                  variant={ButtonVariant.Primary}
                  disabled={runningDossier}
                  onClick={onRunDossierNow}
                >
                  <PixelIcon name={PixelIconName.Spark} />
                  <span>{runningDossier ? "Running…" : "Run Dossier Now"}</span>
                </PixelButton>
              ) : null}
            </div>
            <div className="px-muted">
              {readiness.daily_loop.detail}
              {readiness.daily_loop.last_dossier_date
                ? ` · Last dossier: ${readiness.daily_loop.last_dossier_date}`
                : ""}
            </div>
          </li>
        </ul>
      ) : loading ? (
        <div className="px-muted">Checking agency readiness…</div>
      ) : null}
    </PixelFrame>
  );
}
