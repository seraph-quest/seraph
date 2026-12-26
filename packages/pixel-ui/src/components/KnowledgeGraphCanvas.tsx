import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import "../styles/knowledgeGraph.css";
import {
  BadgeTone,
  ButtonVariant,
  PixelIconName,
  WikiCategory,
  type EntityGraphEdgeItem,
  type EntityGraphNodeItem,
} from "../types";
import { PixelBadge, PixelButton, PixelIcon } from "./primitives";

export const SPATIAL_HASH_CELL_SIZE = 64;
export const MIN_GRAPH_ZOOM = 0.08;
export const MAX_GRAPH_ZOOM = 4.0;
export const ZOOM_STEP_FACTOR = 1.25;
const DRAG_THRESHOLD_PX = 5;
const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
const NODE_BASE_SPACING = 40;
const MIN_CLUSTER_RADIUS = 120;
const CLUSTER_GAP = 140;
const DEFAULT_VIEWPORT_W = 680;
const DEFAULT_VIEWPORT_H = 460;
const MAX_VISIBLE_LABELS = 140;
const LABEL_ZOOM_THRESHOLD = 0.52;
const CELL_OFFSET = 1 << 19;
const CELL_STRIDE = 1 << 20;

export const GRAPH_CATEGORIES: ReadonlyArray<WikiCategory> = [
  WikiCategory.People,
  WikiCategory.Projects,
  WikiCategory.Repos,
  WikiCategory.Decisions,
];

const CATEGORY_TO_CODE: Readonly<Record<WikiCategory, number>> = {
  [WikiCategory.People]: 0,
  [WikiCategory.Projects]: 1,
  [WikiCategory.Repos]: 2,
  [WikiCategory.Decisions]: 3,
};

const QUADRANT_SIGNS: ReadonlyArray<readonly [number, number]> = [
  [-1, -1], // People
  [1, -1], // Projects
  [-1, 1], // Repos
  [1, 1], // Decisions
];

export interface GraphPoint {
  x: number;
  y: number;
}

export interface GraphBounds {
  minX: number;
  minY: number;
  maxX: number;
  maxY: number;
}

export interface GraphCamera {
  x: number;
  y: number;
  zoom: number;
}

export interface GraphClusterMeta {
  category: WikiCategory;
  cx: number;
  cy: number;
  radius: number;
  count: number;
}

export interface KnowledgeGraphLayout {
  nodes: ReadonlyArray<EntityGraphNodeItem>;
  nodeIndexById: Map<string, number>;
  xs: Float64Array;
  ys: Float64Array;
  radii: Float32Array;
  degrees: Int32Array;
  categoryCodes: Uint8Array;
  categoryNodeIndices: readonly [Int32Array, Int32Array, Int32Array, Int32Array];
  edgeSrc: Int32Array;
  edgeDst: Int32Array;
  edgeEvidence: Int32Array;
  clusters: ReadonlyArray<GraphClusterMeta>;
  bounds: GraphBounds;
  spatialGrid: SpatialHashGrid;
}

export interface GraphRenderStats {
  totalNodes: number;
  totalEdges: number;
  visibleNodes: number;
  visibleEdges: number;
  labelCount: number;
}

export interface GraphPalette {
  background: string;
  edge: string;
  edgeHighlight: string;
  label: string;
  clusterLabel: string;
  clusterFill: string;
  clusterStroke: string;
  selectionRing: string;
  hoverRing: string;
  neighborRing: string;
  nodeColors: readonly [string, string, string, string];
}

const DEFAULT_PALETTE: GraphPalette = {
  background: "#f5f3ee",
  edge: "rgba(80, 90, 106, 0.22)",
  edgeHighlight: "#1d4ed8",
  label: "#141820",
  clusterLabel: "#505a6a",
  clusterFill: "rgba(197, 157, 71, 0.06)",
  clusterStroke: "rgba(107, 91, 67, 0.28)",
  selectionRing: "#78591c",
  hoverRing: "#1d4ed8",
  neighborRing: "#156e4d",
  nodeColors: ["#156e4d", "#1d4ed8", "#9a4b20", "#78591c"],
};

