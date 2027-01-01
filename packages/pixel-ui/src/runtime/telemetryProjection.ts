import { InputLaneState } from "../components/DesktopControlLaneCard";
import {
  humanizeModelProfile,
  humanizeProviderPolicy,
  humanizeReadinessReason,
  humanizeToolName,
} from "../lib/humanErrors";
import {
  CompanionState,
  DedicatedBrowserProfileState,
  MeshNodeStatus,
  MessageKind,
  ReviewedConnectionState,
  SettingsSection,
} from "../types";
import type { ChatSnapshot } from "./hostBridge";

export enum SystemNodeKind {
  SeraphCore = "seraph_core",
  ModelRoute = "model_route",
  DeviceNode = "device_node",
  McpServer = "mcp_server",
  Connector = "connector",
  BrowserLane = "browser_lane",
  DesktopLane = "desktop_lane",
  MemoryStore = "memory_store",
}

export enum SystemNodeStatus {
  Active = "active",
  Ready = "ready",
  Attention = "attention",
  Offline = "offline",
  Disabled = "disabled",
}

export interface DeviceMeshNodeLike {
  node_id?: string;
  id?: string;
  label?: string;
  name?: string;
  kind?: string;
  platform?: string;
  status?: MeshNodeStatus | string;
  connected?: boolean;
  paired?: boolean;
  revoked?: boolean;
  degraded_state?: string | null;
  capabilities?: ReadonlyArray<string>;
  mcp_servers?: ReadonlyArray<string>;
  spool_count?: number;
}

export interface McpServerStatusLike {
  url?: string;
  description?: string;
  enabled?: boolean;
  connected?: boolean;
  tool_count?: number;
  managed_by_mcp_host?: boolean;
  error?: string | null;
}

export interface ConnectorConnectionLike {
  state?: ReviewedConnectionState | string;
  account_label?: string | null;
}

export interface ConnectorSummaryLike {
  connector_id?: string;
  id?: string;
  display_name?: string;
  name?: string;
  enabled?: boolean;
  runtime?: boolean;
  available?: boolean;
  unavailable_reason?: string | null;
  connections?: ReadonlyArray<ConnectorConnectionLike>;
}

export interface BrowserLaneStatusLike {
  configured?: boolean;
  state?: DedicatedBrowserProfileState | string;
  profile_slug?: string | null;
  active_session_id?: string | null;
  unclosed_session_id?: string | null;
  kill_switch_active?: boolean;
  allowed_origins?: ReadonlyArray<string>;
}

export interface DesktopLaneGrantLike {
  app_id?: string;
  allowed_actions?: ReadonlyArray<string>;
}

export interface DesktopLaneStatusLike {
  enabled?: boolean;
  lane_state?: InputLaneState | string;
  active_holder?: string | null;
  adapter_available?: boolean;
  grants?: ReadonlyArray<DesktopLaneGrantLike>;
  recent_ledger_count?: number;
  in_doubt_count?: number;
}

export interface SystemTelemetryNode {
  id: string;
  kind: SystemNodeKind;
  label: string;
  status: SystemNodeStatus;
  summary: string;
  detail: string;
  meta?: Record<string, string>;
  targetSection?: SettingsSection;
  count?: number;
}

export interface SystemTelemetryEdge {
  id: string;
  fromId: string;
  toId: string;
  status: SystemNodeStatus;
  active: boolean;
  label?: string;
}

export interface RuntimeTelemetryInput {
  snapshot?: ChatSnapshot;
  runtimeStatusPayload?: Record<string, unknown> | null;
  nodes?: ReadonlyArray<DeviceMeshNodeLike>;
  mcpServers?: Readonly<Record<string, McpServerStatusLike>>;
  connectors?: ReadonlyArray<ConnectorSummaryLike>;
  browserLane?: BrowserLaneStatusLike | null;
  desktopLane?: DesktopLaneStatusLike | null;
  memoryFactCount?: number | null;
  pendingApprovalsCount?: number;
}

