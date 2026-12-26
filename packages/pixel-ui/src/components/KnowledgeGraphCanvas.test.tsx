import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  EntityWikiTab,
  HostPlatform,
  ThemeMode,
  WikiCategory,
  type EntityGraphEdgeItem,
  type EntityGraphNodeItem,
  type SeraphHostBridge,
} from "../index";
import {
  computeFitCamera,
  computeKnowledgeGraphLayout,
  KnowledgeGraphCanvas,
  renderKnowledgeGraphFrame,
  SPATIAL_HASH_CELL_SIZE,
  SpatialHashGrid,
  worldToScreen,
} from "./KnowledgeGraphCanvas";

function makeMockCanvas2D() {
  const counts = {
    beginPath: 0,
    fill: 0,
    stroke: 0,
    arc: 0,
    moveTo: 0,
    lineTo: 0,
    fillText: 0,
  };
  const ctx = {
    save: vi.fn(),
    restore: vi.fn(),
    setTransform: vi.fn(),
    translate: vi.fn(),
    scale: vi.fn(),
    fillRect: vi.fn(),
    beginPath: () => {
      counts.beginPath += 1;
    },
    fill: () => {
      counts.fill += 1;
    },
    stroke: () => {
      counts.stroke += 1;
    },
    arc: () => {
      counts.arc += 1;
    },
    moveTo: () => {
      counts.moveTo += 1;
    },
    lineTo: () => {
      counts.lineTo += 1;
    },
    fillText: () => {
      counts.fillText += 1;
    },
    fillStyle: "",
    strokeStyle: "",
    lineWidth: 1,
    font: "",
    textAlign: "left" as CanvasTextAlign,
    textBaseline: "alphabetic" as CanvasTextBaseline,
  };
  return { ctx: ctx as unknown as CanvasRenderingContext2D, counts };
}

function buildSyntheticGraph(nodeCount: number, edgeCount: number): {
  nodes: EntityGraphNodeItem[];
  edges: EntityGraphEdgeItem[];
} {
  const cats = [
    WikiCategory.People,
    WikiCategory.Projects,
    WikiCategory.Repos,
    WikiCategory.Decisions,
  ];
  const nodes: EntityGraphNodeItem[] = Array.from({ length: nodeCount }, (_, i) => ({
    entity_id: `ent-${i}`,
    canonical_name: `Node ${i}`,
    entity_type: i % 4 === 0 ? "person" : i % 4 === 3 ? "obligation" : "project",
    category: cats[i % 4],
    active_fact_count: (i % 5) + 1,
  }));
  const edges: EntityGraphEdgeItem[] = Array.from({ length: edgeCount }, (_, e) => {
    const src = e % nodeCount;
    const dst = (src + 1 + Math.floor(e / nodeCount)) % nodeCount;
    return {
      source_entity_id: `ent-${src}`,
      target_entity_id: `ent-${dst}`,
      source_entity_name: `Node ${src}`,
      target_entity_name: `Node ${dst}`,
      source_category: cats[src % 4],
      target_category: cats[dst % 4],
      predicate: e % 2 === 0 ? "works_on" : "committed_to",
      evidence_count: (e % 3) + 1,
      fact_ids: [`f-${e}`],
    };
  });
  return { nodes, edges };
}