function hexToRgba(hex: string, alpha: number): string | null {
  const cleaned = hex.trim().replace(/^#/, "");
  if (!/^[0-9a-fA-F]{3}$|^[0-9a-fA-F]{6}$/.test(cleaned)) {
    return null;
  }
  const full =
    cleaned.length === 3
      ? `${cleaned[0]}${cleaned[0]}${cleaned[1]}${cleaned[1]}${cleaned[2]}${cleaned[2]}`
      : cleaned;
  const r = parseInt(full.slice(0, 2), 16);
  const g = parseInt(full.slice(2, 4), 16);
  const b = parseInt(full.slice(4, 6), 16);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

function readCssPalette(element: HTMLElement | null): GraphPalette {
  if (!element || typeof window === "undefined" || typeof window.getComputedStyle !== "function") {
    return DEFAULT_PALETTE;
  }
  const style = window.getComputedStyle(element);
  const read = (name: string, fallback: string) => {
    const val = style.getPropertyValue(name).trim();
    return val || fallback;
  };
  const accent = read("--px-accent", DEFAULT_PALETTE.edgeHighlight);
  const good = read("--px-good", DEFAULT_PALETTE.nodeColors[0]);
  const warn = read("--px-warn", DEFAULT_PALETTE.nodeColors[2]);
  const gold = read("--px-gold", DEFAULT_PALETTE.nodeColors[3]);
  const pcbCobalt = style.getPropertyValue("--px-pcb-cobalt").trim();
  const lineStrong = style.getPropertyValue("--px-line-strong").trim();
  const edge =
    pcbCobalt || hexToRgba(lineStrong, 0.3) || lineStrong || DEFAULT_PALETTE.edge;
  const line = style.getPropertyValue("--px-line").trim();
  const clusterStroke =
    hexToRgba(line, 0.45) || line || DEFAULT_PALETTE.clusterStroke;
  const clusterFill = hexToRgba(gold, 0.06) || DEFAULT_PALETTE.clusterFill;
  return {
    background: read("--px-bg-0", DEFAULT_PALETTE.background),
    edge,
    edgeHighlight: accent,
    label: read("--px-ink", DEFAULT_PALETTE.label),
    clusterLabel: read("--px-ink-3", DEFAULT_PALETTE.clusterLabel),
    clusterFill,
    clusterStroke,
    selectionRing: gold,
    hoverRing: accent,
    neighborRing: good,
    nodeColors: [good, accent, warn, gold],
  };
}

function normalizeCategory(raw: string): WikiCategory {
  switch (raw) {
    case WikiCategory.People:
      return WikiCategory.People;
    case WikiCategory.Projects:
      return WikiCategory.Projects;
    case WikiCategory.Repos:
      return WikiCategory.Repos;
    case WikiCategory.Decisions:
      return WikiCategory.Decisions;
    default:
      return WikiCategory.Projects;
  }
}

function numericCellKey(cx: number, cy: number): number | string {
  if (Math.abs(cx) < CELL_OFFSET && Math.abs(cy) < CELL_OFFSET) {
    return (cx + CELL_OFFSET) * CELL_STRIDE + (cy + CELL_OFFSET);
  }
  return `${cx}:${cy}`;
}

/** Uniform spatial hash grid (default cellSize = 64) for O(1) hover & click hit-testing. */
export class SpatialHashGrid {
  public readonly cellSize: number;
  private readonly buckets = new Map<number | string, number[]>();

  constructor(cellSize: number = SPATIAL_HASH_CELL_SIZE) {
    this.cellSize = cellSize > 0 ? cellSize : SPATIAL_HASH_CELL_SIZE;
  }

  public insert(index: number, x: number, y: number, radius: number): void {
    const minCx = Math.floor((x - radius) / this.cellSize);
    const maxCx = Math.floor((x + radius) / this.cellSize);
    const minCy = Math.floor((y - radius) / this.cellSize);
    const maxCy = Math.floor((y + radius) / this.cellSize);
    for (let cx = minCx; cx <= maxCx; cx += 1) {
      for (let cy = minCy; cy <= maxCy; cy += 1) {
        const key = numericCellKey(cx, cy);
        const bucket = this.buckets.get(key);
        if (bucket) {
          bucket.push(index);
        } else {
          this.buckets.set(key, [index]);
        }
      }
    }
  }

  public queryPoint(
    x: number,
    y: number,
    xs: Float64Array,
    ys: Float64Array,
    radii: Float32Array,
    pickPadding: number = 4,
  ): number {
    const minCx = Math.floor((x - pickPadding) / this.cellSize);
    const maxCx = Math.floor((x + pickPadding) / this.cellSize);
    const minCy = Math.floor((y - pickPadding) / this.cellSize);
    const maxCy = Math.floor((y + pickPadding) / this.cellSize);

    let bestIndex = -1;
    let bestDistSq = Infinity;

    for (let cx = minCx; cx <= maxCx; cx += 1) {
      for (let cy = minCy; cy <= maxCy; cy += 1) {
        const bucket = this.buckets.get(numericCellKey(cx, cy));
        if (!bucket) continue;
        for (let b = 0; b < bucket.length; b += 1) {
          const idx = bucket[b];
          const dx = x - xs[idx];
          const dy = y - ys[idx];
          const distSq = dx * dx + dy * dy;
          const hitRadius = radii[idx] + pickPadding;
          if (distSq <= hitRadius * hitRadius && distSq < bestDistSq) {
            bestDistSq = distSq;
            bestIndex = idx;
          }
        }
      }
    }
    return bestIndex;
  }

  public get bucketCount(): number {
    return this.buckets.size;
  }
}

/** Deterministic category-clustered phyllotaxis spiral layout (zero Math.random()). */
export function computeKnowledgeGraphLayout(
  nodes: ReadonlyArray<EntityGraphNodeItem>,
  edges: ReadonlyArray<EntityGraphEdgeItem>,
  cellSize: number = SPATIAL_HASH_CELL_SIZE,
): KnowledgeGraphLayout {
  const nodeCount = nodes.length;
  const nodeIndexById = new Map<string, number>();
  const xs = new Float64Array(nodeCount);
  const ys = new Float64Array(nodeCount);
  const radii = new Float32Array(nodeCount);
  const degrees = new Int32Array(nodeCount);
  const categoryCodes = new Uint8Array(nodeCount);
  const spatialGrid = new SpatialHashGrid(cellSize);

  for (let i = 0; i < nodeCount; i += 1) {
    const node = nodes[i];
    nodeIndexById.set(node.entity_id, i);
    const cat = normalizeCategory(String(node.category));
    categoryCodes[i] = CATEGORY_TO_CODE[cat];
  }

  // Filter valid edges into dense Int32 arrays once so the render loop avoids Map lookups.
  let validEdgeCount = 0;
  for (let e = 0; e < edges.length; e += 1) {
    const edge = edges[e];
    const srcIdx = nodeIndexById.get(edge.source_entity_id);
    const dstIdx = nodeIndexById.get(edge.target_entity_id);
    if (srcIdx === undefined || dstIdx === undefined) continue;
    validEdgeCount += 1;
    degrees[srcIdx] += 1;
    degrees[dstIdx] += 1;
  }

  const edgeSrc = new Int32Array(validEdgeCount);
  const edgeDst = new Int32Array(validEdgeCount);
  const edgeEvidence = new Int32Array(validEdgeCount);
  let writeEdge = 0;
  for (let e = 0; e < edges.length; e += 1) {
    const edge = edges[e];
    const srcIdx = nodeIndexById.get(edge.source_entity_id);
    const dstIdx = nodeIndexById.get(edge.target_entity_id);
    if (srcIdx === undefined || dstIdx === undefined) continue;
    edgeSrc[writeEdge] = srcIdx;
    edgeDst[writeEdge] = dstIdx;
    edgeEvidence[writeEdge] = edge.evidence_count > 0 ? edge.evidence_count : 1;
    writeEdge += 1;
  }

  const categoryBuckets: number[][] = [[], [], [], []];
  for (let i = 0; i < nodeCount; i += 1) {
    radii[i] = Math.min(14, 5 + Math.sqrt(Math.max(0, degrees[i]) + nodes[i].active_fact_count * 0.5) * 1.35);
    categoryBuckets[categoryCodes[i]].push(i);
  }

  // Deterministic ordering inside each cluster: highest-degree hubs sit at the center.
  const clusterRadii = new Float64Array(4);
  let activeClusterCount = 0;
  let maxClusterRadius = MIN_CLUSTER_RADIUS;
  for (let c = 0; c < 4; c += 1) {
    const bucket = categoryBuckets[c];
    if (bucket.length === 0) continue;
    activeClusterCount += 1;
    bucket.sort((a, b) => {
      if (degrees[b] !== degrees[a]) return degrees[b] - degrees[a];
      if (nodes[b].active_fact_count !== nodes[a].active_fact_count) {
        return nodes[b].active_fact_count - nodes[a].active_fact_count;
      }
      const nameCmp = nodes[a].canonical_name
        .toLowerCase()
        .localeCompare(nodes[b].canonical_name.toLowerCase());
      if (nameCmp !== 0) return nameCmp;
      return nodes[a].entity_id < nodes[b].entity_id
        ? -1
        : nodes[a].entity_id > nodes[b].entity_id
          ? 1
          : 0;
    });
    const r = Math.max(MIN_CLUSTER_RADIUS, NODE_BASE_SPACING * Math.sqrt(bucket.length) + 48);
    clusterRadii[c] = r;
    if (r > maxClusterRadius) maxClusterRadius = r;
  }

  const clusterOffset = activeClusterCount <= 1 ? 0 : maxClusterRadius + CLUSTER_GAP * 0.5;
  const clusters: GraphClusterMeta[] = [];

  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;

  for (let c = 0; c < 4; c += 1) {
    const bucket = categoryBuckets[c];
    if (bucket.length === 0) continue;
    const [sx, sy] = QUADRANT_SIGNS[c];
    const cx = activeClusterCount <= 1 ? 0 : sx * clusterOffset;
    const cy = activeClusterCount <= 1 ? 0 : sy * clusterOffset;
    const radius = clusterRadii[c];
    clusters.push({
      category: GRAPH_CATEGORIES[c],
      cx,
      cy,
      radius,
      count: bucket.length,
    });

    for (let k = 0; k < bucket.length; k += 1) {
      const idx = bucket[k];
      const spiralR = k === 0 ? 0 : NODE_BASE_SPACING * Math.sqrt(k + 0.5);
      const angle = k * GOLDEN_ANGLE;
      const nx = cx + Math.cos(angle) * spiralR;
      const ny = cy + Math.sin(angle) * spiralR;
      xs[idx] = nx;
      ys[idx] = ny;
      const nr = radii[idx];
      spatialGrid.insert(idx, nx, ny, nr);
      if (nx - nr < minX) minX = nx - nr;
      if (ny - nr < minY) minY = ny - nr;
      if (nx + nr > maxX) maxX = nx + nr;
      if (ny + nr > maxY) maxY = ny + nr;
    }

    if (cx - radius < minX) minX = cx - radius;
    if (cy - radius < minY) minY = cy - radius;
    if (cx + radius > maxX) maxX = cx + radius;
    if (cy + radius > maxY) maxY = cy + radius;
  }

  const bounds: GraphBounds =
    nodeCount === 0
      ? { minX: -200, minY: -200, maxX: 200, maxY: 200 }
      : { minX, minY, maxX, maxY };

  const categoryNodeIndices: [Int32Array, Int32Array, Int32Array, Int32Array] = [
    Int32Array.from(categoryBuckets[0]),
    Int32Array.from(categoryBuckets[1]),
    Int32Array.from(categoryBuckets[2]),
    Int32Array.from(categoryBuckets[3]),
  ];

  return {
    nodes,
    nodeIndexById,
    xs,
    ys,
    radii,
    degrees,
    categoryCodes,
    categoryNodeIndices,
    edgeSrc,
    edgeDst,
    edgeEvidence,
    clusters,
    bounds,
    spatialGrid,
  };
}

export function worldToScreen(
  wx: number,
  wy: number,
  camera: GraphCamera,
  viewportWidth: number,
  viewportHeight: number,
): GraphPoint {
  return {
    x: (wx - camera.x) * camera.zoom + viewportWidth * 0.5,
    y: (wy - camera.y) * camera.zoom + viewportHeight * 0.5,
  };
}

export function screenToWorld(
  sx: number,
  sy: number,
  camera: GraphCamera,
  viewportWidth: number,
  viewportHeight: number,
): GraphPoint {
  return {
    x: (sx - viewportWidth * 0.5) / camera.zoom + camera.x,
    y: (sy - viewportHeight * 0.5) / camera.zoom + camera.y,
  };
}

export function computeFitCamera(
  bounds: GraphBounds,
  viewportWidth: number,
  viewportHeight: number,
  padding: number = 48,
): GraphCamera {
  const worldW = Math.max(1, bounds.maxX - bounds.minX);
  const worldH = Math.max(1, bounds.maxY - bounds.minY);
  const availW = Math.max(64, viewportWidth - padding * 2);
  const availH = Math.max(64, viewportHeight - padding * 2);
  const zoom = Math.max(MIN_GRAPH_ZOOM, Math.min(1.6, Math.min(availW / worldW, availH / worldH)));
  return {
    x: (bounds.minX + bounds.maxX) * 0.5,
    y: (bounds.minY + bounds.maxY) * 0.5,
    zoom,
  };
}

export interface RenderFrameParams {
  layout: KnowledgeGraphLayout;
  camera: GraphCamera;
  viewportWidth: number;
  viewportHeight: number;
  dpr?: number;
  selectedIndex: number;
  hoveredIndex: number;
  palette?: GraphPalette;
}

/**
 * Pure frustum-culled batched Canvas 2D renderer.
 * Draws 5,000 nodes in 4 fill calls and 10,000 edges in 1-2 stroke calls.
 */
export function renderKnowledgeGraphFrame(
  ctx: CanvasRenderingContext2D,
  params: RenderFrameParams,
): GraphRenderStats {
  const {
    layout,
    camera,
    viewportWidth,
    viewportHeight,
    dpr = 1,
    selectedIndex,
    hoveredIndex,
    palette = DEFAULT_PALETTE,
  } = params;

  ctx.save();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.fillStyle = palette.background;
  ctx.fillRect(0, 0, viewportWidth, viewportHeight);

  const halfW = viewportWidth * 0.5;
  const halfH = viewportHeight * 0.5;
  const zoom = camera.zoom;
  const padWorld = 28 / zoom;
  const left = camera.x - halfW / zoom - padWorld;
  const right = camera.x + halfW / zoom + padWorld;
  const top = camera.y - halfH / zoom - padWorld;
  const bottom = camera.y + halfH / zoom + padWorld;

  ctx.translate(halfW, halfH);
  ctx.scale(zoom, zoom);
  ctx.translate(-camera.x, -camera.y);

  // Subtle category cluster halos.
  const clusterCount = layout.clusters.length;
  for (let c = 0; c < clusterCount; c += 1) {
    const cluster = layout.clusters[c];
    if (
      cluster.cx + cluster.radius < left
      || cluster.cx - cluster.radius > right
      || cluster.cy + cluster.radius < top
      || cluster.cy - cluster.radius > bottom
    ) {
      continue;
    }
    ctx.beginPath();
    ctx.arc(cluster.cx, cluster.cy, cluster.radius, 0, Math.PI * 2);
    ctx.fillStyle = palette.clusterFill;
    ctx.fill();
    ctx.strokeStyle = palette.clusterStroke;
    ctx.lineWidth = Math.max(1, 1.5 / zoom);
    ctx.stroke();
  }

  const { xs, ys, radii, categoryNodeIndices, edgeSrc, edgeDst, nodes } = layout;
  const edgeCount = edgeSrc.length;
  const nodeCount = nodes.length;
  const hasFocus = selectedIndex >= 0 || hoveredIndex >= 0;
  const highlightedEdges: number[] = [];
  const connectedNeighbors = hasFocus ? new Set<number>() : null;

  // 1. Batched viewport-culled edges.
  let visibleEdges = 0;
  ctx.beginPath();
  for (let e = 0; e < edgeCount; e += 1) {
    const s = edgeSrc[e];
    const t = edgeDst[e];
    const x1 = xs[s];
    const y1 = ys[s];
    const x2 = xs[t];
    const y2 = ys[t];

    const touchesFocus =
      hasFocus && (s === selectedIndex || t === selectedIndex || s === hoveredIndex || t === hoveredIndex);
    if (touchesFocus && connectedNeighbors) {
      if (s !== selectedIndex && s !== hoveredIndex) connectedNeighbors.add(s);
      if (t !== selectedIndex && t !== hoveredIndex) connectedNeighbors.add(t);
    }

    if (
      (x1 < left && x2 < left)
      || (x1 > right && x2 > right)
      || (y1 < top && y2 < top)
      || (y1 > bottom && y2 > bottom)
    ) {
      continue;
    }

    visibleEdges += 1;
    if (touchesFocus) {
      highlightedEdges.push(e);
      continue;
    }
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
  }
  ctx.strokeStyle = palette.edge;
  ctx.lineWidth = Math.max(0.5, 1 / zoom);
  ctx.stroke();

  if (highlightedEdges.length > 0) {
    ctx.beginPath();
    for (let h = 0; h < highlightedEdges.length; h += 1) {
      const e = highlightedEdges[h];
      const s = edgeSrc[e];
      const t = edgeDst[e];
      ctx.moveTo(xs[s], ys[s]);
      ctx.lineTo(xs[t], ys[t]);
    }
    ctx.strokeStyle = palette.edgeHighlight;
    ctx.lineWidth = Math.max(1.5, 2.2 / zoom);
    ctx.stroke();
  }

  // 2. Batched viewport-culled nodes using pre-sorted typed arrays (zero per-frame heap allocation; max 4 fill() calls).
  let visibleNodes = 0;
  for (let c = 0; c < 4; c += 1) {
    const bucket = categoryNodeIndices[c];
    const len = bucket.length;
    if (len === 0) continue;
    let drewAny = false;
    ctx.beginPath();
    for (let b = 0; b < len; b += 1) {
      const idx = bucket[b];
      const x = xs[idx];
      const y = ys[idx];
      const r = radii[idx];
      if (x + r < left || x - r > right || y + r < top || y - r > bottom) {
        continue;
      }
      drewAny = true;
      visibleNodes += 1;
      ctx.moveTo(x + r, y);
      ctx.arc(x, y, r, 0, Math.PI * 2);
    }
    if (drewAny) {
      ctx.fillStyle = palette.nodeColors[c];
      ctx.fill();
    }
  }

  // Highlight rings for connected neighbors, hovered node, and selected node.
  if (connectedNeighbors && connectedNeighbors.size > 0) {
    ctx.beginPath();
    for (const idx of connectedNeighbors) {
      const r = radii[idx] + Math.max(2, 2.5 / zoom);
      ctx.moveTo(xs[idx] + r, ys[idx]);
      ctx.arc(xs[idx], ys[idx], r, 0, Math.PI * 2);
    }
    ctx.strokeStyle = palette.neighborRing;
    ctx.lineWidth = Math.max(1.2, 2 / zoom);
    ctx.stroke();
  }

  if (hoveredIndex >= 0 && hoveredIndex < nodeCount) {
    ctx.beginPath();
    const hr = radii[hoveredIndex] + Math.max(3, 4 / zoom);
    ctx.arc(xs[hoveredIndex], ys[hoveredIndex], hr, 0, Math.PI * 2);
    ctx.strokeStyle = palette.hoverRing;
    ctx.lineWidth = Math.max(1.8, 2.5 / zoom);
    ctx.stroke();
  }

  if (selectedIndex >= 0 && selectedIndex < nodeCount) {
    ctx.beginPath();
    const sr = radii[selectedIndex] + Math.max(4, 5 / zoom);
    ctx.arc(xs[selectedIndex], ys[selectedIndex], sr, 0, Math.PI * 2);
    ctx.strokeStyle = palette.selectionRing;
    ctx.lineWidth = Math.max(2.2, 3.2 / zoom);
    ctx.stroke();
  }

  // 3. Category labels when overviewing.
  const fontSizeWorld = Math.max(10, Math.min(18, 12 / zoom));
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  if (zoom <= 1.3 && clusterCount > 0) {
    ctx.fillStyle = palette.clusterLabel;
    ctx.font = `700 ${Math.max(12, 13 / zoom)}px ui-sans-serif, -apple-system, sans-serif`;
    for (let c = 0; c < clusterCount; c += 1) {
      const cluster = layout.clusters[c];
      ctx.fillText(`${cluster.category} (${cluster.count})`, cluster.cx, cluster.cy - cluster.radius - 6 / zoom);
    }
  }

  // 4. Node labels (bounded to keep frame < 16ms).
  let labelCount = 0;
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.fillStyle = palette.label;
  ctx.font = `600 ${fontSizeWorld}px ui-sans-serif, -apple-system, sans-serif`;

  const drawLabel = (idx: number) => {
    const raw = nodes[idx].canonical_name;
    const text = raw.length > 26 ? `${raw.slice(0, 25)}…` : raw;
    ctx.fillText(text, xs[idx], ys[idx] + radii[idx] + 4 / zoom);
    labelCount += 1;
  };

  if (zoom >= LABEL_ZOOM_THRESHOLD) {
    for (let c = 0; c < 4 && labelCount < MAX_VISIBLE_LABELS; c += 1) {
      const bucket = categoryNodeIndices[c];
      for (let b = 0; b < bucket.length && labelCount < MAX_VISIBLE_LABELS; b += 1) {
        const idx = bucket[b];
        if (idx === selectedIndex || idx === hoveredIndex) continue;
        const x = xs[idx];
        const y = ys[idx];
        const r = radii[idx];
        if (x + r < left || x - r > right || y + r < top || y - r > bottom) continue;
        drawLabel(idx);
      }
    }
  }
  if (hoveredIndex >= 0 && hoveredIndex < nodeCount && hoveredIndex !== selectedIndex) {
    drawLabel(hoveredIndex);
  }
  if (selectedIndex >= 0 && selectedIndex < nodeCount) {
    drawLabel(selectedIndex);
  }

  ctx.restore();
  return {
    totalNodes: nodeCount,
    totalEdges: edgeCount,
    visibleNodes,
    visibleEdges,
    labelCount,
  };
}

export interface KnowledgeGraphCanvasProps {
  nodes: ReadonlyArray<EntityGraphNodeItem>;
  edges: ReadonlyArray<EntityGraphEdgeItem>;
  categoryCounts?: Record<string, number>;
  selectedCategory?: WikiCategory | "ALL";
  selectedEntityId?: string | null;
  searchQuery?: string;
  totalNodeCount?: number;
  totalEdgeCount?: number;
  truncated?: boolean;
  loading?: boolean;
  error?: string | null;
  onSelectNode: (entityId: string) => void;
  onCategoryChange?: (category: WikiCategory | "ALL") => void;
  onSearchSubmit?: (query: string, focusedEntityId?: string | null) => void;
  onRefresh?: () => void;
  onRenderStats?: (stats: GraphRenderStats) => void;
}

const CATEGORY_SWATCH_COLORS: Readonly<Record<WikiCategory, string>> = {
  [WikiCategory.People]: "var(--px-good, #156e4d)",
  [WikiCategory.Projects]: "var(--px-accent, #1d4ed8)",
  [WikiCategory.Repos]: "var(--px-warn, #9a4b20)",
  [WikiCategory.Decisions]: "var(--px-gold, #78591c)",
};

export function KnowledgeGraphCanvas({
  nodes,
  edges,
  categoryCounts = {},
  selectedCategory = "ALL",
  selectedEntityId = null,
  searchQuery = "",
  totalNodeCount,
  totalEdgeCount,
  truncated = false,
  loading = false,
  error = null,
  onSelectNode,
  onCategoryChange,
  onSearchSubmit,
  onRefresh,
  onRenderStats,
}: KnowledgeGraphCanvasProps) {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const cameraRef = useRef<GraphCamera>({ x: 0, y: 0, zoom: 1 });
  const viewportSizeRef = useRef<{ width: number; height: number }>({
    width: DEFAULT_VIEWPORT_W,
    height: DEFAULT_VIEWPORT_H,
  });
  const rafRef = useRef<number | null>(null);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    originX: number;
    originY: number;
    moved: boolean;
  } | null>(null);
  const hoveredIndexRef = useRef<number>(-1);
  const paletteRef = useRef<GraphPalette>(DEFAULT_PALETTE);
  const lastFittedSignatureRef = useRef<string | null>(null);

  const [zoomPercent, setZoomPercent] = useState(100);
  const [searchInput, setSearchInput] = useState(searchQuery);
  const [hoveredInfo, setHoveredInfo] = useState<{
    node: EntityGraphNodeItem;
    degree: number;
    sx: number;
    sy: number;
  } | null>(null);

  useEffect(() => {
    setSearchInput(searchQuery);
  }, [searchQuery]);

  const layout = useMemo(() => computeKnowledgeGraphLayout(nodes, edges), [nodes, edges]);
  const layoutSignature = useMemo(() => {
    let hash = 2166136261;
    for (let i = 0; i < layout.nodes.length; i += 1) {
      const id = layout.nodes[i].entity_id;
      for (let j = 0; j < id.length; j += 1) {
        hash ^= id.charCodeAt(j);
        hash = Math.imul(hash, 16777619);
      }
      hash ^= layout.categoryCodes[i];
      hash = Math.imul(hash, 16777619);
    }
    const b = layout.bounds;
    return `${layout.nodes.length}:${hash >>> 0}:${Math.round(b.minX)}:${Math.round(b.minY)}:${Math.round(b.maxX)}:${Math.round(b.maxY)}`;
  }, [layout]);
  const selectedIndex = useMemo(
    () => (selectedEntityId ? layout.nodeIndexById.get(selectedEntityId) ?? -1 : -1),
    [layout, selectedEntityId],
  );

  const paintNow = useCallback(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    let ctx: CanvasRenderingContext2D | null = null;
    try {
      ctx = canvas.getContext("2d");
    } catch {
      ctx = null;
    }
    if (!ctx) return;

    const { width, height } = viewportSizeRef.current;
    const rawDpr = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
    const dpr = Math.max(1, Math.min(2, rawDpr));
    const pixelW = Math.max(1, Math.round(width * dpr));
    const pixelH = Math.max(1, Math.round(height * dpr));
    if (canvas.width !== pixelW) canvas.width = pixelW;
    if (canvas.height !== pixelH) canvas.height = pixelH;

    const stats = renderKnowledgeGraphFrame(ctx, {
      layout,
      camera: cameraRef.current,
      viewportWidth: width,
      viewportHeight: height,
      dpr,
      selectedIndex,
      hoveredIndex: hoveredIndexRef.current,
      palette: paletteRef.current,
    });
    onRenderStats?.(stats);
  }, [layout, onRenderStats, selectedIndex]);

  const schedulePaint = useCallback(() => {
    if (rafRef.current !== null) return;
    const schedule =
      typeof window !== "undefined" && typeof window.requestAnimationFrame === "function"
        ? window.requestAnimationFrame.bind(window)
        : (cb: FrameRequestCallback) => {
            cb(0);
            return 0;
          };
    const handle = schedule(() => {
      rafRef.current = null;
      paintNow();
    });
    if (handle !== 0) {
      rafRef.current = handle;
    }
  }, [paintNow]);

  useEffect(() => {
    return () => {
      if (
        rafRef.current !== null
        && typeof window !== "undefined"
        && typeof window.cancelAnimationFrame === "function"
      ) {
        window.cancelAnimationFrame(rafRef.current);
      }
      rafRef.current = null;
    };
  }, []);

  const fitToView = useCallback(() => {
    const { width, height } = viewportSizeRef.current;
    const next = computeFitCamera(layout.bounds, width, height);
    cameraRef.current = next;
    setZoomPercent(Math.round(next.zoom * 100));
    schedulePaint();
  }, [layout.bounds, schedulePaint]);

  // Read theme palette, watch data-theme changes, and track container resize.
  useEffect(() => {
    const refreshPalette = () => {
      paletteRef.current = readCssPalette(viewportRef.current);
      schedulePaint();
    };
    refreshPalette();

    const el = viewportRef.current;
    if (!el) return;

    const updateSize = (w: number, h: number) => {
      if (w > 0 && h > 0) {
        viewportSizeRef.current = { width: w, height: h };
        schedulePaint();
      }
    };
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      updateSize(rect.width, rect.height);
    }

    const ro =
      typeof ResizeObserver === "function"
        ? new ResizeObserver((entries) => {
            const entry = entries[0];
            if (!entry) return;
            updateSize(entry.contentRect.width, entry.contentRect.height);
          })
        : null;
    ro?.observe(el);

    const mo =
      typeof MutationObserver === "function" && typeof document !== "undefined"
        ? new MutationObserver(refreshPalette)
        : null;
    if (mo && document.documentElement) {
      mo.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"],
      });
    }

    return () => {
      ro?.disconnect();
      mo?.disconnect();
    };
  }, [schedulePaint]);

  // Clear stale hover state when layout changes, and auto-fit only when node-ID/bounds signature changes.
  useEffect(() => {
    hoveredIndexRef.current = -1;
    setHoveredInfo(null);
    if (lastFittedSignatureRef.current !== layoutSignature) {
      lastFittedSignatureRef.current = layoutSignature;
      fitToView();
    } else {
      schedulePaint();
    }
  }, [fitToView, layoutSignature, schedulePaint]);

  // Repaint on selection changes.
  useEffect(() => {
    schedulePaint();
  }, [selectedIndex, schedulePaint]);

  const applyZoom = useCallback(
    (factor: number, anchorScreenX?: number, anchorScreenY?: number) => {
      const { width, height } = viewportSizeRef.current;
      const cam = cameraRef.current;
      const nextZoom = Math.max(MIN_GRAPH_ZOOM, Math.min(MAX_GRAPH_ZOOM, cam.zoom * factor));
      if (Math.abs(nextZoom - cam.zoom) < 1e-6) return;

      const ax = anchorScreenX ?? width * 0.5;
      const ay = anchorScreenY ?? height * 0.5;
      const worldBefore = screenToWorld(ax, ay, cam, width, height);
      const nextCam: GraphCamera = {
        zoom: nextZoom,
        x: worldBefore.x - (ax - width * 0.5) / nextZoom,
        y: worldBefore.y - (ay - height * 0.5) / nextZoom,
      };
      cameraRef.current = nextCam;
      setZoomPercent(Math.round(nextZoom * 100));
      schedulePaint();
    },
    [schedulePaint],
  );

  // Non-passive wheel listener for cursor-centered zooming without page scroll jitter.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const sx = event.clientX - rect.left;
      const sy = event.clientY - rect.top;
      const factor = event.deltaY < 0 ? ZOOM_STEP_FACTOR : 1 / ZOOM_STEP_FACTOR;
      applyZoom(factor, sx, sy);
    };
    canvas.addEventListener("wheel", onWheel, { passive: false });
    return () => canvas.removeEventListener("wheel", onWheel);
  }, [applyZoom]);

  const focusNodeByIndex = useCallback(
    (idx: number, opts?: { notifyParent?: boolean }) => {
      if (idx < 0 || idx >= layout.nodes.length) return;
      const nextZoom = Math.max(cameraRef.current.zoom, 0.9);
      cameraRef.current = {
        x: layout.xs[idx],
        y: layout.ys[idx],
        zoom: Math.min(MAX_GRAPH_ZOOM, nextZoom),
      };
      setZoomPercent(Math.round(cameraRef.current.zoom * 100));
      schedulePaint();
      if (opts?.notifyParent !== false) {
        onSelectNode(layout.nodes[idx].entity_id);
      }
    },
    [layout, onSelectNode, schedulePaint],
  );

  const handlePointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (event.button !== 0 && event.pointerType === "mouse") return;
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originX: cameraRef.current.x,
      originY: cameraRef.current.y,
      moved: false,
    };
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      // jsdom does not implement pointer capture.
    }
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const sx = event.clientX - rect.left;
    const sy = event.clientY - rect.top;

    const drag = dragRef.current;
    if (drag && drag.pointerId === event.pointerId) {
      const dx = event.clientX - drag.startX;
      const dy = event.clientY - drag.startY;
      if (drag.moved || Math.hypot(dx, dy) >= DRAG_THRESHOLD_PX) {
        drag.moved = true;
        cameraRef.current = {
          ...cameraRef.current,
          x: drag.originX - dx / cameraRef.current.zoom,
          y: drag.originY - dy / cameraRef.current.zoom,
        };
        setHoveredInfo(null);
        schedulePaint();
        return;
      }
    }

    const { width, height } = viewportSizeRef.current;
    const world = screenToWorld(sx, sy, cameraRef.current, width, height);
    const pickPad = Math.max(4, 6 / cameraRef.current.zoom);
    const hitIdx = layout.spatialGrid.queryPoint(
      world.x,
      world.y,
      layout.xs,
      layout.ys,
      layout.radii,
      pickPad,
    );
    if (hitIdx !== hoveredIndexRef.current) {
      hoveredIndexRef.current = hitIdx;
      schedulePaint();
    }
    if (hitIdx >= 0) {
      const screenPos = worldToScreen(layout.xs[hitIdx], layout.ys[hitIdx], cameraRef.current, width, height);
      setHoveredInfo({
        node: layout.nodes[hitIdx],
        degree: layout.degrees[hitIdx],
        sx: Math.max(8, Math.min(width - 268, screenPos.x + 12)),
        sy: Math.max(8, Math.min(height - 56, screenPos.y - 12)),
      });
    } else if (hoveredInfo !== null) {
      setHoveredInfo(null);
    }
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    dragRef.current = null;
    try {
      event.currentTarget.releasePointerCapture(event.pointerId);
    } catch {
      // jsdom does not implement pointer capture.
    }
    if (drag.moved) return;

    const rect = event.currentTarget.getBoundingClientRect();
    const sx = event.clientX - rect.left;
    const sy = event.clientY - rect.top;
    const { width, height } = viewportSizeRef.current;
    const world = screenToWorld(sx, sy, cameraRef.current, width, height);
    const pickPad = Math.max(4, 6 / cameraRef.current.zoom);
    const hitIdx = layout.spatialGrid.queryPoint(
      world.x,
      world.y,
      layout.xs,
      layout.ys,
      layout.radii,
      pickPad,
    );
    if (hitIdx >= 0) {
      onSelectNode(layout.nodes[hitIdx].entity_id);
    }
  };

  const handlePointerLeave = () => {
    dragRef.current = null;
    if (hoveredIndexRef.current !== -1) {
      hoveredIndexRef.current = -1;
      schedulePaint();
    }
    setHoveredInfo(null);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLCanvasElement>) => {
    const panStep = 60 / cameraRef.current.zoom;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      cameraRef.current = { ...cameraRef.current, x: cameraRef.current.x - panStep };
      schedulePaint();
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      cameraRef.current = { ...cameraRef.current, x: cameraRef.current.x + panStep };
      schedulePaint();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      cameraRef.current = { ...cameraRef.current, y: cameraRef.current.y - panStep };
      schedulePaint();
    } else if (event.key === "ArrowDown") {
      event.preventDefault();
      cameraRef.current = { ...cameraRef.current, y: cameraRef.current.y + panStep };
      schedulePaint();
    } else if (event.key === "+" || event.key === "=") {
      event.preventDefault();
      applyZoom(ZOOM_STEP_FACTOR);
    } else if (event.key === "-") {
      event.preventDefault();
      applyZoom(1 / ZOOM_STEP_FACTOR);
    } else if (event.key === "0") {
      event.preventDefault();
      fitToView();
    }
  };

  const handleSearchJump = (event: FormEvent) => {
    event.preventDefault();
    const trimmed = searchInput.trim();
    if (!trimmed) {
      fitToView();
      onSearchSubmit?.("", null);
      return;
    }
    const needle = trimmed.toLowerCase();
    const matchIdx = layout.nodes.findIndex(
      (node) =>
        node.canonical_name.toLowerCase().includes(needle)
        || node.entity_id.toLowerCase().includes(needle),
    );
    const matchedEntityId = matchIdx >= 0 ? layout.nodes[matchIdx].entity_id : null;
    if (matchIdx >= 0) {
      focusNodeByIndex(matchIdx, { notifyParent: !onSearchSubmit });
    }
    if (onSearchSubmit) {
      onSearchSubmit(trimmed, matchedEntityId);
    }
  };

  const displayTotalNodes = totalNodeCount ?? nodes.length;
  const displayTotalEdges = totalEdgeCount ?? edges.length;

  return (
    <div className="px-kg-root" data-testid="knowledge-graph-canvas-root">
      {onCategoryChange ? (
        <div className="px-row-gap" role="tablist" aria-label="Knowledge Graph Categories">
          <PixelButton
            role="tab"
            aria-selected={selectedCategory === "ALL"}
            variant={selectedCategory === "ALL" ? ButtonVariant.Primary : ButtonVariant.Secondary}
            onClick={() => onCategoryChange("ALL")}
          >
            <span>All</span>
          </PixelButton>
          {GRAPH_CATEGORIES.map((category) => (
            <PixelButton
              key={category}
              role="tab"
              aria-selected={selectedCategory === category}
              variant={selectedCategory === category ? ButtonVariant.Primary : ButtonVariant.Secondary}
              onClick={() => onCategoryChange(category)}
            >
              <span>
                {category}
                {typeof categoryCounts[category] === "number" ? ` (${categoryCounts[category]})` : ""}
              </span>
            </PixelButton>
          ))}
        </div>
      ) : null}

      <div className="px-kg-toolbar">
        <form className="px-composer-row" style={{ flex: "1 1 220px" }} onSubmit={handleSearchJump}>
          <input
            type="search"
            className="px-input"
            aria-label="Search and focus graph entity"
            placeholder="Search & focus entity..."
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
          />
          <PixelButton type="submit" variant={ButtonVariant.Secondary}>
            <span>Focus</span>
          </PixelButton>
        </form>

        <div className="px-kg-toolbar-group" aria-label="Graph viewport controls">
          <PixelButton
            variant={ButtonVariant.Ghost}
            aria-label="Zoom out"
            data-testid="knowledge-graph-zoom-out"
            onClick={() => applyZoom(1 / ZOOM_STEP_FACTOR)}
          >
            <span>−</span>
          </PixelButton>
          <span className="px-kg-zoom-label" data-testid="knowledge-graph-zoom-label">
            {zoomPercent}%
          </span>
          <PixelButton
            variant={ButtonVariant.Ghost}
            aria-label="Zoom in"
            data-testid="knowledge-graph-zoom-in"
            onClick={() => applyZoom(ZOOM_STEP_FACTOR)}
          >
            <span>+</span>
          </PixelButton>
          <PixelButton
            variant={ButtonVariant.Secondary}
            aria-label="Reset and fit graph view"
            data-testid="knowledge-graph-fit"
            onClick={fitToView}
          >
            <span>Fit</span>
          </PixelButton>
          {onRefresh ? (
            <PixelButton
              variant={ButtonVariant.Ghost}
              disabled={loading}
              aria-label="Refresh knowledge graph"
              onClick={onRefresh}
            >
              <PixelIcon name={PixelIconName.Refresh} />
            </PixelButton>
          ) : null}
        </div>
      </div>

      <div className="px-kg-stats">
        <span>
          {nodes.length} node{nodes.length === 1 ? "" : "s"} · {edges.length} edge
          {edges.length === 1 ? "" : "s"}
        </span>
        {truncated ? (
          <span data-testid="knowledge-graph-truncated-badge">
            <PixelBadge tone={BadgeTone.NeedsYou}>
              Truncated: showing {nodes.length} of {displayTotalNodes} nodes ({displayTotalEdges} edges total)
            </PixelBadge>
          </span>
        ) : null}
      </div>

      <div ref={viewportRef} className="px-kg-viewport">
        <canvas
          ref={canvasRef}
          className="px-kg-canvas"
          data-testid="knowledge-graph-canvas"
          tabIndex={0}
          role="img"
          aria-label={`Knowledge graph with ${nodes.length} entities and ${edges.length} relationships. Drag to pan, scroll to zoom, click a node to inspect citations.`}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerLeave}
          onPointerLeave={handlePointerLeave}
          onDoubleClick={fitToView}
          onKeyDown={handleKeyDown}
        />

        {hoveredInfo ? (
          <div
            className="px-kg-tooltip"
            data-testid="knowledge-graph-tooltip"
            style={{ left: `${hoveredInfo.sx}px`, top: `${hoveredInfo.sy}px` }}
          >
            <div className="px-kg-tooltip-title">{hoveredInfo.node.canonical_name}</div>
            <div className="px-kg-tooltip-meta">
              {hoveredInfo.node.category} · {hoveredInfo.node.active_fact_count} fact
              {hoveredInfo.node.active_fact_count === 1 ? "" : "s"} · {hoveredInfo.degree} link
              {hoveredInfo.degree === 1 ? "" : "s"}
            </div>
          </div>
        ) : null}

        {loading ? (
          <div className="px-kg-overlay" data-testid="knowledge-graph-loading" role="status">
            <span className="px-muted">Loading knowledge graph…</span>
          </div>
        ) : error ? (
          <div className="px-kg-overlay px-kg-overlay-interactive" data-testid="knowledge-graph-error" role="alert">
            <span className="px-muted">{error}</span>
          </div>
        ) : nodes.length === 0 ? (
          <div className="px-kg-overlay" data-testid="knowledge-graph-empty">
            <span className="px-muted">
              No graph nodes match the current filter. Switch to List view or clear filters.
            </span>
          </div>
        ) : null}
      </div>

      <div className="px-kg-legend" aria-label="Category color legend">
        {GRAPH_CATEGORIES.map((category) => (
          <span key={category} className="px-kg-legend-item">
            <span className="px-kg-swatch" style={{ backgroundColor: CATEGORY_SWATCH_COLORS[category] }} />
            <span>{category}</span>
          </span>
        ))}
      </div>
    </div>
  );
}