export interface RuntimeTelemetryProjection {
  center: SystemTelemetryNode;
  nodes: SystemTelemetryNode[];
  edges: SystemTelemetryEdge[];
  activityLabel: string;
  activeCount: number;
  attentionCount: number;
  offlineCount: number;
}

const SERAPH_CORE_ID = "seraph-core";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readString(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function readBoolean(record: Record<string, unknown>, key: string): boolean | null {
  const value = record[key];
  return typeof value === "boolean" ? value : null;
}

function readStringArray(record: Record<string, unknown>, key: string): string[] {
  const value = record[key];
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
}

function findRunningToolName(snapshot: ChatSnapshot | undefined): string | null {
  if (!snapshot || !Array.isArray(snapshot.messages)) return null;
  for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
    const msg = snapshot.messages[i];
    if (msg && msg.kind === MessageKind.Tool && msg.toolCard?.status === "running") {
      const name = msg.toolCard.toolName?.trim();
      if (name) return name;
    }
  }
  return null;
}

function isActiveVoiceState(state: CompanionState | undefined): boolean {
  return (
    state === CompanionState.Listening
    || state === CompanionState.Speaking
    || state === CompanionState.Thinking
  );
}

function buildEdgeLabel(status: SystemNodeStatus, active: boolean): string | undefined {
  if (status === SystemNodeStatus.Attention) return "Attention";
  if (status === SystemNodeStatus.Offline) return "Offline";
  if (status === SystemNodeStatus.Disabled) return "Off";
  if (active) return "Live";
  return undefined;
}

