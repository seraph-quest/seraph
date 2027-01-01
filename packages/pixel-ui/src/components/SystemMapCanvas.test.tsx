import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  buildRuntimeTelemetryProjection,
  SystemNodeKind,
  SystemNodeStatus,
} from "../runtime/telemetryProjection";
import {
  AudioOwnership,
  CompanionState,
  DedicatedBrowserProfileState,
  HostPlatform,
  ReviewedConnectionState,
  SettingsSection,
  ThemeMode,
} from "../types";
import { ArmoryView, SystemSubTab } from "../views/ArmoryView";
import {
  CENTER_X,
  CENTER_Y,
  SystemMapCanvas,
  SystemMapVariant,
  VIEW_H,
  VIEW_W,
  computeRadialPositions,
  extractMcpServers,
  resetSystemMapTelemetryCacheForTest,
} from "./SystemMapCanvas";

const BASE_SNAPSHOT: ChatSnapshot = {
  messages: [],
  sessions: [],
  sessionId: "sess-1",
  connected: true,
  busy: false,
  runtimeStatus: { ready: true, label: "Ready" },
  theme: ThemeMode.Night,
  speakEnabled: false,
  voiceState: CompanionState.Idle,
  voiceRms: 0,
  partialTranscript: "",
  voiceError: null,
};

function makeBridge(
  apiFetch: SeraphHostBridge["apiFetch"],
  overrides: Partial<SeraphHostBridge> = {},
): SeraphHostBridge {
  return {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    apiFetch,
    getSnapshot: () => BASE_SNAPSHOT,
    subscribe: () => () => {},
    sendMessage: async () => {},
    selectSession: async () => {},
    newSession: () => {},
    refreshRuntimeStatus: async () => {},
    setTheme: () => {},
    startVoiceInput: async () => {},
    stopVoiceInput: async () => {},
    bargeIn: async () => {},
    setSpeakEnabled: async () => {},
    ...overrides,
  };
}

function dispatchPointer(
  target: Element,
  type: "pointerdown" | "pointermove" | "pointerup" | "pointercancel" | "lostpointercapture",
  init: { clientX: number; clientY: number; button?: number; pointerId?: number },
): void {
  const evt = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    clientX: init.clientX,
    clientY: init.clientY,
    button: init.button ?? 0,
  });
  Object.defineProperty(evt, "pointerId", { value: init.pointerId ?? 1 });
  fireEvent(target, evt);
}