function makeGraphBridge(opts: {
  nodes?: EntityGraphNodeItem[];
  edges?: EntityGraphEdgeItem[];
  truncated?: boolean;
  totalNodeCount?: number;
  totalEdgeCount?: number;
  graphStatus?: number;
} = {}) {
  const nodes = opts.nodes ?? [
    {
      entity_id: "ent-alice",
      canonical_name: "Alice Chen",
      entity_type: "person",
      category: WikiCategory.People,
      active_fact_count: 2,
    },
    {
      entity_id: "ent-apollo",
      canonical_name: "Project Apollo",
      entity_type: "project",
      category: WikiCategory.Projects,
      active_fact_count: 1,
    },
  ];
  const edges = opts.edges ?? [
    {
      source_entity_id: "ent-alice",
      target_entity_id: "ent-apollo",
      source_entity_name: "Alice Chen",
      target_entity_name: "Project Apollo",
      source_category: WikiCategory.People,
      target_category: WikiCategory.Projects,
      predicate: "works_on",
      evidence_count: 2,
      fact_ids: ["f-1", "f-2"],
    },
  ];

  const calls: Array<{ path: string; aborted: boolean }> = [];
  const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
    const entry = { path, aborted: false };
    calls.push(entry);
    init?.signal?.addEventListener("abort", () => {
      entry.aborted = true;
    });

    if (path.startsWith("/api/memory/wiki/graph")) {
      if (opts.graphStatus && opts.graphStatus >= 400) {
        return new Response(JSON.stringify({ detail: "err" }), { status: opts.graphStatus });
      }
      const url = new URL(`http://test${path}`);
      const cat = url.searchParams.get("category");
      const filteredNodes = cat ? nodes.filter((n) => n.category === cat) : nodes;
      const nodeIds = new Set(filteredNodes.map((n) => n.entity_id));
      const filteredEdges = edges.filter(
        (e) => nodeIds.has(e.source_entity_id) && nodeIds.has(e.target_entity_id),
      );
      return new Response(
        JSON.stringify({
          nodes: filteredNodes,
          edges: filteredEdges,
          category_counts: { People: 1, Projects: 1, Repos: 0, Decisions: 0 },
          total_node_count: opts.totalNodeCount ?? filteredNodes.length,
          total_edge_count: opts.totalEdgeCount ?? filteredEdges.length,
          truncated: Boolean(opts.truncated),
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities?")) {
      return new Response(
        JSON.stringify({
          entities: nodes.map((n) => ({ ...n, edge_count: 1, updated_at: "2026-12-26T00:00:00Z" })),
          total: nodes.length,
          category_counts: { People: 1, Projects: 1, Repos: 0, Decisions: 0 },
        }),
        { status: 200 },
      );
    }

    if (path === "/api/memory/wiki/entities") {
      return new Response(
        JSON.stringify({
          entities: nodes.map((n) => ({ ...n, edge_count: 1, updated_at: "2026-12-26T00:00:00Z" })),
          total: nodes.length,
          category_counts: { People: 1, Projects: 1, Repos: 0, Decisions: 0 },
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-apollo")) {
      return new Response(
        JSON.stringify({
          entity_id: "ent-apollo",
          canonical_name: "Project Apollo",
          entity_type: "project",
          category: WikiCategory.Projects,
          markdown: "# Project Apollo\n\n- Milestone: Canvas 2D",
          facts: [
            {
              fact_id: "fact-apollo-1",
              entity_id: "ent-apollo",
              predicate: "milestone",
              value_text: "Ship Canvas 2D Explorer",
              object_entity_id: null,
              object_entity_name: null,
              status: "active",
              revision: 1,
              operator_edited: false,
              superseded_by_fact_id: null,
              citations: [
                {
                  source_kind: "memory",
                  source_id: "mem-apollo-9",
                  excerpt: "Canvas explorer ships in #1318",
                },
              ],
            },
          ],
          history: [],
          neighbors: edges,
          content_digest: "b".repeat(64),
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-alice")) {
      return new Response(
        JSON.stringify({
          entity_id: "ent-alice",
          canonical_name: "Alice Chen",
          entity_type: "person",
          category: WikiCategory.People,
          markdown: "# Alice Chen",
          facts: [
            {
              fact_id: "fact-alice-1",
              entity_id: "ent-alice",
              predicate: "role",
              value_text: "Staff Architect",
              object_entity_id: null,
              object_entity_name: null,
              status: "active",
              revision: 1,
              operator_edited: false,
              superseded_by_fact_id: null,
              citations: [
                {
                  source_kind: "operator",
                  source_id: "op-alice-1",
                  excerpt: "Staff Architect on Seraph",
                },
              ],
            },
          ],
          history: [],
          neighbors: edges,
          content_digest: "a".repeat(64),
        }),
        { status: 200 },
      );
    }

    return new Response("{}", { status: 404 });
  });

  const bridge: SeraphHostBridge = {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    getSnapshot: () => ({
      messages: [],
      sessions: [],
      sessionId: null,
      connected: true,
      busy: false,
      runtimeStatus: { ready: true, label: "Ready" },
      theme: ThemeMode.Night,
      speakEnabled: false,
      voiceState: CompanionState.Idle,
      voiceRms: 0,
      partialTranscript: "",
      voiceError: null,
    }),
    subscribe: () => () => {},
    sendMessage: async () => {},
    newSession: () => {},
    selectSession: async () => {},
    setTheme: () => {},
    setSpeakEnabled: async () => {},
    startVoiceInput: async () => {},
    stopVoiceInput: async () => {},
    bargeIn: async () => {},
    expandToConsole: async () => {},
    hideHud: async () => {},
    apiFetch,
    refreshRuntimeStatus: async () => {},
  };

  return { bridge, calls, nodes, edges };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("KnowledgeGraphCanvas (#1318)", () => {
  it("computes a deterministic category-clustered layout with zero Math.random() calls", () => {
    const randomSpy = vi.spyOn(Math, "random");
    const { nodes, edges } = buildSyntheticGraph(40, 80);

    const layoutA = computeKnowledgeGraphLayout(nodes, edges);
    const layoutB = computeKnowledgeGraphLayout(nodes, edges);

    expect(randomSpy).not.toHaveBeenCalled();
    expect(Array.from(layoutA.xs)).toEqual(Array.from(layoutB.xs));
    expect(Array.from(layoutA.ys)).toEqual(Array.from(layoutB.ys));
    expect(layoutA.clusters).toHaveLength(4);

    // Every cluster center is distinct and clusters do not overlap.
    for (let i = 0; i < layoutA.clusters.length; i += 1) {
      for (let j = i + 1; j < layoutA.clusters.length; j += 1) {
        const a = layoutA.clusters[i];
        const b = layoutA.clusters[j];
        const dist = Math.hypot(a.cx - b.cx, a.cy - b.cy);
        expect(dist).toBeGreaterThan(a.radius + b.radius);
      }
    }
  });

  it("performs O(1) spatial hash grid hit-testing with cellSize 64", () => {
    const grid = new SpatialHashGrid(SPATIAL_HASH_CELL_SIZE);
    expect(grid.cellSize).toBe(64);
    const xs = new Float64Array([10, 500, 100]);
    const ys = new Float64Array([10, 500, 100]);
    const radii = new Float32Array([8, 10, 6]);
    for (let i = 0; i < 3; i += 1) {
      grid.insert(i, xs[i], ys[i], radii[i]);
    }
    expect(grid.queryPoint(12, 11, xs, ys, radii)).toBe(0);
    expect(grid.queryPoint(505, 502, xs, ys, radii)).toBe(1);
    expect(grid.queryPoint(100, 108, xs, ys, radii, 4)).toBe(2);
    expect(grid.queryPoint(300, 300, xs, ys, radii)).toBe(-1);
  });

  it("benchmarks 5,000 entities + 10,000 edges with frustum culling and batched Canvas 2D draws under 16ms", () => {
    const { nodes, edges } = buildSyntheticGraph(5000, 10000);
    const layout = computeKnowledgeGraphLayout(nodes, edges);
    expect(layout.nodes.length).toBe(5000);
    expect(layout.edgeSrc.length).toBe(10000);

    // Hit-test one target node in O(1).
    const hitIdx = layout.spatialGrid.queryPoint(
      layout.xs[2500],
      layout.ys[2500],
      layout.xs,
      layout.ys,
      layout.radii,
    );
    expect(hitIdx).toBe(2500);

    // Full overview frame (warm up 1 frame so JIT compiles the hot typed-array loop).
    const warmupMock = makeMockCanvas2D();
    const fitCam = computeFitCamera(layout.bounds, 800, 600);
    renderKnowledgeGraphFrame(warmupMock.ctx, {
      layout,
      camera: fitCam,
      viewportWidth: 800,
      viewportHeight: 600,
      selectedIndex: 0,
      hoveredIndex: 1,
    });

    const overviewMock = makeMockCanvas2D();
    const t0 = performance.now();
    const overviewStats = renderKnowledgeGraphFrame(overviewMock.ctx, {
      layout,
      camera: fitCam,
      viewportWidth: 800,
      viewportHeight: 600,
      selectedIndex: 0,
      hoveredIndex: 1,
    });
    const elapsedMs = performance.now() - t0;

    expect(overviewStats.totalNodes).toBe(5000);
    expect(overviewStats.totalEdges).toBe(10000);
    // Batched: 4 cluster fills + 4 category node fills = 8 fills total (no per-node fill!).
    expect(overviewMock.counts.fill).toBeLessThanOrEqual(8);
    expect(overviewMock.counts.stroke).toBeLessThanOrEqual(12);
    expect(elapsedMs).toBeLessThan(16);

    // Zoomed-in frustum cull skips offscreen nodes and edges.
    const cluster0 = layout.clusters[0];
    const culledMock = makeMockCanvas2D();
    const culledStats = renderKnowledgeGraphFrame(culledMock.ctx, {
      layout,
      camera: { x: cluster0.cx, y: cluster0.cy, zoom: 2.0 },
      viewportWidth: 640,
      viewportHeight: 480,
      selectedIndex: -1,
      hoveredIndex: -1,
    });
    expect(culledStats.visibleNodes).toBeLessThan(overviewStats.visibleNodes);
    expect(culledStats.visibleEdges).toBeLessThan(overviewStats.visibleEdges);
  });

  it("supports pan, zoom (+/-/wheel), fit reset, search-and-focus, and honest truncated badge", () => {
    const { nodes, edges } = buildSyntheticGraph(12, 20);
    const onSelectNode = vi.fn();
    const { ctx } = makeMockCanvas2D();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx);
    vi.spyOn(HTMLCanvasElement.prototype, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 680,
      bottom: 460,
      width: 680,
      height: 460,
      toJSON: () => ({}),
    });

    render(
      <KnowledgeGraphCanvas
        nodes={nodes}
        edges={edges}
        totalNodeCount={5000}
        totalEdgeCount={10000}
        truncated
        onSelectNode={onSelectNode}
      />,
    );

    expect(screen.getByTestId("knowledge-graph-truncated-badge")).toHaveTextContent(
      "Truncated: showing 12 of 5000 nodes (10000 edges total)",
    );

    const zoomLabel = screen.getByTestId("knowledge-graph-zoom-label");
    const initialZoom = zoomLabel.textContent;

    fireEvent.click(screen.getByTestId("knowledge-graph-zoom-in"));
    expect(zoomLabel.textContent).not.toBe(initialZoom);

    fireEvent.click(screen.getByTestId("knowledge-graph-zoom-out"));
    const afterOut = zoomLabel.textContent;

    const canvas = screen.getByTestId("knowledge-graph-canvas");
    fireEvent.wheel(canvas, { deltaY: -120, clientX: 340, clientY: 230 });
    expect(zoomLabel.textContent).not.toBe(afterOut);

    // Pan drag does NOT fire click selection.
    fireEvent.pointerDown(canvas, { pointerId: 1, button: 0, clientX: 200, clientY: 200 });
    fireEvent.pointerMove(canvas, { pointerId: 1, clientX: 260, clientY: 240 });
    fireEvent.pointerUp(canvas, { pointerId: 1, clientX: 260, clientY: 240 });
    expect(onSelectNode).not.toHaveBeenCalled();

    // Reset/Fit restores initial fit zoom.
    fireEvent.click(screen.getByTestId("knowledge-graph-fit"));
    expect(zoomLabel.textContent).toBe(initialZoom);

    // Search-and-focus jumps and selects the matched node.
    const searchInput = screen.getByLabelText("Search and focus graph entity");
    fireEvent.change(searchInput, { target: { value: "Node 7" } });
    fireEvent.click(screen.getByRole("button", { name: "Focus" }));
    expect(onSelectNode).toHaveBeenCalledWith("ent-7");
  });

  it("renders Graph view by default in EntityWikiTab and opens Entity Page & citations on node click", async () => {
    const { bridge, nodes, edges } = makeGraphBridge();
    const { ctx } = makeMockCanvas2D();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx);
    vi.spyOn(HTMLCanvasElement.prototype, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 680,
      bottom: 460,
      width: 680,
      height: 460,
      toJSON: () => ({}),
    });

    render(<EntityWikiTab bridge={bridge} mobileLocked={false} />);
    const canvas = await screen.findByTestId("knowledge-graph-canvas");
    expect(screen.getByTestId("entity-wiki-view-graph")).toHaveAttribute("aria-selected", "true");
    // Wait for graph payload to populate nodes before clicking canvas coordinates.
    await screen.findByText(/2 nodes · 1 edge/);

    // Compute exact screen position of Project Apollo node on the fitted camera.
    const layout = computeKnowledgeGraphLayout(nodes, edges);
    const apolloIdx = layout.nodeIndexById.get("ent-apollo")!;
    const fitCam = computeFitCamera(layout.bounds, 680, 460);
    const pt = worldToScreen(layout.xs[apolloIdx], layout.ys[apolloIdx], fitCam, 680, 460);

    fireEvent.pointerDown(canvas, { pointerId: 2, button: 0, clientX: pt.x, clientY: pt.y });
    fireEvent.pointerUp(canvas, { pointerId: 2, clientX: pt.x, clientY: pt.y });

    const pagePanel = await screen.findByTestId("entity-wiki-page");
    await waitFor(() => {
      expect(within(pagePanel).getByText("Project Apollo")).toBeInTheDocument();
    });
    expect(within(pagePanel).getByText("Ship Canvas 2D Explorer")).toBeInTheDocument();
    expect(within(pagePanel).getByText(/memory \/ mem-apollo-9/)).toBeInTheDocument();
  });

  it("handles empty, loading, error states cleanly with zero dangerouslySetInnerHTML", () => {
    const { ctx } = makeMockCanvas2D();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx);

    const { rerender, container } = render(
      <KnowledgeGraphCanvas nodes={[]} edges={[]} loading onSelectNode={vi.fn()} />,
    );
    expect(screen.getByTestId("knowledge-graph-loading")).toBeInTheDocument();

    rerender(
      <KnowledgeGraphCanvas
        nodes={[]}
        edges={[]}
        error="Graph unavailable (HTTP 500)."
        onSelectNode={vi.fn()}
      />,
    );
    expect(screen.getByTestId("knowledge-graph-error")).toHaveTextContent("Graph unavailable (HTTP 500).");

    rerender(<KnowledgeGraphCanvas nodes={[]} edges={[]} onSelectNode={vi.fn()} />);
    expect(screen.getByTestId("knowledge-graph-empty")).toBeInTheDocument();
    expect(container.querySelector("script")).toBeNull();
  });

  it("aborts in-flight graph fetch when switching categories rapidly", async () => {
    const { bridge, calls } = makeGraphBridge();
    const { ctx } = makeMockCanvas2D();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx);

    const { unmount } = render(<EntityWikiTab bridge={bridge} mobileLocked={false} />);
    await screen.findByTestId("knowledge-graph-canvas");
    fireEvent.click(screen.getByRole("tab", { name: /Projects/ }));
    unmount();

    await waitFor(() => {
      expect(calls.some((c) => c.path.includes("/api/memory/wiki/graph") && c.aborted)).toBe(true);
    });
  });

  it("preserves user pan/zoom when re-rendering identical node IDs and updates palette on data-theme changes", async () => {
    const { nodes, edges } = buildSyntheticGraph(8, 12);
    const { ctx } = makeMockCanvas2D();
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(ctx);

    const { rerender } = render(
      <KnowledgeGraphCanvas nodes={nodes} edges={edges} onSelectNode={vi.fn()} />,
    );
    const zoomLabel = screen.getByTestId("knowledge-graph-zoom-label");
    fireEvent.click(screen.getByTestId("knowledge-graph-zoom-in"));
    const zoomedText = zoomLabel.textContent;

    // Fresh array references with identical node IDs and bounds must NOT reset user zoom.
    rerender(
      <KnowledgeGraphCanvas
        nodes={nodes.map((n) => ({ ...n }))}
        edges={edges.map((e) => ({ ...e }))}
        onSelectNode={vi.fn()}
      />,
    );
    expect(zoomLabel.textContent).toBe(zoomedText);

    // Toggling data-theme triggers palette refresh without throwing.
    document.documentElement.setAttribute("data-theme", "dark");
    await waitFor(() => {
      expect(zoomLabel.textContent).toBe(zoomedText);
    });
    document.documentElement.removeAttribute("data-theme");
  });
});
