import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  buildRuntimeTelemetryProjection,
  SystemNodeKind,
  SystemNodeStatus,
  type BrowserLaneStatusLike,
  type ConnectorSummaryLike,
  type DesktopLaneStatusLike,
  type DeviceMeshNodeLike,
  type McpServerStatusLike,
  type RuntimeTelemetryProjection,
  type SystemTelemetryNode,
} from "../runtime/telemetryProjection";
import "../styles/systemMap.css";
import { BadgeTone, ButtonVariant, CompanionState, type SettingsSection } from "../types";
import { CompanionPortrait, PixelBadge, PixelButton } from "./primitives";

export enum SystemMapVariant {
  SystemPanel = "system_panel",
  CompanionCanvas = "companion_canvas",
}

export interface SystemMapCanvasProps {
  bridge?: SeraphHostBridge;
  snapshot?: ChatSnapshot;
  projection?: RuntimeTelemetryProjection;
  pendingApprovalsCount?: number;
  variant?: SystemMapVariant;
  companionState?: CompanionState;
  rms?: number;
  paused?: boolean;
  onOpenControls?: () => void;
  onOpenSettings?: (section?: SettingsSection, focusTarget?: string) => void;
  className?: string;
}

interface NodePosition {
  x: number;
  y: number;
}

interface DragState {
  pointerId: number;
  startX: number;
  startY: number;
  originPanX: number;
  originPanY: number;
  moved: boolean;
  captured: boolean;
}

interface FetchedTelemetryState {
  runtimeStatusPayload: Record<string, unknown> | null;
  nodes: DeviceMeshNodeLike[];
  mcpServers: Record<string, McpServerStatusLike>;
  connectors: ConnectorSummaryLike[];
  browserLane: BrowserLaneStatusLike | null;
  desktopLane: DesktopLaneStatusLike | null;
  memoryFactCount: number | null;
}

interface SafeFetchResult {
  ok: boolean;
  status: number | null;
  data: unknown | null;
  aborted: boolean;
}

export const VIEW_W = 900;
export const VIEW_H = 620;
export const CENTER_X = VIEW_W / 2;
export const CENTER_Y = VIEW_H / 2;
const MIN_ZOOM = 0.6;
const MAX_ZOOM = 1.8;
const ZOOM_STEP = 0.2;
const DRAG_THRESHOLD_PX = 5;
const TOTAL_FETCH_ENDPOINTS = 7;

const FORBIDDEN_RECORD_KEYS = new Set(["__proto__", "constructor", "prototype"]);

let telemetryCacheByBridge = new WeakMap<SeraphHostBridge, FetchedTelemetryState>();

export function resetSystemMapTelemetryCacheForTest(): void {
  telemetryCacheByBridge = new WeakMap<SeraphHostBridge, FetchedTelemetryState>();
}

const EMPTY_FETCHED_STATE: FetchedTelemetryState = {
  runtimeStatusPayload: null,
  nodes: [],
  mcpServers: {},
  connectors: [],
  browserLane: null,
  desktopLane: null,
  memoryFactCount: null,
};

const NODE_KIND_LABELS: Readonly<Record<SystemNodeKind, string>> = {
  [SystemNodeKind.SeraphCore]: "Core Host",
  [SystemNodeKind.ModelRoute]: "Model Route",
  [SystemNodeKind.DeviceNode]: "Device Node",
  [SystemNodeKind.McpServer]: "MCP Server",
  [SystemNodeKind.Connector]: "Connector",
  [SystemNodeKind.BrowserLane]: "Browser Lane",
  [SystemNodeKind.DesktopLane]: "Desktop Lane",
  [SystemNodeKind.MemoryStore]: "Memory Store",
};

const STATUS_LABELS: Readonly<Record<SystemNodeStatus, string>> = {
  [SystemNodeStatus.Active]: "Active",
  [SystemNodeStatus.Ready]: "Ready",
  [SystemNodeStatus.Attention]: "Attention",
  [SystemNodeStatus.Offline]: "Offline",
  [SystemNodeStatus.Disabled]: "Disabled",
};

function statusToBadgeTone(status: SystemNodeStatus): BadgeTone {
  switch (status) {
    case SystemNodeStatus.Active:
      return BadgeTone.Working;
    case SystemNodeStatus.Ready:
      return BadgeTone.Ready;
    case SystemNodeStatus.Attention:
      return BadgeTone.NeedsYou;
    case SystemNodeStatus.Offline:
      return BadgeTone.Blocked;
    case SystemNodeStatus.Disabled:
    default:
      return BadgeTone.Off;
  }
}

enum PcbTraceTone {
  Cobalt = "cobalt",
  Gold = "gold",
}

interface PcbTraceSpec {
  id: string;
  d: string;
  tone: PcbTraceTone;
  vias: ReadonlyArray<readonly [number, number]>;
  signal?: boolean;
}