function buildModelRouteNode(
  input: RuntimeTelemetryInput,
  centerActive: boolean,
): SystemTelemetryNode | null {
  const payload = isRecord(input.runtimeStatusPayload) ? input.runtimeStatusPayload : null;
  const effective = payload && isRecord(payload.effective_runtime) ? payload.effective_runtime : null;
  const readiness = effective && isRecord(effective.inference_readiness)
    ? effective.inference_readiness
    : payload && isRecord(payload.inference_readiness)
      ? payload.inference_readiness
      : null;
  const snapStatus = input.snapshot?.runtimeStatus;

  if (!payload && !snapStatus) {
    return null;
  }

  const rawPolicy =
    (effective
      ? readString(effective, "active_provider_policy")
        ?? readString(effective, "provider_policy")
        ?? readString(effective, "provider")
      : null)
    ?? (payload
      ? readString(payload, "active_provider_policy")
        ?? readString(payload, "provider_policy")
        ?? readString(payload, "provider")
      : null);

  const rawProfile =
    (effective
      ? readString(effective, "configured_profile")
        ?? readString(effective, "profile_id")
        ?? readString(effective, "profile")
      : null)
    ?? (payload ? readString(payload, "configured_profile") : null);

  const rawModel =
    (effective
      ? readString(effective, "model_label")
        ?? readString(effective, "configured_model")
        ?? readString(effective, "model_id")
        ?? readString(effective, "model")
      : null)
    ?? (payload
      ? readString(payload, "model_label")
        ?? readString(payload, "configured_model")
        ?? readString(payload, "model_id")
        ?? readString(payload, "model")
      : null);

  const rawReadinessStatus = readiness ? readString(readiness, "status") : null;
  const readinessReasons = readiness ? readStringArray(readiness, "reasons") : [];
  const rawState =
    rawReadinessStatus
    ?? (effective ? readString(effective, "status") ?? readString(effective, "state") : null)
    ?? (payload ? readString(payload, "status") ?? readString(payload, "state") : null);
  const rawReason =
    readinessReasons[0]
    ?? (effective ? readString(effective, "reason") ?? readString(effective, "detail") : null)
    ?? (payload ? readString(payload, "reason") ?? readString(payload, "detail") : null);

  const explicitReady =
    (effective ? readBoolean(effective, "inference_ready") ?? readBoolean(effective, "ready") : null)
    ?? (rawReadinessStatus !== null ? rawReadinessStatus.toLowerCase() === "ready" : null)
    ?? (payload ? readBoolean(payload, "inference_ready") ?? readBoolean(payload, "ready") : null)
    ?? (typeof snapStatus?.ready === "boolean" ? snapStatus.ready : null);

  const normalizedPolicy = rawPolicy?.toLowerCase() ?? "";
  const normalizedState = rawState?.toLowerCase() ?? "";

  let status: SystemNodeStatus;
  if (normalizedPolicy === "disabled" || normalizedState === "disabled") {
    status = SystemNodeStatus.Disabled;
  } else if (input.snapshot?.connected === false) {
    status = SystemNodeStatus.Offline;
  } else if (
    normalizedState === "error"
    || normalizedState === "degraded"
    || normalizedState === "attention"
    || normalizedState === "blocked"
    || normalizedState === "unready"
    || normalizedState === "not_ready"
    || explicitReady === false
  ) {
    status = SystemNodeStatus.Attention;
  } else if (explicitReady === true && centerActive) {
    status = SystemNodeStatus.Active;
  } else if (explicitReady === true) {
    status = SystemNodeStatus.Ready;
  } else {
    status = SystemNodeStatus.Offline;
  }

  const label = rawProfile ? humanizeModelProfile(rawProfile) : "Model Route";
  const summary = rawPolicy
    ? humanizeProviderPolicy(rawPolicy)
    : status === SystemNodeStatus.Ready || status === SystemNodeStatus.Active
      ? "Route ready"
      : status === SystemNodeStatus.Offline
        ? "Unavailable"
        : status === SystemNodeStatus.Disabled
          ? "Disabled"
          : snapStatus && !snapStatus.ready && snapStatus.label
            ? snapStatus.label
            : "Check model settings";
  const detail = rawReason
    ? humanizeReadinessReason(rawReason)
    : snapStatus?.detail || (rawModel ? `Configured model: ${rawModel}` : "Governed inference route.");

  const meta: Record<string, string> = {};
  if (rawPolicy) meta.Policy = humanizeProviderPolicy(rawPolicy);
  if (rawProfile) meta.Profile = rawProfile;
  if (rawModel) meta.Model = rawModel;
  if (rawState) meta.Readiness = rawState;

  return {
    id: "model-route",
    kind: SystemNodeKind.ModelRoute,
    label,
    status,
    summary,
    detail,
    meta: Object.keys(meta).length > 0 ? meta : undefined,
    targetSection: SettingsSection.Model,
  };
}

function resolveDeviceStatus(device: DeviceMeshNodeLike): SystemNodeStatus {
  const normalized = (device.status ?? "").trim().toLowerCase();
  if (
    device.revoked === true
    || normalized === MeshNodeStatus.Revoked
    || normalized === MeshNodeStatus.Unpaired
  ) {
    return SystemNodeStatus.Disabled;
  }
  if (normalized === MeshNodeStatus.Offline || device.connected === false) {
    return SystemNodeStatus.Offline;
  }
  if (
    Boolean(device.degraded_state)
    || normalized === MeshNodeStatus.Stale
    || normalized === "degraded"
    || normalized === "attention"
  ) {
    return SystemNodeStatus.Attention;
  }
  if (normalized === "active" || normalized === "busy") {
    return SystemNodeStatus.Active;
  }
  if (normalized === MeshNodeStatus.Online || device.connected === true) {
    return SystemNodeStatus.Ready;
  }
  // Fail closed when status/connected are unknown or missing.
  return SystemNodeStatus.Offline;
}