describe("SystemMapCanvas", () => {
  it("renders decorative center sprite, orbiting nodes, active/attention pulses, and inspects clicked node", () => {
    const projection = buildRuntimeTelemetryProjection({
      snapshot: { ...BASE_SNAPSHOT, busy: true },
      runtimeStatusPayload: {
        effective_runtime: {
          active_provider_policy: "near_ai_only",
          configured_profile: "near_ai.text",
          model_label: "seraph-model",
          inference_ready: true,
          inference_readiness: { status: "ready", reasons: [] },
        },
      },
      mcpServers: {
        github: { enabled: true, connected: true, tool_count: 8, managed_by_mcp_host: true },
      },
      connectors: [
        {
          connector_id: "mail",
          display_name: "Mail",
          enabled: true,
          connections: [{ state: ReviewedConnectionState.NeedsReconnect }],
        },
      ],
      memoryFactCount: 15,
    });

    render(<SystemMapCanvas projection={projection} />);

    const portrait = screen.getByTestId("sysmap-node-seraph-core").querySelector("svg") as SVGElement;
    expect(portrait).not.toBeNull();
    expect(portrait.getAttribute("width")).toBe("64");
    expect(portrait.getAttribute("height")).toBe("64");
    expect(portrait.querySelector("image.px-angel-img--light")).not.toBeNull();
    expect(portrait.querySelector("image.px-angel-img--dark")).not.toBeNull();
    expect(portrait.querySelector('[data-layer="vernier-ring"]')).not.toBeNull();

    expect(screen.getByTestId("sysmap-pulse-model-route")).toHaveAttribute("data-pulse", "true");
    expect(screen.getByTestId("sysmap-pulse-connector:mail")).toHaveClass(
      "px-sysmap-pulse--attention",
    );
    expect(screen.queryByTestId("sysmap-pulse-mcp:github")).toBeNull();

    // Default inspector shows center
    expect(screen.getByTestId("sysmap-inspector").textContent).toContain("Seraph Core");

    // Clicking an orbiting node updates inspector
    fireEvent.click(screen.getByTestId("sysmap-node-mcp:github"));
    const inspector = screen.getByTestId("sysmap-inspector");
    expect(inspector.textContent).toContain("github");
    expect(inspector.textContent).toContain("MCP Server");
    expect(inspector.textContent).toContain("8 tools ready");
    expect(inspector.textContent).toContain("mcp-host");

    // Clicking center restores center inspection
    fireEvent.click(screen.getByTestId("sysmap-node-seraph-core"));
    expect(screen.getByTestId("sysmap-inspector").textContent).toContain("Seraph Core");
  });

  it("ignores pointerdown on node buttons, captures only after drag threshold, and handles lostpointercapture", () => {
    const projection = {
      center: {
        id: "seraph-core",
        kind: SystemNodeKind.SeraphCore,
        label: "Seraph Core",
        status: SystemNodeStatus.Ready,
        summary: "Ready",
        detail: "Core detail",
      },
      nodes: [
        {
          id: "memory-store",
          kind: SystemNodeKind.MemoryStore,
          label: "Memory Store",
          status: SystemNodeStatus.Ready,
          summary: "10 saved records",
          detail: "Memory detail",
        },
      ],
      edges: [
        {
          id: "edge:seraph-core->memory-store",
          fromId: "seraph-core",
          toId: "memory-store",
          status: SystemNodeStatus.Ready,
          active: false,
        },
      ],
      activityLabel: "Ready",
      activeCount: 0,
      attentionCount: 0,
      offlineCount: 0,
    };

    render(<SystemMapCanvas projection={projection} />);

    const stage = screen.getByTestId("sysmap-stage");
    const viewport = screen.getByTestId("sysmap-viewport");
    const memoryNode = screen.getByTestId("sysmap-node-memory-store");

    const setCapture = vi.fn();
    const hasCapture = vi.fn(() => true);
    const releaseCapture = vi.fn();
    Object.defineProperty(viewport, "setPointerCapture", { value: setCapture, configurable: true });
    Object.defineProperty(viewport, "hasPointerCapture", { value: hasCapture, configurable: true });
    Object.defineProperty(viewport, "releasePointerCapture", { value: releaseCapture, configurable: true });

    // Pointerdown on a node button must NOT start dragging or call setPointerCapture
    dispatchPointer(memoryNode, "pointerdown", { clientX: 100, clientY: 100, pointerId: 9 });
    dispatchPointer(memoryNode, "pointermove", { clientX: 130, clientY: 130, pointerId: 9 });
    expect(setCapture).not.toHaveBeenCalled();
    expect(stage.style.transform).toBe("translate(0px, 0px) scale(1)");
    fireEvent.click(memoryNode);
    expect(screen.getByTestId("sysmap-inspector").textContent).toContain("Memory Store");

    // Pointerdown on viewport background does NOT capture before crossing drag threshold
    dispatchPointer(viewport, "pointerdown", { clientX: 100, clientY: 100, pointerId: 1 });
    dispatchPointer(viewport, "pointermove", { clientX: 102, clientY: 101, pointerId: 1 });
    expect(setCapture).not.toHaveBeenCalled();

    // Crossing threshold captures and pans
    dispatchPointer(viewport, "pointermove", { clientX: 160, clientY: 140, pointerId: 1 });
    expect(setCapture).toHaveBeenCalledWith(1);
    expect(viewport.className).toContain("px-sysmap-viewport--dragging");
    expect(stage.style.transform).toContain("translate(60px, 40px)");
    dispatchPointer(viewport, "pointerup", { clientX: 160, clientY: 140, pointerId: 1 });
    expect(releaseCapture).toHaveBeenCalledWith(1);

    // lostpointercapture reverts drag cleanly
    dispatchPointer(viewport, "pointerdown", { clientX: 100, clientY: 100, pointerId: 2 });
    dispatchPointer(viewport, "pointermove", { clientX: 200, clientY: 200, pointerId: 2 });
    expect(stage.style.transform).toContain("translate(160px, 140px)");
    dispatchPointer(viewport, "lostpointercapture", { clientX: 200, clientY: 200, pointerId: 2 });
    expect(viewport.className).not.toContain("px-sysmap-viewport--dragging");
    expect(stage.style.transform).toContain("translate(60px, 40px)");

    // Zoom in/out/reset
    fireEvent.click(screen.getByTestId("sysmap-zoom-in"));
    expect(screen.getByTestId("sysmap-zoom-label").textContent).toBe("120%");
    fireEvent.click(screen.getByTestId("sysmap-zoom-reset"));
    expect(stage.style.transform).toBe("translate(0px, 0px) scale(1)");
  });

  it("uses real backend routes, passes AbortSignal, reads total_count, and preserves prior data on refresh failure", async () => {
    const signals: Array<AbortSignal | null | undefined> = [];
    let failAll = false;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      signals.push(init?.signal);
      if (failAll) {
        return new Response(JSON.stringify({ detail: "unauthorized" }), { status: 401 });
      }
      if (path === "/api/runtime/status") {
        return new Response(
          JSON.stringify({
            effective_runtime: {
              active_provider_policy: "own_server_only",
              inference_ready: true,
              inference_readiness: { status: "ready", reasons: [] },
            },
          }),
          { status: 200 },
        );
      }
      if (path === "/api/nodes/mesh") {
        return new Response(JSON.stringify({ nodes: [] }), { status: 200 });
      }
      if (path === "/api/mcp/servers") {
        return new Response(JSON.stringify({ servers: {} }), { status: 200 });
      }
      if (path === "/api/connectors") {
        return new Response(
          JSON.stringify({
            connectors: [
              {
                connector_id: "slack",
                display_name: "Slack",
                enabled: true,
                available: true,
                connections: [{ state: "active", account_label: "team" }],
              },
            ],
          }),
          { status: 200 },
        );
      }
      if (path === "/api/browser/dedicated-profile") {
        return new Response(
          JSON.stringify({ configured: true, state: DedicatedBrowserProfileState.Ready }),
          { status: 200 },
        );
      }
      if (path === "/api/desktop-control/status") {
        return new Response(
          JSON.stringify({
            enabled: true,
            lane_state: "idle",
            adapter_available: true,
            grants: [],
            recent_ledger_count: 0,
            in_doubt_count: 0,
          }),
          { status: 200 },
        );
      }
      if (path === "/api/memory/records?limit=1") {
        return new Response(JSON.stringify({ total_count: 21, records: [{ id: "m-1" }] }), {
          status: 200,
        });
      }
      return new Response("{}", { status: 404 });
    });

    const { unmount } = render(<SystemMapCanvas bridge={makeBridge(apiFetch)} snapshot={BASE_SNAPSHOT} />);

    await waitFor(() => {
      expect(screen.getByTestId("sysmap-node-connector:slack")).toBeTruthy();
    });
    expect(apiFetch.mock.calls.map(([p]) => p)).toEqual([
      "/api/runtime/status",
      "/api/nodes/mesh",
      "/api/mcp/servers",
      "/api/connectors",
      "/api/browser/dedicated-profile",
      "/api/desktop-control/status",
      "/api/memory/records?limit=1",
    ]);
    expect(signals.every((s) => s instanceof AbortSignal)).toBe(true);
    expect(screen.getByTestId("sysmap-node-memory-store").textContent).toContain("21 saved records");
    expect(screen.getByTestId("sysmap-node-browser-lane")).toBeTruthy();
    expect(screen.getByTestId("sysmap-node-desktop-lane")).toBeTruthy();

    // Refresh fails with 401 -> shows auth notice AND keeps prior nodes intact
    failAll = true;
    fireEvent.click(screen.getByTestId("sysmap-refresh"));
    await waitFor(() => {
      expect(screen.getByTestId("sysmap-error").textContent).toContain("Sign in is required");
    });
    expect(screen.getByTestId("sysmap-node-connector:slack")).toBeTruthy();
    expect(screen.getByTestId("sysmap-node-memory-store").textContent).toContain("21 saved records");

    // Unmount aborts active controller safely
    unmount();
  });

  it("skips desktop telemetry fetches when mobile pairing is active", async () => {
    const apiFetch = vi.fn();
    const bridge = makeBridge(apiFetch, {
      getMobilePairingStatus: async () => ({
        configured: true,
        origin: "https://seraph.example.ts.net",
        pairing_id_prefix: "pair-",
      }),
    });

    render(<SystemMapCanvas bridge={bridge} snapshot={BASE_SNAPSHOT} pendingApprovalsCount={1} />);

    expect(await screen.findByTestId("sysmap-mobile-locked")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.getByTestId("sysmap-activity").textContent).toBe("1 approval waiting");
  });

  it("marks center Offline when all initial fetches fail instead of healthy empty Ready", async () => {
    const apiFetch = vi.fn(async () => new Response("error", { status: 503 }));
    render(<SystemMapCanvas bridge={makeBridge(apiFetch)} snapshot={BASE_SNAPSHOT} />);

    expect(await screen.findByTestId("sysmap-error")).toBeTruthy();
    expect(screen.getByTestId("sysmap-activity").textContent).toBe("Disconnected");
  });

  it("integrates with ArmoryView sub-tabs, requestedSubTab on mount/change, keyboard arrows, and pendingApprovalsCount", async () => {
    const apiFetch = vi.fn(async () => new Response(JSON.stringify({}), { status: 200 }));
    const onConsumed = vi.fn();
    const bridge = makeBridge(apiFetch);

    const { rerender } = render(
      <ArmoryView
        bridge={bridge}
        currentTheme={ThemeMode.Night}
        snapshot={BASE_SNAPSHOT}
        pendingApprovalsCount={3}
        requestedSubTab={{ tab: SystemSubTab.SystemMap, token: 1 }}
        onRequestedSubTabConsumed={onConsumed}
      />,
    );

    // Initializes directly from requestedSubTab on mount
    expect(await screen.findByTestId("system-map-canvas")).toBeTruthy();
    expect(screen.getByTestId("system-tab-map")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("system-tab-map")).toHaveAttribute("aria-controls", "system-panel-map");
    expect(screen.getByTestId("sysmap-activity").textContent).toBe("3 approvals waiting");

    // ArrowRight switches tab and moves focus to Nodes & Hardware tab
    fireEvent.keyDown(screen.getByTestId("system-tab-map"), { key: "ArrowRight" });
    expect(screen.getByTestId("system-tab-nodes")).toHaveAttribute("aria-selected", "true");
    expect(document.activeElement).toBe(screen.getByTestId("system-tab-nodes"));

    // Updating requestedSubTab token switches back and invokes onRequestedSubTabConsumed
    rerender(
      <ArmoryView
        bridge={bridge}
        currentTheme={ThemeMode.Night}
        snapshot={BASE_SNAPSHOT}
        pendingApprovalsCount={3}
        requestedSubTab={{ tab: SystemSubTab.SystemMap, token: 2 }}
        onRequestedSubTabConsumed={onConsumed}
      />,
    );
    expect(await screen.findByTestId("system-map-canvas")).toBeTruthy();
    expect(onConsumed).toHaveBeenCalledWith(2);
  });

  it("renders CompanionCanvas variant with astrolabe SVG, animated portrait, floating inspector, and action buttons", () => {
    const onOpenControls = vi.fn();
    const onOpenSettings = vi.fn();
    const projection = buildRuntimeTelemetryProjection({
      snapshot: { ...BASE_SNAPSHOT, connected: false, runtimeStatus: { ready: false, label: "Backend Offline" } },
      runtimeStatusPayload: {
        effective_runtime: {
          active_provider_policy: "own_server_only",
          configured_profile: "own_server.text",
          model_label: "qwen35b",
          inference_ready: true,
          inference_readiness: { status: "ready", reasons: [] },
        },
      },
      mcpServers: {
        github: { enabled: true, connected: true, tool_count: 5, managed_by_mcp_host: true },
      },
    });

    render(
      <SystemMapCanvas
        variant={SystemMapVariant.CompanionCanvas}
        projection={projection}
        companionState={CompanionState.Idle}
        snapshot={{ ...BASE_SNAPSHOT, connected: false, voiceError: "Mic denied" }}
        onOpenControls={onOpenControls}
        onOpenSettings={onOpenSettings}
      />,
    );

    const canvas = screen.getByTestId("system-map-canvas");
    expect(canvas).toHaveAttribute("data-variant", SystemMapVariant.CompanionCanvas);
    expect(screen.getByTestId("sysmap-astrolabe")).toBeInTheDocument();
    expect(screen.getByTestId("sysmap-pcb-traces")).toBeInTheDocument();
    expect(screen.getByTestId("sysmap-center-badge")).toHaveTextContent("Offline");
    expect(screen.getByTestId("sysmap-center-badge")).not.toHaveTextContent("Ready");
    expect(screen.getByTestId("sysmap-stat")).toHaveTextContent("2 linked · 0 active · 1 offline");
    expect(screen.getByTestId("sysmap-stat")).not.toHaveTextContent("2 offline");
    expect(screen.getByTestId("sysmap-node-seraph-core").querySelector("svg")).toBeInTheDocument();

    // Floating inspector starts collapsed in CompanionCanvas
    expect(screen.queryByTestId("sysmap-inspector")).not.toBeInTheDocument();

    // Voice error banner is actionable
    fireEvent.click(screen.getByTestId("sysmap-voice-action"));
    expect(onOpenControls).toHaveBeenCalledTimes(1);

    // Clicking a node opens floating inspector with Open Settings / Open Controls
    fireEvent.click(screen.getByTestId("sysmap-node-model-route"));
    expect(screen.getByTestId("sysmap-inspector")).toBeInTheDocument();

    // Pointer-event regression: pointerdown -> pointerup -> click on overlay buttons
    // must NOT dismiss the inspector before click fires.
    const zoomInBtn = screen.getByTestId("sysmap-zoom-in");
    dispatchPointer(zoomInBtn, "pointerdown", { clientX: 40, clientY: 500 });
    dispatchPointer(zoomInBtn, "pointerup", { clientX: 40, clientY: 500 });
    fireEvent.click(zoomInBtn);
    expect(screen.getByTestId("sysmap-inspector")).toBeInTheDocument();
    expect(screen.getByTestId("sysmap-zoom-label")).toHaveTextContent("120%");

    const settingsBtn = screen.getByTestId("sysmap-inspector-settings");
    dispatchPointer(settingsBtn, "pointerdown", { clientX: 60, clientY: 160 });
    dispatchPointer(settingsBtn, "pointerup", { clientX: 60, clientY: 160 });
    fireEvent.click(settingsBtn);
    expect(onOpenSettings).toHaveBeenCalledWith(SettingsSection.Model, "model-route");

    const controlsBtn = screen.getByTestId("sysmap-inspector-controls");
    dispatchPointer(controlsBtn, "pointerdown", { clientX: 160, clientY: 160 });
    dispatchPointer(controlsBtn, "pointerup", { clientX: 160, clientY: 160 });
    fireEvent.click(controlsBtn);
    expect(onOpenControls).toHaveBeenCalledTimes(2);

    // Escape closes inspector cleanly
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("sysmap-inspector")).not.toBeInTheDocument();

    // Reopen and verify pre-preventDefault'd Escape is respected
    fireEvent.click(screen.getByTestId("sysmap-node-model-route"));
    expect(screen.getByTestId("sysmap-inspector")).toBeInTheDocument();
    const preventedEscape = new KeyboardEvent("keydown", { key: "Escape", cancelable: true });
    preventedEscape.preventDefault();
    window.dispatchEvent(preventedEscape);
    expect(screen.getByTestId("sysmap-inspector")).toBeInTheDocument();

    // Close via button
    fireEvent.click(screen.getByTestId("sysmap-inspector-close"));
    expect(screen.queryByTestId("sysmap-inspector")).not.toBeInTheDocument();
  });

  it("clamps non-finite rms values to finite oscilloscope SVG coordinates", () => {
    const projection = buildRuntimeTelemetryProjection({ snapshot: BASE_SNAPSHOT });
    const { container } = render(
      <SystemMapCanvas
        variant={SystemMapVariant.CompanionCanvas}
        projection={projection}
        companionState={CompanionState.Listening}
        rms={Number.NaN}
      />,
    );
    const bars = Array.from(container.querySelectorAll(".px-sysmap-osc-bar"));
    expect(bars.length).toBe(60);
    for (const bar of bars) {
      const x2 = Number(bar.getAttribute("x2"));
      const y2 = Number(bar.getAttribute("y2"));
      expect(Number.isFinite(x2)).toBe(true);
      expect(Number.isFinite(y2)).toBe(true);
    }
  });

  it("extracts MCP servers from both array and record /api/mcp/servers payloads (#1772)", async () => {
    expect(
      extractMcpServers({
        servers: [
          { name: "forgejo", enabled: true, connected: true, tool_count: 14, managed_by_mcp_host: true },
          { name: "obsidian", enabled: true, connected: false, tool_count: 0 },
          { name: "__proto__", enabled: true, connected: true, tool_count: 1 },
          { name: "constructor", enabled: true, connected: true, tool_count: 1 },
          { name: "prototype", enabled: true, connected: true, tool_count: 1 },
        ],
      }),
    ).toEqual({
      forgejo: { name: "forgejo", enabled: true, connected: true, tool_count: 14, managed_by_mcp_host: true },
      obsidian: { name: "obsidian", enabled: true, connected: false, tool_count: 0 },
    });

    expect(
      extractMcpServers({
        servers: {
          github: { enabled: true, connected: true, tool_count: 5 },
        },
      }),
    ).toEqual({
      github: { enabled: true, connected: true, tool_count: 5 },
    });

    resetSystemMapTelemetryCacheForTest();
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/mcp/servers") {
        return new Response(
          JSON.stringify({
            servers: [{ name: "forgejo", enabled: true, connected: true, tool_count: 14, managed_by_mcp_host: true }],
          }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<SystemMapCanvas bridge={makeBridge(apiFetch)} snapshot={BASE_SNAPSHOT} />);
    expect(await screen.findByTestId("sysmap-node-mcp:forgejo")).toBeInTheDocument();
  });

  it("keeps all radial node positions inside stage margins, clear of center/caption, and free of pairwise overlap (#1773)", () => {
    const nodeHalfW = 98; // max-width: 196px
    const nodeHalfH = 32; // 2-line wrapped height: 64px
    const margin = 10;
    // Companion center angel (172x172 around CENTER_X,CENTER_Y) + .px-sysmap-center-caption below it
    const centerRect = {
      left: CENTER_X - 90,
      right: CENTER_X + 90,
      top: CENTER_Y - 86,
      bottom: CENTER_Y + 124,
    };

    for (let count = 1; count <= 14; count += 1) {
      const nodes = Array.from({ length: count }, (_, idx) => ({
        id: `node-${idx}`,
        kind: SystemNodeKind.McpServer,
        label: `Node ${idx}`,
        status: SystemNodeStatus.Ready,
        summary: "Ready",
        detail: "Detail",
      }));
      const positions = computeRadialPositions(nodes);
      expect(positions.size).toBe(count);

      const rects: Array<{ id: string; left: number; right: number; top: number; bottom: number; x: number; y: number }> = [];
      for (const node of nodes) {
        const pos = positions.get(node.id);
        expect(pos).toBeDefined();
        if (!pos) continue;

        const left = pos.x - nodeHalfW;
        const right = pos.x + nodeHalfW;
        const top = pos.y - nodeHalfH;
        const bottom = pos.y + nodeHalfH;

        expect(left, `count=${count} ${node.id} left`).toBeGreaterThanOrEqual(margin);
        expect(right, `count=${count} ${node.id} right`).toBeLessThanOrEqual(VIEW_W - margin);
        expect(top, `count=${count} ${node.id} top`).toBeGreaterThanOrEqual(margin);
        expect(bottom, `count=${count} ${node.id} bottom`).toBeLessThanOrEqual(VIEW_H - margin);

        const overlapsCenter =
          left < centerRect.right
          && right > centerRect.left
          && top < centerRect.bottom
          && bottom > centerRect.top;
        expect(overlapsCenter, `count=${count} ${node.id} at (${pos.x},${pos.y}) overlaps center`).toBe(false);
        rects.push({ id: node.id, left, right, top, bottom, x: pos.x, y: pos.y });
      }

      for (let i = 0; i < rects.length; i += 1) {
        for (let j = i + 1; j < rects.length; j += 1) {
          const a = rects[i];
          const b = rects[j];
          const overlapsPair =
            a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
          expect(
            overlapsPair,
            `count=${count} ${a.id}(${a.x},${a.y}) overlaps ${b.id}(${b.x},${b.y})`,
          ).toBe(false);
        }
      }
    }
  });

  it("clears refreshing state on aborted fetch and preserves cached telemetry across remount (#1774)", async () => {
    resetSystemMapTelemetryCacheForTest();
    let mode: "ok" | "abort" | "pending" = "abort";
    const apiFetch = vi.fn((path: string) => {
      if (mode === "abort") {
        return Promise.reject(new DOMException("Aborted", "AbortError"));
      }
      if (mode === "pending") {
        return new Promise<Response>(() => {});
      }
      if (path === "/api/mcp/servers") {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              servers: [{ name: "forgejo", enabled: true, connected: true, tool_count: 9 }],
            }),
            { status: 200 },
          ),
        );
      }
      if (path === "/api/connectors") {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connectors: [
                {
                  connector_id: "gcal",
                  display_name: "Google Calendar",
                  enabled: true,
                  available: true,
                  connections: [{ state: "active", account_label: "me@example.com" }],
                },
              ],
            }),
            { status: 200 },
          ),
        );
      }
      if (path === "/api/memory/records?limit=1") {
        return Promise.resolve(new Response(JSON.stringify({ total_count: 12 }), { status: 200 }));
      }
      return Promise.resolve(new Response(JSON.stringify({}), { status: 200 }));
    });

    const bridge = makeBridge(apiFetch);
    const { unmount } = render(<SystemMapCanvas bridge={bridge} snapshot={BASE_SNAPSHOT} />);

    // Aborted initial fetch must never leave Refresh stuck on "Refreshing..."
    await waitFor(() => {
      const refreshBtn = screen.getByTestId("sysmap-refresh");
      expect(refreshBtn).toHaveTextContent("Refresh");
      expect(refreshBtn).not.toBeDisabled();
    });

    // Now succeed and populate cache
    mode = "ok";
    fireEvent.click(screen.getByTestId("sysmap-refresh"));
    await waitFor(() => {
      expect(screen.getByTestId("sysmap-node-mcp:forgejo")).toBeInTheDocument();
      expect(screen.getByTestId("sysmap-node-connector:gcal")).toBeInTheDocument();
      expect(screen.getByTestId("sysmap-refresh")).toHaveTextContent("Refresh");
    });

    // Unmount (tab switch away) and remount with a pending background refresh:
    // cached nodes must appear immediately without losing state.
    unmount();
    mode = "pending";
    render(<SystemMapCanvas bridge={bridge} snapshot={BASE_SNAPSHOT} />);
    expect(screen.getByTestId("sysmap-node-mcp:forgejo")).toBeInTheDocument();
    expect(screen.getByTestId("sysmap-node-connector:gcal")).toBeInTheDocument();
  });
});