const PCB_BUS_TRACES: ReadonlyArray<PcbTraceSpec> = [
  // Left upper/mid/lower multi-lane motherboard buses
  { id: "l-top-c", d: "M 155 154 L 118 154 L 84 120 L 22 120", tone: PcbTraceTone.Cobalt, vias: [[84, 120], [22, 120]], signal: true },
  { id: "l-top-g", d: "M 164 170 L 112 170 L 76 134 L 22 134", tone: PcbTraceTone.Gold, vias: [[112, 170], [22, 134]] },
  { id: "l-mid-c", d: "M 134 252 L 72 252 L 46 226 L 16 226", tone: PcbTraceTone.Cobalt, vias: [[72, 252], [16, 226]], signal: true },
  { id: "l-mid-g", d: "M 134 268 L 78 268 L 52 294 L 16 294", tone: PcbTraceTone.Gold, vias: [[78, 268], [16, 294]], signal: true },
  { id: "l-bot-c", d: "M 162 350 L 114 350 L 82 382 L 24 382", tone: PcbTraceTone.Cobalt, vias: [[114, 350], [24, 382]] },
  { id: "l-bot-g", d: "M 176 368 L 124 368 L 92 400 L 24 400", tone: PcbTraceTone.Gold, vias: [[92, 400], [24, 400]] },
  // Right upper/mid/lower multi-lane motherboard buses
  { id: "r-top-c", d: "M 605 154 L 642 154 L 676 120 L 738 120", tone: PcbTraceTone.Cobalt, vias: [[676, 120], [738, 120]], signal: true },
  { id: "r-top-g", d: "M 596 170 L 648 170 L 684 134 L 738 134", tone: PcbTraceTone.Gold, vias: [[648, 170], [738, 134]] },
  { id: "r-mid-c", d: "M 626 252 L 688 252 L 714 226 L 744 226", tone: PcbTraceTone.Cobalt, vias: [[688, 252], [744, 226]], signal: true },
  { id: "r-mid-g", d: "M 626 268 L 682 268 L 708 294 L 744 294", tone: PcbTraceTone.Gold, vias: [[682, 268], [744, 294]], signal: true },
  { id: "r-bot-c", d: "M 598 350 L 646 350 L 678 382 L 736 382", tone: PcbTraceTone.Cobalt, vias: [[646, 350], [736, 382]] },
  { id: "r-bot-g", d: "M 584 368 L 636 368 L 668 400 L 736 400", tone: PcbTraceTone.Gold, vias: [[668, 400], [736, 400]] },
  // Vertical north/south trunk rails (offset cleanly clear of 0° / 180° degree labels)
  { id: "n-trunk-c", d: "M 340 24 L 340 12 L 298 12", tone: PcbTraceTone.Cobalt, vias: [[298, 12]] },
  { id: "n-trunk-g", d: "M 420 24 L 420 12 L 462 12", tone: PcbTraceTone.Gold, vias: [[462, 12]] },
  { id: "s-trunk-c", d: "M 340 496 L 340 508 L 298 508", tone: PcbTraceTone.Cobalt, vias: [[298, 508]] },
  { id: "s-trunk-g", d: "M 420 496 L 420 508 L 462 508", tone: PcbTraceTone.Gold, vias: [[462, 508]] },
  // Corner framing PCB rails
  { id: "nw-rail", d: "M 18 68 L 132 68 L 182 118", tone: PcbTraceTone.Gold, vias: [[18, 68], [132, 68]] },
  { id: "ne-rail", d: "M 742 68 L 628 68 L 578 118", tone: PcbTraceTone.Gold, vias: [[742, 68], [628, 68]] },
  { id: "sw-rail", d: "M 18 452 L 132 452 L 182 402", tone: PcbTraceTone.Cobalt, vias: [[18, 452], [132, 452]] },
  { id: "se-rail", d: "M 742 452 L 628 452 L 578 402", tone: PcbTraceTone.Cobalt, vias: [[742, 452], [628, 452]] },
];

const VERNIER_TICKS = Array.from({ length: 72 }, (_, idx) => idx * 5);
const DEGREE_LABELS = [0, 60, 120, 180, 240, 300];
const OSC_BARS = Array.from({ length: 60 }, (_, idx) => idx * 6);