function buildDeviceNodes(devices: ReadonlyArray<DeviceMeshNodeLike> | undefined): SystemTelemetryNode[] {
  if (!Array.isArray(devices)) return [];
  const result: SystemTelemetryNode[] = [];
  for (let i = 0; i < devices.length; i += 1) {
    const device = devices[i];
    if (!device || typeof device !== "object") continue;
    const rawId = (device.node_id ?? device.id ?? `device-${i}`).trim();
    const label = (device.label ?? device.name ?? rawId).trim() || `Device ${i + 1}`;
    const status = resolveDeviceStatus(device);
    const meta: Record<string, string> = {};
    if (device.platform) meta.Platform = device.platform;
    if (device.kind) meta.Kind = device.kind;
    if (device.degraded_state) meta.Degraded = device.degraded_state;
    if (typeof device.spool_count === "number" && device.spool_count > 0) {
      meta.Spool = String(device.spool_count);
    }
    if (device.capabilities && device.capabilities.length > 0) {
      meta.Capabilities = device.capabilities.join(", ");
    }

    const summary = device.revoked
      ? "Revoked"
      : device.degraded_state
        ? `Degraded: ${device.degraded_state}`
        : device.platform
          ? `${device.platform} · ${status}`
          : status;

    result.push({
      id: `device:${rawId}`,
      kind: SystemNodeKind.DeviceNode,
      label,
      status,
      summary,
      detail: device.degraded_state
        ? `Device reported degraded state: ${device.degraded_state}.`
        : device.capabilities && device.capabilities.length > 0
          ? `Capabilities: ${device.capabilities.join(", ")}.`
          : "Paired Seraph mesh device.",
      meta: Object.keys(meta).length > 0 ? meta : undefined,
      targetSection: SettingsSection.Devices,
      count: typeof device.spool_count === "number" ? device.spool_count : undefined,
    });
  }
  return result;
}

function buildMcpServerNodes(
  mcpServers: Readonly<Record<string, McpServerStatusLike>> | undefined,
): SystemTelemetryNode[] {
  if (!isRecord(mcpServers)) return [];
  const result: SystemTelemetryNode[] = [];
  for (const [name, server] of Object.entries(mcpServers)) {
    if (!server || typeof server !== "object") continue;
    // Omit disabled optional MCP servers unless they carry an error needing attention.
    if (server.enabled === false && !server.error) continue;
    let status: SystemNodeStatus;
    if (server.error) {
      status = SystemNodeStatus.Attention;
    } else if (server.connected === true) {
      status = SystemNodeStatus.Ready;
    } else {
      // Fail closed when connected is false or unknown.
      status = SystemNodeStatus.Offline;
    }

    const meta: Record<string, string> = {};
    if (typeof server.tool_count === "number") meta.Tools = String(server.tool_count);
    if (server.managed_by_mcp_host !== undefined) {
      meta.Host = server.managed_by_mcp_host ? "mcp-host" : "legacy";
    }
    if (server.error) meta.Error = server.error;

    const summary = server.error
      ? "Needs attention"
      : server.connected !== true
        ? server.connected === false
          ? "Disconnected"
          : "Status unknown"
        : typeof server.tool_count === "number"
          ? `${server.tool_count} tool${server.tool_count === 1 ? "" : "s"} ready`
          : "Connected";

    result.push({
      id: `mcp:${name}`,
      kind: SystemNodeKind.McpServer,
      label: name,
      status,
      summary,
      detail: server.error
        ? `Server error: ${server.error}`
        : server.description || "Configured MCP tool server.",
      meta: Object.keys(meta).length > 0 ? meta : undefined,
      targetSection: SettingsSection.Mcp,
      count: typeof server.tool_count === "number" ? server.tool_count : undefined,
    });
  }
  return result;
}

function buildConnectorNodes(
  connectors: ReadonlyArray<ConnectorSummaryLike> | undefined,
): SystemTelemetryNode[] {
  if (!Array.isArray(connectors)) return [];
  const result: SystemTelemetryNode[] = [];
  for (let i = 0; i < connectors.length; i += 1) {
    const connector = connectors[i];
    if (!connector || typeof connector !== "object") continue;
    // Omit disabled connectors (e.g., Slack, Microsoft 365) from the radial map.
    if (connector.enabled === false) continue;
    const rawId = (connector.connector_id ?? connector.id ?? `connector-${i}`).trim();
    const label = (connector.display_name ?? connector.name ?? rawId).trim() || rawId;
    const connections: ReadonlyArray<ConnectorConnectionLike> = Array.isArray(connector.connections)
      ? connector.connections
      : [];
    // Omit unconfigured optional connectors (no links yet and available) from the radial map.
    if (connections.length === 0 && connector.available === true) continue;
    const hasNeedsReconnect = connections.some(
      (c) => c?.state === ReviewedConnectionState.NeedsReconnect || c?.state === ReviewedConnectionState.Revoking,
    );
    const hasActiveConn = connections.some((c) => c?.state === "active");
    const hasReadyConn = connections.some((c) => c?.state === ReviewedConnectionState.Ready);
    const activeOrReadyCount = connections.filter(
      (c) => c?.state !== ReviewedConnectionState.Revoked,
    ).length;
    const onlyRevokedConns = connections.length > 0
      && connections.every((c) => c?.state === ReviewedConnectionState.Revoked);
    const firstConnectedLabel = connections
      .find((c) => (c?.state === "active" || c?.state === ReviewedConnectionState.Ready) && typeof c?.account_label === "string" && c.account_label.trim())
      ?.account_label?.trim();

    let status: SystemNodeStatus;
    if (onlyRevokedConns) {
      status = SystemNodeStatus.Disabled;
    } else if (hasNeedsReconnect) {
      status = SystemNodeStatus.Attention;
    } else if (hasActiveConn) {
      status = SystemNodeStatus.Active;
    } else if (hasReadyConn) {
      status = SystemNodeStatus.Ready;
    } else if (connector.available === false) {
      status = connector.unavailable_reason ? SystemNodeStatus.Attention : SystemNodeStatus.Offline;
    } else if (connector.available === true && connections.length === 0) {
      // Installed != connected: show neutral grey Disabled (not red Offline or green Ready).
      status = SystemNodeStatus.Disabled;
    } else {
      // Fail closed on preparing/unknown connection states or missing availability.
      status = SystemNodeStatus.Offline;
    }

    const meta: Record<string, string> = {};
    if (activeOrReadyCount > 0) meta.Connections = String(activeOrReadyCount);
    if (firstConnectedLabel) meta.Account = firstConnectedLabel;
    if (connector.unavailable_reason) meta.Reason = connector.unavailable_reason;

    const summary = onlyRevokedConns
      ? "Revoked"
      : hasNeedsReconnect
        ? "Reconnect needed"
        : firstConnectedLabel && activeOrReadyCount === 1
          ? firstConnectedLabel
          : activeOrReadyCount > 0
            ? `${activeOrReadyCount} connection${activeOrReadyCount === 1 ? "" : "s"}`
            : connector.available === false
              ? "Unavailable"
              : connector.available === true
                ? "Not connected"
                : "Status unknown";

    result.push({
      id: `connector:${rawId}`,
      kind: SystemNodeKind.Connector,
      label,
      status,
      summary,
      detail: connector.unavailable_reason
        ? connector.unavailable_reason
        : onlyRevokedConns
          ? "All connector links are revoked."
          : activeOrReadyCount > 0
            ? `${activeOrReadyCount} reviewed connector link${activeOrReadyCount === 1 ? "" : "s"} configured.`
            : "Reviewed external service connector.",
      meta: Object.keys(meta).length > 0 ? meta : undefined,
      targetSection: SettingsSection.Connectors,
      count: activeOrReadyCount > 0 ? activeOrReadyCount : undefined,
    });
  }
  return result;
}