export function computeRadialPositions(nodes: ReadonlyArray<SystemTelemetryNode>): Map<string, NodePosition> {
  const positions = new Map<string, NodePosition>();
  const count = nodes.length;
  if (count === 0) return positions;

  if (count === 1) {
    positions.set(nodes[0].id, {
      x: CENTER_X,
      y: CENTER_Y - 190,
    });
    return positions;
  }

  // Keep every 196x64 node strictly inside [10, VIEW_W - 10] x [10, VIEW_H - 10],
  // clear of the companion center angel + caption rect, and free of pairwise overlap.
  if (count <= 10) {
    const rx = 335;
    const ry = 260;
    for (let i = 0; i < count; i += 1) {
      const angle = -Math.PI / 2 + (i * 2 * Math.PI) / count;
      positions.set(nodes[i].id, {
        x: Math.round(CENTER_X + Math.cos(angle) * rx),
        y: Math.round(CENTER_Y + Math.sin(angle) * ry),
      });
    }
    return positions;
  }

  // For 11+ nodes, place up to 4 inner nodes in cardinal gaps between the 10-node
  // outer ring and the companion center + caption exclusion rect.
  const innerSpecs: ReadonlyArray<NodePosition> = [
    { x: CENTER_X + 210, y: CENTER_Y },
    { x: CENTER_X - 210, y: CENTER_Y },
    { x: CENTER_X, y: CENTER_Y - 148 },
    { x: CENTER_X, y: CENTER_Y + 166 },
  ];
  const innerCount = Math.min(innerSpecs.length, count - 10);
  const outerCount = count - innerCount;

  for (let i = 0; i < innerCount; i += 1) {
    positions.set(nodes[i].id, innerSpecs[i]);
  }
  const outerRx = 340;
  const outerRy = 264;
  for (let j = 0; j < outerCount; j += 1) {
    const angle = -Math.PI / 2 + (j * 2 * Math.PI) / outerCount;
    positions.set(nodes[innerCount + j].id, {
      x: Math.round(CENTER_X + Math.cos(angle) * outerRx),
      y: Math.round(CENTER_Y + Math.sin(angle) * outerRy),
    });
  }
  return positions;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isAbortError(error: unknown, signal: AbortSignal): boolean {
  if (signal.aborted) return true;
  if (error instanceof DOMException && error.name === "AbortError") return true;
  if (error instanceof Error && error.name === "AbortError") return true;
  return false;
}

async function safeFetchJson(
  bridge: SeraphHostBridge,
  path: string,
  signal: AbortSignal,
): Promise<SafeFetchResult> {
  try {
    const resp = await bridge.apiFetch(path, { cache: "no-store", signal });
    if (!resp.ok) {
      return { ok: false, status: resp.status, data: null, aborted: false };
    }
    const data = await resp.json();
    return { ok: true, status: resp.status, data, aborted: false };
  } catch (error) {
    return { ok: false, status: null, data: null, aborted: isAbortError(error, signal) };
  }
}

function extractNodes(payload: unknown): DeviceMeshNodeLike[] {
  if (Array.isArray(payload)) return payload as DeviceMeshNodeLike[];
  if (!isRecord(payload)) return [];
  if (Array.isArray(payload.nodes)) return payload.nodes as DeviceMeshNodeLike[];
  if (Array.isArray(payload.pairings)) return payload.pairings as DeviceMeshNodeLike[];
  return [];
}

export function extractMcpServers(payload: unknown): Record<string, McpServerStatusLike> {
  const rawList = Array.isArray(payload)
    ? payload
    : isRecord(payload) && Array.isArray(payload.servers)
      ? payload.servers
      : null;
  if (rawList) {
    const result: Record<string, McpServerStatusLike> = Object.create(null);
    for (const entry of rawList) {
      if (!isRecord(entry)) continue;
      const rawName = typeof entry.name === "string"
        ? entry.name.trim()
        : typeof entry.id === "string"
          ? entry.id.trim()
          : "";
      if (!rawName || FORBIDDEN_RECORD_KEYS.has(rawName)) continue;
      result[rawName] = entry as McpServerStatusLike;
    }
    return { ...result };
  }
  if (!isRecord(payload)) return {};
  if (isRecord(payload.servers)) {
    const result: Record<string, McpServerStatusLike> = Object.create(null);
    for (const [key, value] of Object.entries(payload.servers)) {
      if (!key || FORBIDDEN_RECORD_KEYS.has(key) || !isRecord(value)) continue;
      result[key] = value as McpServerStatusLike;
    }
    return { ...result };
  }
  return {};
}

function extractConnectors(payload: unknown): ConnectorSummaryLike[] {
  if (Array.isArray(payload)) return payload as ConnectorSummaryLike[];
  if (isRecord(payload) && Array.isArray(payload.connectors)) {
    return payload.connectors as ConnectorSummaryLike[];
  }
  return [];
}

function extractMemoryFactCount(payload: unknown): number | null {
  if (Array.isArray(payload)) return payload.length;
  if (!isRecord(payload)) return null;
  if (typeof payload.total_count === "number" && Number.isFinite(payload.total_count)) {
    return payload.total_count;
  }
  if (typeof payload.total === "number" && Number.isFinite(payload.total)) return payload.total;
  if (typeof payload.count === "number" && Number.isFinite(payload.count)) return payload.count;
  if (Array.isArray(payload.records)) return payload.records.length;
  if (Array.isArray(payload.facts)) return payload.facts.length;
  if (Array.isArray(payload.items)) return payload.items.length;
  return null;
}

function unwrapResult(entry: PromiseSettledResult<SafeFetchResult> | undefined): SafeFetchResult {
  if (!entry || entry.status !== "fulfilled") {
    return { ok: false, status: null, data: null, aborted: false };
  }
  return entry.value;
}

export function SystemMapCanvas({
  bridge,
  snapshot,
  projection: projectionProp,
  pendingApprovalsCount,
  variant = SystemMapVariant.SystemPanel,
  companionState,
  rms = 0,
  paused = false,
  onOpenControls,
  onOpenSettings,
  className,
}: SystemMapCanvasProps) {
  const isCompanionCanvas = variant === SystemMapVariant.CompanionCanvas;
  const clampedRms = Number.isFinite(rms) ? Math.min(1, Math.max(0, rms)) : 0;
  const [documentVisible, setDocumentVisible] = useState(
    () => (typeof document === "undefined" ? true : document.visibilityState !== "hidden"),
  );

  useEffect(() => {
    if (typeof document === "undefined") return;
    const onVisibilityChange = () => {
      setDocumentVisible(document.visibilityState !== "hidden");
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, []);

  const effectivePaused = paused || !documentVisible;
  const [bridgeSnapshot, setBridgeSnapshot] = useState<ChatSnapshot | undefined>(() =>
    bridge?.getSnapshot(),
  );
  const initialCachedTelemetry = bridge && !projectionProp ? telemetryCacheByBridge.get(bridge) : undefined;
  const [fetched, setFetched] = useState<FetchedTelemetryState>(
    () => initialCachedTelemetry ?? EMPTY_FETCHED_STATE,
  );
  const fetchedRef = useRef<FetchedTelemetryState>(fetched);
  fetchedRef.current = fetched;
  const [initialLoadFailed, setInitialLoadFailed] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [mobileLocked, setMobileLocked] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [inspectorOpen, setInspectorOpen] = useState(!isCompanionCanvas);

  useEffect(() => {
    setInspectorOpen(!isCompanionCanvas);
  }, [isCompanionCanvas]);

  useEffect(() => {
    if (!isCompanionCanvas || !inspectorOpen || typeof window === "undefined") return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        event.preventDefault();
        setInspectorOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [isCompanionCanvas, inspectorOpen]);

  const dragRef = useRef<DragState | null>(null);
  const suppressClickRef = useRef(false);
  const fetchGenRef = useRef(0);
  const hasLoadedOnceRef = useRef(Boolean(initialCachedTelemetry));
  const abortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (!bridge || snapshot !== undefined) return undefined;
    setBridgeSnapshot(bridge.getSnapshot());
    return bridge.subscribe(() => {
      setBridgeSnapshot(bridge.getSnapshot());
    });
  }, [bridge, snapshot]);

  const fetchTelemetry = useCallback(async () => {
    if (!bridge || projectionProp) return;

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;

    const gen = fetchGenRef.current + 1;
    fetchGenRef.current = gen;
    setRefreshing(true);

    try {
      const pairedMobile = await isMobilePairingActive(bridge);
      if (!mountedRef.current || fetchGenRef.current !== gen || controller.signal.aborted) return;

      if (pairedMobile) {
        telemetryCacheByBridge.delete(bridge);
        setMobileLocked(true);
        setLoadError(null);
        setInitialLoadFailed(false);
        return;
      }

      setMobileLocked(false);

      const settled = await Promise.allSettled([
        safeFetchJson(bridge, "/api/runtime/status", controller.signal),
        safeFetchJson(bridge, "/api/nodes/mesh", controller.signal),
        safeFetchJson(bridge, "/api/mcp/servers", controller.signal),
        safeFetchJson(bridge, "/api/connectors", controller.signal),
        safeFetchJson(bridge, "/api/browser/dedicated-profile", controller.signal),
        safeFetchJson(bridge, "/api/desktop-control/status", controller.signal),
        safeFetchJson(bridge, "/api/memory/records?limit=1", controller.signal),
      ]);

      if (!mountedRef.current || fetchGenRef.current !== gen || controller.signal.aborted) return;

      const parsed = settled.map(unwrapResult);
      if (parsed.every((r) => r.aborted)) {
        return;
      }

      const [
        runtimeRes,
        nodesRes,
        mcpRes,
        connectorsRes,
        browserRes,
        desktopRes,
        memoryRes,
      ] = parsed;

      const successCount = parsed.filter((r) => r.ok).length;
      const failedCount = TOTAL_FETCH_ENDPOINTS - successCount;
      const hasAuthFailure = parsed.some((r) => r.status === 401 || r.status === 403);

      // Preserve prior successful telemetry when individual or refresh fetches fail.
      const prev = fetchedRef.current;
      const nextFetched: FetchedTelemetryState = {
        runtimeStatusPayload: runtimeRes.ok
          ? (isRecord(runtimeRes.data) ? runtimeRes.data : null)
          : prev.runtimeStatusPayload,
        nodes: nodesRes.ok ? extractNodes(nodesRes.data) : prev.nodes,
        mcpServers: mcpRes.ok ? extractMcpServers(mcpRes.data) : prev.mcpServers,
        connectors: connectorsRes.ok ? extractConnectors(connectorsRes.data) : prev.connectors,
        browserLane: browserRes.ok
          ? (isRecord(browserRes.data) ? (browserRes.data as BrowserLaneStatusLike) : null)
          : prev.browserLane,
        desktopLane: desktopRes.ok
          ? (isRecord(desktopRes.data) ? (desktopRes.data as DesktopLaneStatusLike) : null)
          : prev.desktopLane,
        memoryFactCount: memoryRes.ok ? extractMemoryFactCount(memoryRes.data) : prev.memoryFactCount,
      };
      fetchedRef.current = nextFetched;
      setFetched(nextFetched);

      if (successCount > 0) {
        hasLoadedOnceRef.current = true;
        telemetryCacheByBridge.set(bridge, nextFetched);
        setInitialLoadFailed(false);
      } else if (!hasLoadedOnceRef.current) {
        setInitialLoadFailed(true);
      }

      if (failedCount === 0) {
        setLoadError(null);
      } else if (hasAuthFailure && successCount === 0) {
        telemetryCacheByBridge.delete(bridge);
        setLoadError("Sign in is required to load live system telemetry.");
      } else if (hasAuthFailure) {
        setLoadError("Some system telemetry sources require sign-in or access.");
      } else if (successCount === 0) {
        setLoadError(
          hasLoadedOnceRef.current
            ? "Could not reach system telemetry endpoints. Showing last known state."
            : "Could not reach system telemetry endpoints.",
        );
      } else {
        setLoadError(
          `${failedCount} of ${TOTAL_FETCH_ENDPOINTS} telemetry sources could not be refreshed.`,
        );
      }
    } finally {
      if (mountedRef.current && fetchGenRef.current === gen) {
        setRefreshing(false);
      }
    }
  }, [bridge, projectionProp]);

  useEffect(() => {
    if (!bridge || projectionProp) return;
    const cached = telemetryCacheByBridge.get(bridge);
    const seed = cached ?? EMPTY_FETCHED_STATE;
    fetchedRef.current = seed;
    hasLoadedOnceRef.current = Boolean(cached);
    setFetched(seed);
    setInitialLoadFailed(false);
    setLoadError(null);
    setMobileLocked(false);
    void fetchTelemetry();
  }, [bridge, projectionProp, fetchTelemetry]);

  const effectiveSnapshot = snapshot ?? bridgeSnapshot;

  const projection = useMemo<RuntimeTelemetryProjection>(() => {
    if (projectionProp) return projectionProp;
    const adjustedSnapshot =
      initialLoadFailed && effectiveSnapshot
        ? { ...effectiveSnapshot, connected: false }
        : effectiveSnapshot;
    return buildRuntimeTelemetryProjection({
      snapshot: adjustedSnapshot,
      runtimeStatusPayload: fetched.runtimeStatusPayload,
      nodes: fetched.nodes,
      mcpServers: fetched.mcpServers,
      connectors: fetched.connectors,
      browserLane: fetched.browserLane,
      desktopLane: fetched.desktopLane,
      memoryFactCount: fetched.memoryFactCount,
      pendingApprovalsCount,
    });
  }, [projectionProp, effectiveSnapshot, fetched, initialLoadFailed, pendingApprovalsCount]);

  const positions = useMemo(() => computeRadialPositions(projection.nodes), [projection.nodes]);

  const allNodes = useMemo(
    () => [projection.center, ...projection.nodes],
    [projection.center, projection.nodes],
  );

  const selectedNode = useMemo<SystemTelemetryNode>(() => {
    if (selectedId) {
      const match = allNodes.find((n) => n.id === selectedId);
      if (match) return match;
    }
    return projection.center;
  }, [allNodes, projection.center, selectedId]);

  const nodePositions = useMemo(() => {
    const map = new Map<string, NodePosition>(positions);
    map.set(projection.center.id, { x: CENTER_X, y: CENTER_Y });
    return map;
  }, [positions, projection.center.id]);

  const handleZoomIn = () => {
    setZoom((z) => Math.min(MAX_ZOOM, Math.round((z + ZOOM_STEP) * 100) / 100));
  };

  const handleZoomOut = () => {
    setZoom((z) => Math.max(MIN_ZOOM, Math.round((z - ZOOM_STEP) * 100) / 100));
  };

  const handleZoomReset = () => {
    setZoom(1);
    setPan({ x: 0, y: 0 });
  };

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    // Let node buttons and floating overlays work natively without starting viewport drag/capture.
    const target = event.target as Element | null;
    if (
      target?.closest?.(".px-sysmap-node")
      || target?.closest?.(".px-sysmap-floating-top-left")
      || target?.closest?.(".px-sysmap-toolbar")
      || target?.closest?.(".px-sysmap-inspector")
      || target?.closest?.(".px-sysmap-banner")
    ) {
      return;
    }
    suppressClickRef.current = false;
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originPanX: pan.x,
      originPanY: pan.y,
      moved: false,
      captured: false,
    };
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (!drag.moved && Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
      drag.moved = true;
      setDragging(true);
      if (!drag.captured) {
        try {
          event.currentTarget.setPointerCapture?.(event.pointerId);
          drag.captured = true;
        } catch {
          // Safe fallback for environments without pointer capture support.
        }
      }
    }
    if (drag.moved) {
      setPan({ x: drag.originPanX + dx, y: drag.originPanY + dy });
    }
  };

  const releaseCaptureSafely = (target: HTMLDivElement, pointerId: number) => {
    try {
      if (target.hasPointerCapture?.(pointerId)) {
        target.releasePointerCapture?.(pointerId);
      }
    } catch {
      // Ignore release errors on cancelled/detached pointers.
    }
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    suppressClickRef.current = drag.moved;
    const wasMoved = drag.moved;
    const wasCaptured = drag.captured;
    dragRef.current = null;
    setDragging(false);
    if (wasCaptured) {
      releaseCaptureSafely(event.currentTarget, event.pointerId);
    }
    if (!wasMoved && isCompanionCanvas && inspectorOpen) {
      setInspectorOpen(false);
    }
  };

  const handlePointerCancel = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const wasCaptured = drag.captured;
    setPan({ x: drag.originPanX, y: drag.originPanY });
    suppressClickRef.current = false;
    dragRef.current = null;
    setDragging(false);
    if (wasCaptured) {
      releaseCaptureSafely(event.currentTarget, event.pointerId);
    }
  };

  const handleNodeSelect = (nodeId: string) => {
    if (suppressClickRef.current) {
      suppressClickRef.current = false;
      return;
    }
    setSelectedId(nodeId);
    setInspectorOpen(true);
  };

  const metaEntries = selectedNode.meta ? Object.entries(selectedNode.meta) : [];
  const effectiveCompanionState = companionState ?? effectiveSnapshot?.voiceState ?? CompanionState.Idle;
  const centerVoiceState =
    effectiveCompanionState === CompanionState.Idle && projection.center.status === SystemNodeStatus.Attention
      ? CompanionState.Alert
      : effectiveCompanionState;
  const astrolabeSpokes = useMemo(
    () => Array.from({ length: 8 }, (_, idx) => {
      const angle = (idx * Math.PI) / 4;
      return {
        x2: CENTER_X + Math.cos(angle) * 255,
        y2: CENTER_Y + Math.sin(angle) * 255,
      };
    }),
    [],
  );

  const rootClassName = [
    "px-sysmap",
    isCompanionCanvas ? "px-sysmap--companion" : "",
    className ?? "",
  ].filter(Boolean).join(" ");

  const inspectorActions =
    onOpenControls || (selectedNode.targetSection && onOpenSettings) ? (
      <div className="px-sysmap-inspector-actions">
        {selectedNode.targetSection && onOpenSettings ? (
          <PixelButton
            variant={ButtonVariant.Primary}
            compact
            data-testid="sysmap-inspector-settings"
            onClick={() => onOpenSettings(selectedNode.targetSection, selectedNode.id)}
          >
            Open Settings
          </PixelButton>
        ) : null}
        {onOpenControls ? (
          <PixelButton
            variant={ButtonVariant.Secondary}
            compact
            data-testid="sysmap-inspector-controls"
            onClick={onOpenControls}
          >
            Open Controls
          </PixelButton>
        ) : null}
      </div>
    ) : null;

  const inspectorCard = (
    <aside
      className={isCompanionCanvas ? "px-sysmap-inspector px-sysmap-inspector--floating" : "px-sysmap-inspector"}
      data-testid="sysmap-inspector"
      aria-label="Selected node details"
    >
      <div className="px-sysmap-inspector-header">
        <div>
          <div className="px-sysmap-inspector-kind">{NODE_KIND_LABELS[selectedNode.kind]}</div>
          <h3 className="px-sysmap-inspector-title">{selectedNode.label}</h3>
        </div>
        <div className="px-sysmap-inspector-header-right">
          <PixelBadge tone={statusToBadgeTone(selectedNode.status)}>
            {STATUS_LABELS[selectedNode.status]}
          </PixelBadge>
          {isCompanionCanvas ? (
            <PixelButton
              variant={ButtonVariant.Ghost}
              compact
              className="px-btn--icon"
              data-testid="sysmap-inspector-close"
              aria-label="Close inspector"
              onClick={() => setInspectorOpen(false)}
            >
              ×
            </PixelButton>
          ) : null}
        </div>
      </div>
      <div className="px-sysmap-inspector-summary">{selectedNode.summary}</div>
      <p className="px-sysmap-inspector-detail">{selectedNode.detail}</p>
      {metaEntries.length > 0 ? (
        <dl className="px-sysmap-inspector-meta">
          {metaEntries.map(([key, value]) => (
            <div key={key} style={{ display: "contents" }}>
              <dt>{key}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {inspectorActions}
    </aside>
  );

  const suppressRedundantAuthBanner =
    isCompanionCanvas
    && !effectiveSnapshot?.connected
    && effectiveSnapshot?.runtimeStatus.ready === false
    && Boolean(bridge?.desktopLogin)
    && /sign in|401|403/i.test(effectiveSnapshot?.runtimeStatus.label ?? "")
    && Boolean(loadError)
    && /sign in/i.test(loadError ?? "");

  const showLoadErrorBanner = Boolean(loadError) && !suppressRedundantAuthBanner;

  const recoveryBanner =
    effectiveSnapshot?.voiceError || showLoadErrorBanner || mobileLocked ? (
      <div className={isCompanionCanvas ? "px-sysmap-floating-banners" : "px-sysmap-banners"}>
        {mobileLocked ? (
          <div className="px-sysmap-banner" data-testid="sysmap-mobile-locked" role="status">
            Live desktop topology is unavailable on a paired mobile device. Showing companion connection state only.
          </div>
        ) : null}
        {effectiveSnapshot?.voiceError ? (
          <div
            className="px-sysmap-banner px-sysmap-banner--warn"
            data-testid="sysmap-voice-error"
            role="status"
          >
            <span>Voice needs attention: {effectiveSnapshot.voiceError}</span>
            {onOpenControls ? (
              <PixelButton
                variant={ButtonVariant.Secondary}
                compact
                data-testid="sysmap-voice-action"
                onClick={onOpenControls}
              >
                Voice Setup
              </PixelButton>
            ) : null}
          </div>
        ) : null}
        {showLoadErrorBanner ? (
          <div
            className="px-sysmap-banner px-sysmap-banner--warn"
            data-testid="sysmap-error"
            role="status"
          >
            <span>{loadError}</span>
            <div className="px-sysmap-banner-actions">
              {bridge && !projectionProp ? (
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  compact
                  data-testid="sysmap-retry"
                  disabled={refreshing}
                  onClick={() => void fetchTelemetry()}
                >
                  Retry
                </PixelButton>
              ) : null}
              {onOpenControls ? (
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  compact
                  data-testid="sysmap-open-controls"
                  onClick={onOpenControls}
                >
                  Open System
                </PixelButton>
              ) : null}
            </div>
          </div>
        ) : null}
      </div>
    ) : null;

  const linkedActiveCount = projection.nodes.filter((n) => n.status === SystemNodeStatus.Active).length;
  const linkedAttentionCount = projection.nodes.filter((n) => n.status === SystemNodeStatus.Attention).length;
  const linkedOfflineCount = projection.nodes.filter((n) => n.status === SystemNodeStatus.Offline).length;

  const toolbarEl = (
    <div className={isCompanionCanvas ? "px-sysmap-toolbar px-sysmap-toolbar--floating" : "px-sysmap-toolbar"}>
      <div className="px-sysmap-toolbar-group">
        <span data-testid="sysmap-center-badge">
          <PixelBadge tone={statusToBadgeTone(projection.center.status)}>
            {STATUS_LABELS[projection.center.status]}
          </PixelBadge>
        </span>
        <span className="px-sysmap-activity" data-testid="sysmap-activity">
          {projection.activityLabel}
        </span>
        <span className="px-sysmap-stat" data-testid="sysmap-stat">
          {projection.nodes.length} linked · {linkedActiveCount} active
          {linkedAttentionCount > 0 ? ` · ${linkedAttentionCount} attention` : ""}
          {linkedOfflineCount > 0 ? ` · ${linkedOfflineCount} offline` : ""}
        </span>
      </div>
      <div className="px-sysmap-toolbar-group">
        <PixelButton
          variant={ButtonVariant.Secondary}
          compact
          className="px-btn--icon"
          data-testid="sysmap-zoom-out"
          aria-label="Zoom out"
          disabled={zoom <= MIN_ZOOM}
          onClick={handleZoomOut}
        >
          -
        </PixelButton>
        <span className="px-sysmap-zoom-label" data-testid="sysmap-zoom-label">
          {Math.round(zoom * 100)}%
        </span>
        <PixelButton
          variant={ButtonVariant.Secondary}
          compact
          className="px-btn--icon"
          data-testid="sysmap-zoom-in"
          aria-label="Zoom in"
          disabled={zoom >= MAX_ZOOM}
          onClick={handleZoomIn}
        >
          +
        </PixelButton>
        <PixelButton
          variant={ButtonVariant.Ghost}
          compact
          data-testid="sysmap-zoom-reset"
          onClick={handleZoomReset}
        >
          Reset
        </PixelButton>
        <PixelButton
          variant={ButtonVariant.Ghost}
          compact
          data-testid="sysmap-refresh"
          disabled={refreshing || !bridge || Boolean(projectionProp)}
          onClick={() => void fetchTelemetry()}
        >
          {refreshing ? "Refreshing..." : "Refresh"}
        </PixelButton>
      </div>
    </div>
  );

  return (
    <div
      className={rootClassName}
      data-testid="system-map-canvas"
      data-variant={variant}
      data-paused={effectivePaused ? "true" : "false"}
    >
      <div className="px-sysmap-main">
        {!isCompanionCanvas ? toolbarEl : null}
        {!isCompanionCanvas ? recoveryBanner : null}

        <div
          className={dragging ? "px-sysmap-viewport px-sysmap-viewport--dragging" : "px-sysmap-viewport"}
          data-testid="sysmap-viewport"
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerCancel}
          onLostPointerCapture={handlePointerCancel}
        >
          <div
            className="px-sysmap-stage"
            data-testid="sysmap-stage"
            style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}
          >
            <svg
              className="px-sysmap-svg"
              viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
              role="presentation"
              aria-hidden="true"
            >
              <g className="px-sysmap-astrolabe" data-testid="sysmap-astrolabe">
                {/* Prominent Motherboard / PCB Bus Traces (Cobalt + Gold, visible in Light & Dark) */}
                <g
                  className="px-sysmap-pcb"
                  data-testid="sysmap-pcb-traces"
                  transform={`translate(${CENTER_X - 380}, ${CENTER_Y - 260})`}
                >
                  {PCB_BUS_TRACES.map((trace) => (
                    <g key={trace.id}>
                      <path
                        d={trace.d}
                        className={`px-sysmap-pcb-trace px-sysmap-pcb-trace--${trace.tone}`}
                      />
                      {trace.signal ? (
                        <path
                          d={trace.d}
                          className={
                            trace.tone === PcbTraceTone.Gold
                              ? "px-sysmap-pcb-signal px-sysmap-pcb-signal--gold"
                              : "px-sysmap-pcb-signal"
                          }
                        />
                      ) : null}
                      {trace.vias.map(([vx, vy], viaIdx) => (
                        <circle
                          key={`${trace.id}-${viaIdx}`}
                          cx={vx}
                          cy={vy}
                          r={3}
                          className={
                            trace.tone === PcbTraceTone.Gold
                              ? "px-sysmap-pcb-via px-sysmap-pcb-via--gold"
                              : "px-sysmap-pcb-via"
                          }
                        />
                      ))}
                    </g>
                  ))}
                </g>

                {/* Concentric Euclidean & Keplerian Astrolabe Rings */}
                <circle cx={CENTER_X} cy={CENTER_Y} r={104} className="px-sysmap-astrolabe-ring px-sysmap-astrolabe-ring--inner" />
                <circle cx={CENTER_X} cy={CENTER_Y} r={150} className="px-sysmap-astrolabe-ring" />
                <circle cx={CENTER_X} cy={CENTER_Y} r={206} className="px-sysmap-astrolabe-ring px-sysmap-astrolabe-ring--outer" />
                <circle cx={CENTER_X} cy={CENTER_Y} r={218} className="px-sysmap-astrolabe-ring" />

                {/* 72 Euclidean Vernier Degree Ticks */}
                {VERNIER_TICKS.map((deg) => {
                  const rad = ((deg - 90) * Math.PI) / 180;
                  const isMajor = deg % 30 === 0;
                  const r1 = isMajor ? 196 : deg % 10 === 0 ? 200 : 203;
                  const r2 = 208;
                  return (
                    <line
                      key={deg}
                      x1={CENTER_X + Math.cos(rad) * r1}
                      y1={CENTER_Y + Math.sin(rad) * r1}
                      x2={CENTER_X + Math.cos(rad) * r2}
                      y2={CENTER_Y + Math.sin(rad) * r2}
                      className={isMajor ? "px-sysmap-vernier-tick px-sysmap-vernier-tick--major" : "px-sysmap-vernier-tick"}
                    />
                  );
                })}

                {DEGREE_LABELS.map((deg) => {
                  const rad = ((deg - 90) * Math.PI) / 180;
                  return (
                    <text
                      key={`deg-${deg}`}
                      x={CENTER_X + Math.cos(rad) * 228}
                      y={CENTER_Y + Math.sin(rad) * 228}
                      className="px-sysmap-degree-label"
                    >
                      {deg}°
                    </text>
                  );
                })}

                {/* Concentric Harmonic Oscilloscope Ring */}
                {OSC_BARS.map((deg, idx) => {
                  const rad = ((deg - 90) * Math.PI) / 180;
                  const harmonic = 3 + ((idx * 7) % 5) * (1 + clampedRms * 2.2);
                  const r1 = 154;
                  const r2 = r1 + harmonic;
                  return (
                    <line
                      key={`osc-${deg}`}
                      x1={CENTER_X + Math.cos(rad) * r1}
                      y1={CENTER_Y + Math.sin(rad) * r1}
                      x2={CENTER_X + Math.cos(rad) * r2}
                      y2={CENTER_Y + Math.sin(rad) * r2}
                      className={idx % 3 === 0 ? "px-sysmap-osc-bar px-sysmap-osc-bar--gold" : "px-sysmap-osc-bar"}
                    />
                  );
                })}

                {astrolabeSpokes.map((spoke, idx) => (
                  <line
                    key={idx}
                    x1={CENTER_X}
                    y1={CENTER_Y}
                    x2={spoke.x2}
                    y2={spoke.y2}
                    className="px-sysmap-astrolabe-spoke"
                  />
                ))}
              </g>
              {projection.edges.map((edge) => {
                const from = nodePositions.get(edge.fromId);
                const to = nodePositions.get(edge.toId);
                if (!from || !to) return null;
                const shouldPulse = edge.active || edge.status === SystemNodeStatus.Attention;
                return (
                  <g key={edge.id} data-testid={`sysmap-edge-${edge.toId}`}>
                    <line
                      x1={from.x}
                      y1={from.y}
                      x2={to.x}
                      y2={to.y}
                      className={`px-sysmap-edge px-sysmap-edge--${edge.status}`}
                    />
                    {shouldPulse ? (
                      <line
                        x1={from.x}
                        y1={from.y}
                        x2={to.x}
                        y2={to.y}
                        data-testid={`sysmap-pulse-${edge.toId}`}
                        data-pulse="true"
                        className={
                          edge.status === SystemNodeStatus.Attention
                            ? "px-sysmap-pulse px-sysmap-pulse--attention"
                            : "px-sysmap-pulse px-sysmap-pulse--active"
                        }
                      />
                    ) : null}
                  </g>
                );
              })}
            </svg>

            <button
              type="button"
              data-testid={`sysmap-node-${projection.center.id}`}
              aria-pressed={selectedNode.id === projection.center.id && (!isCompanionCanvas || inspectorOpen)}
              className={[
                "px-sysmap-node",
                "px-sysmap-node--center",
                isCompanionCanvas ? "px-sysmap-node--companion-center" : "",
                `px-sysmap-node--${projection.center.status}`,
                selectedNode.id === projection.center.id && (!isCompanionCanvas || inspectorOpen) ? "px-sysmap-node--selected" : "",
              ].filter(Boolean).join(" ")}
              style={{ left: `${CENTER_X}px`, top: `${CENTER_Y}px` }}
              onClick={() => handleNodeSelect(projection.center.id)}
            >
              <CompanionPortrait
                state={centerVoiceState}
                rms={clampedRms}
                size={isCompanionCanvas ? 160 : 64}
                walkRangePx={0}
                showGroundShadow={false}
                showHalo={!isCompanionCanvas}
                paused={effectivePaused}
              />
              {isCompanionCanvas ? (
                <span className="px-sysmap-center-caption">
                  <span className="px-sysmap-node-label">{projection.center.label}</span>
                  <span className="px-sysmap-node-sub">· {projection.activityLabel}</span>
                </span>
              ) : (
                <>
                  <span className="px-sysmap-node-label">{projection.center.label}</span>
                  <span className="px-sysmap-node-sub">{projection.center.summary}</span>
                </>
              )}
            </button>

            {projection.nodes.map((node) => {
              const pos = positions.get(node.id) ?? { x: CENTER_X, y: CENTER_Y };
              const isSelected = selectedNode.id === node.id && (!isCompanionCanvas || inspectorOpen);
              return (
                <button
                  key={node.id}
                  type="button"
                  data-testid={`sysmap-node-${node.id}`}
                  aria-pressed={isSelected}
                  className={[
                    "px-sysmap-node",
                    `px-sysmap-node--${node.status}`,
                    isSelected ? "px-sysmap-node--selected" : "",
                  ].filter(Boolean).join(" ")}
                  style={{ left: `${pos.x}px`, top: `${pos.y}px` }}
                  onClick={() => handleNodeSelect(node.id)}
                >
                  <span
                    className={`px-sysmap-node-dot px-sysmap-node-dot--${node.status}`}
                    aria-hidden="true"
                  />
                  <span className="px-sysmap-node-text">
                    <span className="px-sysmap-node-label">{node.label}</span>
                    <span className="px-sysmap-node-sub">{node.summary}</span>
                  </span>
                </button>
              );
            })}
          </div>
        </div>

        {isCompanionCanvas ? (
          <div className="px-sysmap-floating-top-left">
            {recoveryBanner}
            {inspectorOpen ? inspectorCard : null}
          </div>
        ) : null}

        {isCompanionCanvas ? toolbarEl : null}
      </div>

      {!isCompanionCanvas ? inspectorCard : null}
    </div>
  );
}