function buildBrowserLaneNode(lane: BrowserLaneStatusLike | null | undefined): SystemTelemetryNode | null {
  if (!lane || typeof lane !== "object") return null;
  const state = (lane.state ?? "").trim().toLowerCase();
  const hasAttention = lane.kill_switch_active === true || Boolean(lane.unclosed_session_id);
  // Omit unconfigured or disabled browser lane unless attention is needed.
  if (
    !hasAttention
    && (
      lane.configured === false
      || state === DedicatedBrowserProfileState.Disabled
      || state === DedicatedBrowserProfileState.Revoked
    )
  ) {
    return null;
  }
  let status: SystemNodeStatus;
  if (hasAttention) {
    status = SystemNodeStatus.Attention;
  } else if (state === DedicatedBrowserProfileState.Active || Boolean(lane.active_session_id)) {
    status = SystemNodeStatus.Active;
  } else if (state === DedicatedBrowserProfileState.Ready) {
    status = SystemNodeStatus.Ready;
  } else {
    status = SystemNodeStatus.Offline;
  }

  const meta: Record<string, string> = {};
  if (lane.profile_slug) meta.Profile = lane.profile_slug;
  if (lane.allowed_origins && lane.allowed_origins.length > 0) {
    meta.Origins = String(lane.allowed_origins.length);
  }
  if (lane.kill_switch_active) meta["Kill Switch"] = "Active";
  if (lane.unclosed_session_id) meta.Unclosed = lane.unclosed_session_id;

  const summary = lane.kill_switch_active
    ? "Kill switch active"
    : lane.unclosed_session_id
      ? "Unclosed session"
      : lane.active_session_id || state === DedicatedBrowserProfileState.Active
        ? "Session active"
        : state === DedicatedBrowserProfileState.Revoked
          ? "Profile revoked"
          : lane.configured === false || state === DedicatedBrowserProfileState.Disabled
            ? "Not configured"
            : state === DedicatedBrowserProfileState.Ready
              ? "Profile ready"
              : "Unavailable";

  return {
    id: "browser-lane",
    kind: SystemNodeKind.BrowserLane,
    label: "Browser Lane",
    status,
    summary,
    detail: lane.kill_switch_active
      ? "The dedicated browser kill switch is active and blocking new sessions."
      : lane.unclosed_session_id
        ? `Previous session ${lane.unclosed_session_id} needs closing before reuse.`
        : lane.profile_slug
          ? `Dedicated operator-owned browser profile: ${lane.profile_slug}.`
          : "Dedicated operator-owned browser automation lane.",
    meta: Object.keys(meta).length > 0 ? meta : undefined,
    targetSection: SettingsSection.Policies,
  };
}

function buildDesktopLaneNode(lane: DesktopLaneStatusLike | null | undefined): SystemTelemetryNode | null {
  if (!lane || typeof lane !== "object") return null;
  const laneState = (lane.lane_state ?? "").trim().toLowerCase();
  const inDoubtCount =
    typeof lane.in_doubt_count === "number" && Number.isFinite(lane.in_doubt_count)
      ? Math.max(0, Math.floor(lane.in_doubt_count))
      : 0;

  const hasAttention = laneState === InputLaneState.Revoked || inDoubtCount > 0;
  // Omit disabled optional desktop lane unless revoked or actions are in doubt.
  if (lane.enabled === false && !hasAttention) return null;

  let status: SystemNodeStatus;
  if (hasAttention) {
    status = SystemNodeStatus.Attention;
  } else if (lane.adapter_available === false) {
    status = SystemNodeStatus.Offline;
  } else if (laneState === InputLaneState.Held) {
    status = SystemNodeStatus.Active;
  } else if (
    laneState === InputLaneState.Idle
    && lane.enabled === true
    && lane.adapter_available === true
  ) {
    status = SystemNodeStatus.Ready;
  } else {
    // Fail closed for empty/incomplete desktop status payloads.
    status = SystemNodeStatus.Offline;
  }

  const meta: Record<string, string> = {};
  if (laneState) meta.Lane = laneState;
  if (lane.active_holder) meta.Holder = lane.active_holder;
  if (typeof lane.adapter_available === "boolean") {
    meta.Adapter = lane.adapter_available ? "Available" : "Unavailable";
  }
  if (Array.isArray(lane.grants)) meta.Grants = String(lane.grants.length);
  if (typeof lane.recent_ledger_count === "number") meta.Ledger = String(lane.recent_ledger_count);
  if (inDoubtCount > 0) meta["In Doubt"] = String(inDoubtCount);

  const summary = laneState === InputLaneState.Revoked
    ? "Lane revoked"
    : inDoubtCount > 0
      ? `${inDoubtCount} action${inDoubtCount === 1 ? "" : "s"} in doubt`
      : lane.enabled === false
        ? "Disabled"
        : lane.adapter_available === false
          ? "Adapter unavailable"
          : laneState === InputLaneState.Held
            ? lane.active_holder
              ? `Held by ${lane.active_holder}`
              : "Input lane held"
            : status === SystemNodeStatus.Ready
              ? "Lane ready"
              : "Status unavailable";

  const detail = laneState === InputLaneState.Revoked
    ? "The desktop input lane has been revoked and cannot accept new actions."
    : inDoubtCount > 0
      ? `${inDoubtCount} desktop action${inDoubtCount === 1 ? " is" : "s are"} marked in doubt and need review.`
      : lane.adapter_available === false
        ? "The desktop control adapter is unavailable on this host."
        : status === SystemNodeStatus.Offline
          ? "Desktop control status could not be verified."
          : "Operator-governed desktop control lane.";

  return {
    id: "desktop-lane",
    kind: SystemNodeKind.DesktopLane,
    label: "Desktop Lane",
    status,
    summary,
    detail,
    meta: Object.keys(meta).length > 0 ? meta : undefined,
    targetSection: SettingsSection.Devices,
    count: inDoubtCount > 0 ? inDoubtCount : undefined,
  };
}

function buildMemoryStoreNode(
  memoryFactCount: number | null | undefined,
  connected: boolean | undefined,
): SystemTelemetryNode | null {
  if (memoryFactCount === null || memoryFactCount === undefined || !Number.isFinite(memoryFactCount)) {
    return null;
  }
  const count = Math.max(0, Math.floor(memoryFactCount));
  const status = connected === false ? SystemNodeStatus.Offline : SystemNodeStatus.Ready;

  return {
    id: "memory-store",
    kind: SystemNodeKind.MemoryStore,
    label: "Memory Store",
    status,
    summary: `${count} saved record${count === 1 ? "" : "s"}`,
    detail: connected === false
      ? "Host is offline; local memory store cannot be queried right now."
      : `Canonical local memory currently tracks ${count} structured record${count === 1 ? "" : "s"}.`,
    meta: { Records: String(count) },
    count,
  };
}

export function buildRuntimeTelemetryProjection(
  input: RuntimeTelemetryInput,
): RuntimeTelemetryProjection {
  const safeInput = input ?? {};
  const snapshot = safeInput.snapshot;
  const approvals =
    typeof safeInput.pendingApprovalsCount === "number" && Number.isFinite(safeInput.pendingApprovalsCount)
      ? Math.max(0, Math.floor(safeInput.pendingApprovalsCount))
      : 0;

  const runningToolName = findRunningToolName(snapshot);
  const voiceState = snapshot?.voiceState;
  const voiceError = snapshot?.voiceError?.trim() || null;
  const connected = snapshot?.connected;

  let centerStatus: SystemNodeStatus;
  if (approvals > 0 || voiceError !== null || voiceState === CompanionState.Alert) {
    centerStatus = SystemNodeStatus.Attention;
  } else if (connected === false) {
    centerStatus = SystemNodeStatus.Offline;
  } else if (runningToolName !== null || snapshot?.busy === true || isActiveVoiceState(voiceState)) {
    centerStatus = SystemNodeStatus.Active;
  } else if (snapshot?.runtimeStatus?.ready === false) {
    centerStatus = SystemNodeStatus.Attention;
  } else {
    centerStatus = SystemNodeStatus.Ready;
  }

  let activityLabel: string;
  if (approvals > 0) {
    activityLabel = `${approvals} approval${approvals === 1 ? "" : "s"} waiting`;
  } else if (voiceError !== null) {
    activityLabel = "Voice needs attention";
  } else if (voiceState === CompanionState.Alert) {
    activityLabel = "Needs you";
  } else if (connected === false) {
    activityLabel = "Disconnected";
  } else if (runningToolName !== null) {
    activityLabel = `Running ${humanizeToolName(runningToolName)}`;
  } else if (voiceState === CompanionState.Listening) {
    activityLabel = "Listening";
  } else if (voiceState === CompanionState.Speaking) {
    activityLabel = "Speaking";
  } else if (voiceState === CompanionState.Thinking) {
    activityLabel = "Thinking";
  } else if (snapshot?.busy === true) {
    activityLabel = "Working on a turn";
  } else if (snapshot?.runtimeStatus?.ready === false) {
    activityLabel =
      snapshot.runtimeStatus.detail?.trim()
      || snapshot.runtimeStatus.label?.trim()
      || "Setup needed";
  } else {
    activityLabel = "Ready";
  }

  const centerMeta: Record<string, string> = {
    Connection: connected === false ? "Offline" : connected === true ? "Connected" : "Unknown",
    Activity: activityLabel,
  };
  if (voiceState) centerMeta.Voice = voiceState;
  if (approvals > 0) centerMeta["Pending Approvals"] = String(approvals);
  if (voiceError) centerMeta["Voice Error"] = voiceError;

  const center: SystemTelemetryNode = {
    id: SERAPH_CORE_ID,
    kind: SystemNodeKind.SeraphCore,
    label: "Seraph Core",
    status: centerStatus,
    summary: activityLabel,
    detail: voiceError
      ? voiceError
      : approvals > 0
        ? `${approvals} pending action approval${approvals === 1 ? "" : "s"} waiting for review.`
        : snapshot?.runtimeStatus?.detail || "Local-first guardian runtime and policy host.",
    meta: centerMeta,
    count: approvals > 0 ? approvals : undefined,
  };

  const centerWorking =
    centerStatus === SystemNodeStatus.Active
    && (runningToolName !== null || snapshot?.busy === true || voiceState === CompanionState.Thinking);

  const nodes: SystemTelemetryNode[] = [];
  const modelRoute = buildModelRouteNode(safeInput, centerWorking);
  if (modelRoute) nodes.push(modelRoute);
  nodes.push(...buildDeviceNodes(safeInput.nodes));
  nodes.push(...buildMcpServerNodes(safeInput.mcpServers));
  nodes.push(...buildConnectorNodes(safeInput.connectors));
  const browserLane = buildBrowserLaneNode(safeInput.browserLane);
  if (browserLane) nodes.push(browserLane);
  const desktopLane = buildDesktopLaneNode(safeInput.desktopLane);
  if (desktopLane) nodes.push(desktopLane);
  const memoryStore = buildMemoryStoreNode(safeInput.memoryFactCount, connected);
  if (memoryStore) nodes.push(memoryStore);

  const edges: SystemTelemetryEdge[] = nodes.map((node) => {
    const active = node.status === SystemNodeStatus.Active;
    return {
      id: `edge:${SERAPH_CORE_ID}->${node.id}`,
      fromId: SERAPH_CORE_ID,
      toId: node.id,
      status: node.status,
      active,
      label: buildEdgeLabel(node.status, active),
    };
  });

  const allNodes = [center, ...nodes];
  let activeCount = 0;
  let attentionCount = 0;
  let offlineCount = 0;
  for (const node of allNodes) {
    if (node.status === SystemNodeStatus.Active) activeCount += 1;
    else if (node.status === SystemNodeStatus.Attention) attentionCount += 1;
    else if (node.status === SystemNodeStatus.Offline) offlineCount += 1;
  }

  return {
    center,
    nodes,
    edges,
    activityLabel,
    activeCount,
    attentionCount,
    offlineCount,
  };
}
